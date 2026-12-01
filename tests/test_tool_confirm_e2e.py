"""危险工具确认机制的**真实 socketio 链路**集成测试。

与 test_tool_confirmation.py 的区别：
  - 那份用假 socketio 对象捕获 handler 闭包、mock request.sid 来驱动；
  - 这份用 flask_socketio 官方的 SocketIOTestClient，走**真实的**
    connect 握手（含 JWT 认证 → _connected_users 写入）→ emit → handler
    → resolve → 唤醒等待中的工具循环。

为什么需要：handler 层测试是 mock 出来的，它验证了 handler 的逻辑正确，
但没验证"这条链路真的接得上"—— 比如事件名拼错、auth 没透传、
_connected_users 的 sid 与 handler 里读的 request.sid 不一致，
这些问题在 mock 测试里全都看不出来，却会让功能整体失效。
"""
import threading
import time
from types import SimpleNamespace

import pytest

from app.services import ai_service as svc
from app.services.ai_service import _pending_tool_confirmations


@pytest.fixture(autouse=True)
def _clear_pending():
    _pending_tool_confirmations.clear()
    yield
    _pending_tool_confirmations.clear()


def _chunk(tool_calls=None, content=None):
    delta = SimpleNamespace(tool_calls=tool_calls, content=content)
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta)] if (tool_calls or content) else [],
        usage=None,
    )


def _tool_call_chunk(tc_id, name, args):
    return _chunk(tool_calls=[SimpleNamespace(
        index=0, id=tc_id,
        function=SimpleNamespace(name=name, arguments=args),
    )])


def _fake_llm(rounds):
    """假的 chat.completions.create，按轮次返回流式响应。"""
    class _Completions:
        def __init__(self):
            self.n = 0

        def create(self, **kwargs):
            idx = min(self.n, len(rounds) - 1)
            self.n += 1
            return iter(rounds[idx])

    return SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))


def _sid_from_handshake(client):
    """从 connect 握手回传的 `connected` 事件里取出 socketio sid。

    ⚠️ 为什么不能直接用 client 的属性：SocketIOTestClient **没有** `sid` 属性
    （只有 engine.io 层的 `eio_sid`，与 handler 里 `request.sid` 读到的不是同一个）。
    handle_connect 的两个分支（已认证 / 匿名）都会 emit
    `{'status': 'connected', 'sid': request.sid}`，所以从收到的事件里取，
    拿到的就是 handler 做归属校验时实际看到的那个 sid。
    """
    received = client.get_received()
    connected = [m for m in received if m["name"] == "connected"]
    assert len(connected) == 1, (
        f"握手应回传一个 connected 事件，实际收到 {received}"
    )
    sid = connected[0]["args"][0]["sid"]
    assert sid, "connected 事件必须带 sid"
    return sid


@pytest.fixture
def auth_socket_client(app, db, test_user):
    """以 test_user 身份建立**真实** socketio 连接。

    走完整 connect 握手：handle_connect 会校验 JWT 并把
    _connected_users[sid] = user.id 写进去 —— 这正是 handler 做归属校验的数据源。
    sid 通过握手回传的 connected 事件取得（见 _sid_from_handshake）。
    """
    from app import socketio
    from app.services.auth_service import generate_token
    from app.websocket import _connected_users

    with app.app_context():
        token = generate_token(test_user.id)

    client = socketio.test_client(app, auth={"token": token})
    assert client.is_connected(), "socketio 测试客户端未能连接"

    sid = _sid_from_handshake(client)
    # 握手确实建立了身份映射，否则后面测的归属校验是空场景
    assert _connected_users.get(sid) == test_user.id, (
        f"connect 握手未写入 _connected_users[{sid}]={_connected_users.get(sid)}"
    )

    yield client, sid, test_user

    _connected_users.pop(sid, None)
    client.disconnect()


class TestRealSocketRoundTrip:
    """真实链路：前端 emit → handler → resolve → 工具执行/跳过。"""

    def test_approve_through_real_socket_executes_tool(
        self, app, db, monkeypatch, auth_socket_client, test_user
    ):
        """完整闭环：危险工具触发确认 → 真实 socket 批准 → 工具执行。"""
        client, sid, user = auth_socket_client

        monkeypatch.setattr(svc, "get_tools", lambda uid=None: [{"type": "function"}])
        executed = []
        monkeypatch.setattr(
            svc, "execute_tool",
            lambda name, args, user_id=None: executed.append(name) or '{"ok": true}',
        )
        monkeypatch.setattr(svc, "CONFIRM_TIMEOUT_SECONDS", 5)

        rounds = [
            [_tool_call_chunk("call_rt1", "run_shell", '{"command": "ls"}')],
            [_chunk(content="完成")],
        ]
        ai = svc.AIService.__new__(svc.AIService)
        ai.client = _fake_llm(rounds)
        ai.model = "fake"
        ai.fallback_model = ""

        confirm_seen = threading.Event()
        captured = {}

        def on_confirm_request(data):
            captured.update(data)
            confirm_seen.set()

        # 客户端侧：收到确认后，用**真实 socket** 回传批准
        def responder():
            assert confirm_seen.wait(timeout=5), "未收到确认请求"
            client.emit("tool_confirm_response", {
                "confirm_id": captured["confirm_id"],
                "approved": True,
            })

        threading.Thread(target=responder, daemon=True).start()

        with app.app_context():
            for _ in ai.stream_response(
                [{"role": "user", "content": "do it"}],
                on_confirm_request=on_confirm_request,
                conversation_id=42,
                user_id=user.id,
            ):
                pass

        assert executed == ["run_shell"], "真实链路批准后工具必须执行"

    def test_reject_through_real_socket_blocks_tool(
        self, app, db, monkeypatch, auth_socket_client, test_user
    ):
        client, sid, user = auth_socket_client

        monkeypatch.setattr(svc, "get_tools", lambda uid=None: [{"type": "function"}])
        executed = []
        monkeypatch.setattr(
            svc, "execute_tool",
            lambda name, args, user_id=None: executed.append(name) or '{"ok": true}',
        )
        monkeypatch.setattr(svc, "CONFIRM_TIMEOUT_SECONDS", 5)

        rounds = [
            [_tool_call_chunk("call_rt2", "run_shell", '{"command": "ls"}')],
            [_chunk(content="完成")],
        ]
        ai = svc.AIService.__new__(svc.AIService)
        ai.client = _fake_llm(rounds)
        ai.model = "fake"
        ai.fallback_model = ""

        confirm_seen = threading.Event()
        captured = {}

        def on_confirm_request(data):
            captured.update(data)
            confirm_seen.set()

        def responder():
            ok = confirm_seen.wait(timeout=5)
            assert ok, "responder 未收到确认请求"
            client.emit("tool_confirm_response", {
                "confirm_id": captured["confirm_id"],
                "approved": False,
            })

        # ⚠️ 必须记录 resolve 是否被真正调用。只断言 executed == [] 会**假通过**：
        # 链路断开时 emit 无人接收 → 主循环超时 → 工具同样不执行，断言照样成立。
        # 所以这里同时要求：resolve 被调用过、且返回 True（说明匹配上了 pending）。
        resolve_calls = []
        real_resolve = svc.resolve_tool_confirmation

        def spy(confirm_id, approved, user_id=None):
            # ⚠️ 必须**先 append 再调 real_resolve**。
            # real_resolve 内部会 set event 唤醒主循环，若顺序颠倒，主线程可能在
            # append 完成前就跑到断言处读到空列表（实测踩过：calls=[] 但功能正常）。
            resolve_calls.append({"approved": approved})
            rv = real_resolve(confirm_id, approved, user_id=user_id)
            resolve_calls[-1]["rv"] = rv
            return rv

        monkeypatch.setattr(svc, "resolve_tool_confirmation", spy)

        responder_thread = threading.Thread(target=responder, daemon=True)
        responder_thread.start()

        t0 = time.time()
        with app.app_context():
            for _ in ai.stream_response(
                [{"role": "user", "content": "do it"}],
                on_confirm_request=on_confirm_request,
                conversation_id=42,
                user_id=user.id,
            ):
                pass
        elapsed = time.time() - t0

        # 等 responder 收尾，否则其 emit/断言可能在主线程之后才跑完
        responder_thread.join(timeout=5)
        assert not responder_thread.is_alive(), "responder 线程未结束"

        assert executed == [], "真实链路拒绝后工具不得执行"
        assert len(resolve_calls) == 1, (
            f"handler 应调用 resolve 一次（链路断开则为 0 次），实际 {resolve_calls}"
        )
        assert resolve_calls[0]["rv"] is True, "拒绝也应匹配到 pending 记录"
        assert resolve_calls[0]["approved"] is False
        assert elapsed < 5, (
            f"应在用户拒绝时立即返回，实际耗时 {elapsed:.1f}s（≥超时说明走了超时兜底）"
        )

    def test_anonymous_socket_cannot_confirm(
        self, app, db, monkeypatch, second_user
    ):
        """匿名连接（无 JWT）提交的确认必须被拒。

        这条走真实 connect 且不带 token → _connected_users 里没有该 sid
        → handler 取到 user_id=None → resolve 拒绝。
        """
        from app import socketio
        from app.websocket import _connected_users

        client = socketio.test_client(app)   # 不带 auth
        assert client.is_connected()
        sid = _sid_from_handshake(client)
        assert _connected_users.get(sid) is None, "匿名连接不应有身份映射"

        entry = {
            "event": threading.Event(),
            "approved": False,
            "tool_name": "run_shell",
            "tool_args": "{}",
            "user_id": second_user.id,
        }
        _pending_tool_confirmations["42_call_anon"] = entry

        client.emit("tool_confirm_response", {
            "confirm_id": "42_call_anon", "approved": True,
        })

        assert not entry["event"].is_set(), "匿名连接不得确认危险操作"
        assert entry["approved"] is False

        # 应收到失效回告（否则前端弹窗永久挂着）
        received = client.get_received()
        assert any(m["name"] == "tool_confirm_error" for m in received), (
            f"匿名确认失败应回告 tool_confirm_error，实际收到 {received}"
        )

        _connected_users.pop(sid, None)
        client.disconnect()

    def test_cross_user_confirm_rejected_over_real_socket(
        self, app, db, second_user, monkeypatch
    ):
        """用户 B 用自己合法登录的连接，去批准用户 A 的确认 → 必须被拒。"""
        from app import socketio
        from app.services.auth_service import generate_token
        from app.websocket import _connected_users

        with app.app_context():
            token = generate_token(second_user.id)
        client = socketio.test_client(app, auth={"token": token})
        sid = _sid_from_handshake(client)
        assert _connected_users.get(sid) == second_user.id, (
            "前置条件：B 的连接必须已认证为 second_user"
        )

        entry = {
            "event": threading.Event(),
            "approved": False,
            "tool_name": "execute_code",
            "tool_args": "{}",
            "user_id": 777777,          # 受害者，不是 second_user
        }
        _pending_tool_confirmations["99_call_victim"] = entry

        # ⚠️ 只断言 event 未 set / approved 为 False 会**假通过**：
        # 链路断开时 emit 无人接收，entry 同样不会被修改。
        # 所以要同时证明「handler 确实收到并处理了，只是校验没过」：
        #   ① resolve 被调用一次且返回 False；
        #   ② 客户端收到 tool_confirm_error 回告（链路断了就收不到）。
        resolve_calls = []
        real_resolve = svc.resolve_tool_confirmation

        def spy(confirm_id, approved, user_id=None):
            rv = real_resolve(confirm_id, approved, user_id=user_id)
            resolve_calls.append({"confirm_id": confirm_id, "user_id": user_id,
                                  "rv": rv})
            return rv

        monkeypatch.setattr(svc, "resolve_tool_confirmation", spy)

        client.emit("tool_confirm_response", {
            "confirm_id": "99_call_victim", "approved": True,
        })

        assert not entry["event"].is_set(), "跨用户批准必须被拒"
        assert entry["approved"] is False

        assert len(resolve_calls) == 1, (
            f"handler 应调用 resolve 一次（链路断开则为 0 次），实际 {resolve_calls}"
        )
        assert resolve_calls[0]["user_id"] == second_user.id, (
            "handler 传给 resolve 的必须是**服务端会话**里的 user_id（B 自己），"
            "而非客户端伪造的受害者 id"
        )
        assert resolve_calls[0]["rv"] is False, "归属不符时 resolve 必须返回 False"

        received = client.get_received()
        assert any(m["name"] == "tool_confirm_error" for m in received), (
            f"越权确认失败应回告 tool_confirm_error，实际收到 {received}"
        )

        _connected_users.pop(sid, None)
        client.disconnect()
