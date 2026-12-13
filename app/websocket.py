"""
WebSocket 事件处理器
实现实时双向通信，支持后台生成 AI 回复（前端断开不丢失数据）
"""
import threading
import logging
from flask import current_app, request
from flask_socketio import emit, join_room, leave_room
from app.extensions import db
from app.models import Message, Conversation
from app.services.ai_service import AIService
from app.services.context_service import ContextService
from app.services.cache_service import cache_service
from app.services.security_service import filter_input
from app.services.verifier_service import VerifierService
from app.middleware import get_disclaimer

logger = logging.getLogger(__name__)

# 全局存储正在进行的生成任务
_active_generations = {}  # {message_id: {thread, content, stop_event, status, room}}

# 全局存储 WebSocket 连接的用户信息（sid -> user_id）
_connected_users = {}


def register_handlers(socketio, app):
    """注册 WebSocket 事件处理器"""

    @socketio.on('connect')
    def handle_connect(auth):
        """客户端连接（支持 JWT 认证）"""
        from app.services.auth_service import get_current_user_from_token
        token = auth.get('token') if auth else None
        user = get_current_user_from_token(token) if token else None
        
        if user:
            logger.info(f"WebSocket 客户端已连接: {request.sid}, user: {user.username}")
            # 存储用户信息
            # ⚠️ 必须在启动后台任务前把 user_id 取成局部变量：
            #    后台 greenlet 里没有 request 上下文，访问 request.sid 会报错。
            user_id = user.id
            username = user.username
            with app.app_context():
                _connected_users[request.sid] = user_id

            # 先回 connected，让用户立刻能开始聊天，不等 MCP 连接
            emit('connected', {'status': 'connected', 'sid': request.sid, 'user': username})

            # 懒连接该用户定制的 MCP 服务器（重启后恢复）。
            # 必须放后台任务：ensure_connected_sync 是阻塞调用，
            # 单个服务器最长等 30s，放在握手路径上会让用户干等。
            if current_app.config.get('MCP_ENABLED', False):
                socketio.start_background_task(_load_user_mcp_servers, app, user_id, username)
        else:
            logger.info(f"WebSocket 客户端已连接: {request.sid} (匿名)")
            emit('connected', {'status': 'connected', 'sid': request.sid})

    @socketio.on('disconnect')
    def handle_disconnect():
        """客户端断开连接。

        ⚠️ 不再无条件「后台生成继续」：用户关掉浏览器后还在烧 token 纯属浪费。
        但也不能断连就立刻停 —— 前端配置是 reconnectionAttempts=5 /
        reconnectionDelay=1000，网络抖动和刷新页面都会短暂断开，立刻停会误杀。

        所以走**宽限期**：等 GENERATION_DISCONNECT_GRACE_SECONDS 秒，
        若该用户仍无任何存活连接，才停掉他名下还在生成中的任务。

        判定依据是「该用户还有没有连接」，**不是**「房间还有没有人」：
        前端切换对话时会 emit('leave')（chat.js loadMessages），人还在线
        但房间已空，按房间判会误杀正在跑的生成。
        """
        # ⚠️ 必须先把 sid / user_id 取成局部变量：后台 greenlet 里没有
        #    request 上下文，访问 request.sid 会报错。
        sid = request.sid
        user_id = _connected_users.pop(sid, None)
        logger.info(f"WebSocket 客户端已断开: {sid}, user_id={user_id}")

        # 匿名用户（未登录）名下的生成任务无法归属，保持原行为不动。
        if user_id is None:
            return

        # 用闭包里的 app 而非 current_app：与本模块其他 handler 一致，
        # 且不依赖 flask_socketio 是否已 push app context。
        grace = app.config.get("GENERATION_DISCONNECT_GRACE_SECONDS", 30)
        if grace <= 0:
            logger.info("GENERATION_DISCONNECT_GRACE_SECONDS<=0，断连后不停止后台生成")
            return

        from app import socketio as _socketio
        _socketio.start_background_task(
            _stop_orphaned_generations, app, user_id, grace
        )

    @socketio.on('join')
    def handle_join(data):
        """加入对话房间"""
        conv_id = data.get('conversation_id')
        if conv_id:
            room = f"conv_{conv_id}"
            join_room(room)
            logger.info(f"客户端 {request.sid} 加入房间: {room}")

            # 检查是否有正在进行的生成任务，如果有则恢复
            with app.app_context():
                last_msg = Message.query.filter_by(
                    conversation_id=int(conv_id),
                    role='assistant',
                    status='generating'
                ).order_by(Message.id.desc()).first()

                if last_msg and last_msg.id in _active_generations:
                    gen_info = _active_generations[last_msg.id]
                    if gen_info['status'] == 'generating':
                        emit('generation_resume', {
                            'message_id': last_msg.id,
                            'content': gen_info['content']
                        })

    @socketio.on('leave')
    def handle_leave(data):
        """离开对话房间"""
        conv_id = data.get('conversation_id')
        if conv_id:
            room = f"conv_{conv_id}"
            leave_room(room)
            logger.info(f"客户端 {request.sid} 离开房间: {room}")

    @socketio.on('chat_message')
    def handle_chat_message(data):
        """处理聊天消息：创建消息记录 + 启动后台生成线程"""
        conv_id = data.get('conversation_id')
        content = data.get('content', '').strip()
        model = data.get('model')
        image_urls = data.get('image_urls', [])

        if not conv_id or not content:
            emit('error', {'message': '缺少必要参数'})
            return

        with app.app_context():
            # 输入安全过滤
            is_safe, filtered_text, warning = filter_input(content)
            if not is_safe:
                user_msg = Message(
                    conversation_id=int(conv_id), role='user',
                    content=content, image_urls=image_urls, status='completed'
                )
                db.session.add(user_msg)
                assistant_msg = Message(
                    conversation_id=int(conv_id), role='assistant',
                    content=f"⚠️ {warning}\n\n为了安全起见，我无法处理包含潜在注入指令的输入。请重新描述你的问题。",
                    status='completed'
                )
                db.session.add(assistant_msg)
                db.session.commit()
                emit('message_created', {
                    'message_id': assistant_msg.id,
                    'user_message_id': user_msg.id,
                    'status': 'completed'
                })
                emit('generation_completed', {
                    'message_id': assistant_msg.id,
                    'content': assistant_msg.content
                })
                return

            # 创建用户消息
            user_msg = Message(
                conversation_id=int(conv_id),
                role='user',
                content=content,
                image_urls=image_urls,
                status='completed'
            )
            db.session.add(user_msg)

            # 创建助手消息（空内容，状态为 generating）
            assistant_msg = Message(
                conversation_id=int(conv_id),
                role='assistant',
                content='',
                status='generating'
            )
            db.session.add(assistant_msg)
            db.session.commit()

            msg_id = assistant_msg.id

            # 更新对话时间
            conv = db.session.get(Conversation, int(conv_id))
            if conv:
                conv.updated_at = db.func.now()
                db.session.commit()

            # 自动生成标题（第一条消息）
            user_msg_count = Message.query.filter_by(
                conversation_id=int(conv_id), role='user'
            ).count()
            if user_msg_count == 1:
                try:
                    from app.routes.chat import _auto_title
                    _auto_title(int(conv_id), content)
                except Exception as e:
                    logger.warning(f"自动生成标题失败: {e}")

            # 通知客户端消息已创建
            emit('message_created', {
                'message_id': msg_id,
                'user_message_id': user_msg.id,
                'status': 'generating'
            }, room=request.sid)

            # 启动后台生成任务（使用 socketio.start_background_task 确保 WebSocket 事件能正常推送）
            room = f"conv_{conv_id}"
            stop_event = threading.Event()
            
            # 从全局连接字典中获取当前 WebSocket 连接的用户 ID（用于工具权限隔离）
            user_id = _connected_users.get(request.sid)
            
            # 使用 socketio.start_background_task 启动后台任务
            from app import socketio
            socketio.start_background_task(
                generate_ai_response,
                app, int(conv_id), msg_id, content, model, image_urls, room, stop_event, user_id
            )

            # 记录生成任务
            _active_generations[msg_id] = {
                'content': '',
                'stop_event': stop_event,
                'status': 'generating',
                # room 用于断连宽限期检查：判断这个对话还有没有人在线
                'room': room,
                # user_id 用于断连时反查「这个用户有哪些在跑的生成任务」。
                # 不能按 room 判：前端切换对话会 emit('leave')（chat.js loadMessages），
                # 人还在线但房间空了，按房间判会误杀正在跑的生成。
                'user_id': user_id,
            }

            logger.info(f"启动生成任务: message_id={msg_id}, conversation_id={conv_id}")

    @socketio.on('stop_generation')
    def handle_stop_generation(data):
        """停止生成 — 只设置 stop_event，不直接操作数据库。
        数据库保存和事件通知由 generate_ai_response 线程统一处理，
        避免双重写入和双重事件。"""
        msg_id = data.get('message_id')
        if msg_id and msg_id in _active_generations:
            gen_info = _active_generations[msg_id]
            gen_info['stop_event'].set()
            logger.info(f"已请求停止生成: message_id={msg_id}")

    @socketio.on('tool_confirm_response')
    def handle_tool_confirm_response(data):
        """接收用户对危险工具调用的确认结果（允许/拒绝）。

        ai_service.stream_response 在发起确认请求后会阻塞在 threading.Event 上
        （最长 CONFIRM_TIMEOUT_SECONDS），本 handler 负责唤醒它。

        ⚠️ 安全要点：
        - **必须做归属校验**。confirm_id 形如 `{conv_id}_{tool_call_id}`，可猜测，
          任何人都能构造。所以从 _connected_users 取当前连接的 user_id 传给
          resolve_tool_confirmation 比对 pending 记录里的发起者 ——
          否则用户 A 可以批准用户 B 正在等待的危险操作（水平越权）。
        - **user_id 取自服务端会话状态，绝不取自客户端传参**。
          若信任 data 里的 user_id，攻击者直接填受害者的 id 即可绕过校验。
        - approved 只接受布尔真值，缺字段时按拒绝处理（fail-safe，
          危险操作宁可默认不执行）。
        """
        if not isinstance(data, dict):
            logger.warning("tool_confirm_response 收到非法数据格式: %r", type(data).__name__)
            return

        confirm_id = data.get('confirm_id')
        if not confirm_id:
            logger.warning("tool_confirm_response 缺少 confirm_id")
            return

        # 归属校验所需的 user_id 来自服务端记录的连接状态，不信任客户端
        user_id = _connected_users.get(request.sid)
        approved = bool(data.get('approved', False))

        from app.services.ai_service import resolve_tool_confirmation
        resolved = resolve_tool_confirmation(confirm_id, approved, user_id=user_id)

        if not resolved:
            # 未匹配到待确认项：id 不存在、已超时被清理、或归属校验失败。
            # 必须回告前端，否则弹窗会一直挂着等不到任何结果（用户以为卡死）。
            emit('tool_confirm_error', {
                'confirm_id': confirm_id,
                'error': '该确认请求已失效或无权操作',
            })


def _load_user_mcp_servers(app, user_id, username):
    """后台任务：懒连接该用户定制的 MCP 服务器。

    为什么需要：用户定制服务器不在启动时连接（否则要为每个用户 spawn 子进程，
    启动时间与内存不可控）。进程重启后，它们的配置虽在数据库里，
    但不会自动重连，工具也就不会出现在模型的工具列表中。
    因此在用户上线时补连一次。

    ⚠️ 运行在独立 greenlet，必须自建 app_context；
       且异常必须吞掉 —— 后台任务抛错会污染日志且无人处理。
    """
    try:
        with app.app_context():
            if not current_app.config.get('MCP_ENABLED', False):
                return
            from app.services import mcp_service
            results = mcp_service.ensure_user_servers_connected(user_id)
            if results:
                ok = [n for n, v in results.items() if v]
                failed = [n for n, v in results.items() if not v]
                logger.info(
                    f"用户 {username}(id={user_id}) 上线懒连接 MCP: "
                    f"成功 {ok or '无'}" + (f", 失败 {failed}" if failed else "")
                )
    except Exception as e:
        logger.warning(f"用户 {username}(id={user_id}) 的 MCP 懒连接失败: {e}")


def _stop_orphaned_generations(app, user_id, grace_seconds):
    """断连宽限期检查：若该用户确实已全部离线，停掉他名下仍在生成中的任务。

    设计要点（每一条都是踩过坑换来的）：

    1. **幂等，不维护 timer 句柄**。这里只 sleep 然后判断，重连时不需要
       「取消」任何东西 —— 用户回来后 `_connected_users` 里又有他的 sid，
       检查自然落空。若改成「断连启定时器 + 重连取消定时器」，就要处理
       取消与触发的竞态（定时器已开始执行时才收到重连）。

    2. **判活要分两步：`_connected_users` 管归属，`is_connected` 管存活**。
       `_connected_users` 是本模块自己维护的 sid→user_id，只有它知道「这个连接
       是谁的」，但多标签页场景下「断开一个标签页」不等于「用户离线」，所以不能
       只用它判活。socketio 的 `manager.is_connected(sid, '/')` 才是存活的权威
       数据源（查的是 manager.rooms，并且把处于 pending_disconnect 的 sid 判为
       False）。

       ⚠️ 另外，**判定必须放在 sleep 之后，不能在 disconnect handler 里直接判**。
       socketio 的 `_handle_disconnect` 顺序是：pre_disconnect（只把 sid 记进
       pending_disconnect，不清房间）→ 触发 disconnect handler → 才 manager.disconnect。
       也就是说 handler 执行的那一刻房间还没清理，「房间为空」永远不成立。
       本函数靠 eventlet.sleep 让出 hub，等清理跑完再判。

    3. **只停 status=='generating' 的任务**。已完成/已出错的记录在
       _active_generations 里还会滞留 10 秒（cleanup 延迟），不能误碰。

    4. **stop_event.set() 是唯一动作，不写数据库**。与 handle_stop_generation
       保持同一约定：保存与事件通知统一由 generate_ai_response 线程收尾，
       避免双重写入和双重事件。
    """
    import eventlet

    eventlet.sleep(grace_seconds)

    with app.app_context():
        from app import socketio

        manager = getattr(getattr(socketio, "server", None), "manager", None)
        if manager is None:
            logger.warning("无法获取 socketio manager，跳过孤儿生成任务清理")
            return

        # 该用户名下所有仍然存活的连接（多标签页 / 多设备）
        alive_sids = [
            sid for sid, uid in list(_connected_users.items())
            if uid == user_id and manager.is_connected(sid, '/')
        ]
        if alive_sids:
            logger.info(
                f"用户 {user_id} 断连 {grace_seconds}s 后仍有 {len(alive_sids)} "
                f"个存活连接（{alive_sids}），保留后台生成任务"
            )
            return

        stopped = []
        for msg_id, gen in list(_active_generations.items()):
            if gen.get('user_id') != user_id:
                continue
            if gen.get('status') != 'generating':
                continue
            ev = gen.get('stop_event')
            if ev is None or ev.is_set():
                continue
            ev.set()
            stopped.append(msg_id)

        if stopped:
            logger.info(
                f"用户 {user_id} 已离线超过 {grace_seconds}s，"
                f"停止 {len(stopped)} 个后台生成任务以节省成本: {stopped}"
            )
        else:
            logger.debug(
                f"用户 {user_id} 已离线，但名下无进行中的生成任务"
            )

def generate_ai_response(app, conv_id, msg_id, user_content, model, image_urls, room, stop_event, user_id=None):
    """后台生成 AI 回复（独立线程）。

    ⚠️ 「前端断开不影响」已不再成立：断开超过宽限期会被
    _stop_orphaned_generations 置 stop_event 终止（见 handle_disconnect）。
    这是有意的成本取舍 —— 没人看的生成继续烧 token 毫无意义。
    """
    with app.app_context():
        try:
            # 1. 构建上下文（根据模型自动计算上下文窗口）
            ctx_service = ContextService(model=model)

            # 上下文压缩检查
            ai_svc = AIService(model=model)
            if ctx_service.should_compress(conv_id):
                ctx_service.compress_context(conv_id, ai_svc)

            messages = ctx_service.build_context(conv_id)
            if not messages:
                messages = [{"role": "user", "content": user_content}]

            # 2. 检查缓存
            cache_enabled = current_app.config.get("CACHE_ENABLED", False)
            context_hash = None
            if cache_enabled:
                from app.services.cache_service import hash_context
                context_hash = hash_context(messages)
                cached = cache_service.get(user_content, context_hash)
                if cached:
                    _send_token(room, msg_id, cached)
                    _finish_generation(msg_id, cached, room, [],
                                       user_content=user_content, conv_id=conv_id)
                    return

            # 3. 流式生成 AI 回复
            full_content = ''
            last_save_len = 0
            tool_calls_log = []
            token_usage = {'input': 0, 'output': 0, 'cached': 0}  # 存储token用量

            def on_chunk(text):
                nonlocal full_content, last_save_len
                full_content += text
                if msg_id in _active_generations:
                    _active_generations[msg_id]['content'] = full_content
                # 实时保存到数据库（每 2000 字符保存一次）
                if len(full_content) - last_save_len >= 2000:
                    _save_progress(msg_id, full_content)
                    last_save_len = len(full_content)

            def on_tool_call(tc, result):
                tool_info = {
                    "id": tc.get("id", ""),
                    "type": "function",
                    "function": {
                        "name": tc["function"]["name"],
                        "arguments": tc["function"]["arguments"],
                    },
                    "_result": result[:500] if result else "",
                }
                tool_calls_log.append(tool_info)
                _send_tool_calls(room, msg_id, [tool_info])
            
            def on_usage(input_tokens, output_tokens, cached_tokens=0):
                """记录token用量"""
                token_usage['input'] = input_tokens
                token_usage['output'] = output_tokens
                token_usage['cached'] = cached_tokens

            def on_reset_content():
                """工具调用完成、开启下一轮前：丢弃本轮引导性正文，只保留最终轮答案"""
                nonlocal full_content, last_save_len
                full_content = ''
                last_save_len = 0
                if msg_id in _active_generations:
                    _active_generations[msg_id]['content'] = ''
                _save_progress(msg_id, '')
                _reset_content(room, msg_id)

            def on_confirm_request(confirm_data):
                """危险工具需要用户确认时，把请求推给前端。

                ⚠️ 这个回调必须传，否则 ai_service 里
                `if is_dangerous_tool(...) and on_confirm_request and conversation_id`
                的条件会短路 —— 危险工具会**不经任何确认直接执行**（fail-open）。
                这正是修复前的状态：回调从未被传入，等于确认机制形同虚设。
                """
                _send_confirm_request(room, msg_id, confirm_data)

            # 使用 AIService 生成
            ai = AIService(model=model)
            for token in ai.stream_response(
                messages,
                on_chunk=on_chunk,
                on_tool_call=on_tool_call,
                stop_event=stop_event,
                on_confirm_request=on_confirm_request,
                conversation_id=conv_id,
                user_id=user_id,
                on_usage=on_usage,
                on_reset_content=on_reset_content
            ):
                if stop_event.is_set():
                    break
                _send_token(room, msg_id, token)

            # 4. 统一处理完成/停止（所有数据库操作和事件通知都在这里）
            logger.info(f"生成结束: message_id={msg_id}, full_content_len={len(full_content)}, stopped={stop_event.is_set()}, tokens={token_usage}")
            
            if stop_event.is_set():
                final_content = full_content or '[已停止]'
                _finish_generation(msg_id, final_content, room, tool_calls_log,
                                   interrupted=True, user_content=user_content,
                                   input_tokens=token_usage['input'], 
                                   output_tokens=token_usage['output'],
                                   cached_tokens=token_usage['cached'],
                                   conv_id=conv_id)
            else:
                # 添加免责声明
                disclaimer = get_disclaimer()
                if disclaimer and disclaimer.strip() not in full_content:
                    full_content += f"\n\n{disclaimer}"
                    _send_token(room, msg_id, f"\n\n{disclaimer}")

                # 正常完成（含结果验证）
                _finish_generation(msg_id, full_content, room, tool_calls_log,
                                   interrupted=False, user_content=user_content,
                                   context_hash=context_hash, cache_enabled=cache_enabled,
                                   input_tokens=token_usage['input'], 
                                   output_tokens=token_usage['output'],
                                   cached_tokens=token_usage['cached'],
                                   conv_id=conv_id)

            logger.info(f"生成完成: message_id={msg_id}, 内容长度={len(full_content)}")

        except Exception as e:
            logger.error(f"生成失败: {e}", exc_info=True)
            # 生成出错时也要更新数据库状态，避免一直停留在 generating
            _error_generation(msg_id, str(e), room)


def _finish_generation(msg_id, content, room, tool_calls_log, interrupted=False,
                       user_content=None, context_hash=None, cache_enabled=False,
                       input_tokens=0, output_tokens=0, cached_tokens=0, conv_id=None):
    """统一的生成完成处理：保存数据库 + 结果验证 + 通知客户端。
    无论是正常完成、被中断、还是出错，都只调用此函数一次。

    conv_id 仅用于 webhook 通知（fire_webhook 需要**对话 ID** 而非消息 ID 来
    查配置）。默认 None 以保持向后兼容：未传时跳过 webhook，不会误用 msg_id。
    """
    from app import socketio

    # 更新全局状态
    status = 'stopped' if interrupted else 'completed'
    if msg_id in _active_generations:
        _active_generations[msg_id]['status'] = status

    # 保存到数据库
    try:
        logger.info(f"保存生成结果: message_id={msg_id}, content_len={len(content)}, status={status}, input_tokens={input_tokens}, output_tokens={output_tokens}, cached_tokens={cached_tokens}")
        msg = db.session.get(Message, msg_id)
        if msg:
            msg.content = content
            msg.status = status
            msg.interrupted = interrupted
            msg.tool_calls = tool_calls_log or []
            msg.input_tokens = input_tokens
            msg.output_tokens = output_tokens
            msg.cached_tokens = cached_tokens
            msg.token_count = input_tokens + output_tokens  # 总数
            db.session.commit()
            logger.info(f"生成结果已保存到数据库: message_id={msg_id}")

            conv = db.session.get(Conversation, msg.conversation_id)
            if conv:
                conv.updated_at = db.func.now()
                db.session.commit()
        else:
            logger.error(f"消息不存在: message_id={msg_id}")
    except Exception as e:
        logger.error(f"保存生成结果失败: {e}", exc_info=True)
        db.session.rollback()

    # 结果验证（仅正常完成时）
    if not interrupted and current_app.config.get("VERIFY_ENABLED", False):
        try:
            socketio.emit('verifying', {
                'message_id': msg_id
            }, room=room)

            verifier = VerifierService()
            verify_result = verifier.verify_answer(
                question=user_content or "",
                answer=content,
            )
            if verify_result.get("status") != "skipped":
                msg = db.session.get(Message, msg_id)
                if msg:
                    msg.verification = verify_result
                    db.session.commit()

            socketio.emit('verified', {
                'message_id': msg_id,
                'verification': verify_result
            }, room=room)
        except Exception as verify_err:
            logger.warning(f"结果验证异常: {verify_err}")
            socketio.emit('verified', {
                'message_id': msg_id,
                'verification': {'status': 'skipped'}
            }, room=room)

    # 写入缓存（仅正常完成、无工具调用时）
    if not interrupted and cache_enabled and not tool_calls_log:
        try:
            cache_service.set(user_content, content, context_hash, ttl_hours=1)
        except Exception as e:
            logger.warning(f"缓存写入失败: {e}")

    # 通知客户端最终状态
    if interrupted:
        socketio.emit('generation_stopped', {
            'message_id': msg_id,
            'content': content
        }, room=room)
    else:
        socketio.emit('generation_completed', {
            'message_id': msg_id,
            'content': content
        }, room=room)
        
        # Trigger webhook notification if configured
        # ⚠️ 必须传 conv_id（对话 ID），不是 msg_id —— fire_webhook 用对话 ID
        # 查注册配置。此前误传 msg_id 导致 webhook 永远查不到配置、静默失效。
        if conv_id is not None:
            try:
                from app.services.webhook_service import fire_webhook
                fire_webhook('conversation.completed', conv_id)
            except Exception as webhook_err:
                logger.warning(f"Webhook notification failed: {webhook_err}")
        else:
            logger.warning(
                "跳过 webhook 通知：_finish_generation 未收到 conv_id（message_id=%s）",
                msg_id)

    # 延迟清理全局状态（给客户端时间接收事件）
    def cleanup():
        import eventlet
        eventlet.sleep(10)
        _active_generations.pop(msg_id, None)

    from app import socketio
    socketio.start_background_task(cleanup)


# ========== 辅助函数 ==========

def _send_token(room, msg_id, token):
    """发送 token 给房间内的所有客户端"""
    from app import socketio
    socketio.emit('token', {
        'message_id': msg_id,
        'token': token
    }, room=room)
    # 让出控制权给 eventlet 事件循环，确保事件被发送
    import eventlet
    eventlet.sleep(0)


def _send_tool_calls(room, msg_id, tool_calls):
    """发送工具调用信息给客户端"""
    from app import socketio
    socketio.emit('tool_calls', {
        'message_id': msg_id,
        'tool_calls': tool_calls
    }, room=room)


def _send_confirm_request(room, msg_id, confirm_data):
    """通知客户端：有个危险工具调用需要用户确认。

    发到 room（`conv_{conv_id}`）而不是单个 sid —— 同一对话在多个标签页打开时，
    任一页面都能应答，用户在哪个页面点都算数。

    timeout 字段给前端做倒计时提示用：超时后服务端按"拒绝"处理，
    若前端不提示，用户会以为弹窗卡住了。
    """
    from app import socketio
    from app.services.ai_service import CONFIRM_TIMEOUT_SECONDS
    socketio.emit('tool_confirm_request', {
        'message_id': msg_id,
        'confirm_id': confirm_data.get('confirm_id'),
        'tool_name': confirm_data.get('tool_name'),
        'description': confirm_data.get('description'),
        'arguments': confirm_data.get('arguments'),
        'timeout': CONFIRM_TIMEOUT_SECONDS,
    }, room=room)


def _reset_content(room, msg_id):
    """通知客户端清空当前已累积的正文（工具调用后开启新一轮答案时使用）。
    工具调用卡片由前端自行保留，不受影响。"""
    from app import socketio
    socketio.emit('content_reset', {
        'message_id': msg_id
    }, room=room)


def _save_progress(msg_id, content):
    """保存生成进度到数据库"""
    try:
        msg = db.session.get(Message, msg_id)
        if msg:
            msg.content = content
            msg.status = 'generating'
            db.session.commit()
    except Exception as e:
        logger.error(f"保存进度失败: {e}")
        db.session.rollback()


def _error_generation(msg_id, error, room):
    """生成失败"""
    from app import socketio

    if msg_id in _active_generations:
        _active_generations[msg_id]['status'] = 'error'

    try:
        msg = db.session.get(Message, msg_id)
        if msg:
            msg.status = 'error'
            msg.content = f"[生成失败: {error}]"
            db.session.commit()
    except Exception as e:
        logger.error(f"保存错误状态失败: {e}")
        db.session.rollback()

    socketio.emit('generation_error', {
        'message_id': msg_id,
        'error': '回复失败，请重试'
    }, room=room)

    def cleanup():
        import time
        time.sleep(10)
        _active_generations.pop(msg_id, None)

    cleanup_thread = threading.Thread(target=cleanup)
    cleanup_thread.daemon = True
    cleanup_thread.start()
