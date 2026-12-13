"""
AI 服务：流式响应、工具调用循环、Token 统计、多模态支持、重试与降级
"""
import json
import logging
import threading
from openai import OpenAI
from flask import current_app
from langsmith import traceable
from app.services.tool_service import get_tools, execute_tool, is_dangerous_tool, get_dangerous_tool_reason
from app.utils import estimate_tokens

logger = logging.getLogger(__name__)

# 全局存储待确认的工具调用事件
_pending_tool_confirmations = {}

# 工具调用最大轮次，防止模型陷入工具调用死循环
MAX_TOOL_ROUNDS = 10

# 等待用户确认危险工具的最长时间（秒）。超时按"拒绝"处理（fail-safe）。
#
# 抽成模块常量而非硬编码的三个理由：
#   1. websocket.handle_tool_confirm_response 的文档要引用它；
#   2. 前端需要据此提示用户"多久不操作会自动取消"；
#   3. 测试可以 monkeypatch 成 1~2 秒，否则每个超时用例都要干等 60 秒。
CONFIRM_TIMEOUT_SECONDS = 60


def resolve_tool_confirmation(confirm_id, approved, user_id=None):
    """由 WebSocket handler 调用，把用户的确认结果送回正在等待的工具调用。

    返回 True 表示成功唤醒了一个待确认项；False 表示未匹配（id 不存在/已过期/越权）。

    ⚠️ 三个设计要点：

    1. **绝不能在这里 pop 掉记录**。stream_response 的流程是
       `confirm_event.wait()` 返回后再 `_pending_tool_confirmations.pop(confirm_id)`，
       并从 pop 出来的数据里读 `approved`。如果这里先 pop，主循环拿到的就是 None，
       用户明明点了"允许"却仍会被判为拒绝 —— 这是最容易写错的一处。
       所以这里只**原地改** approved 字段，再 set 事件。

    2. **必须先写 approved 再 set 事件**。顺序反了会有竞态：
       主循环可能在 approved 还没写入时就被唤醒并读取，看到 False。

    3. **校验 user_id 归属**。confirm_id 形如 `{conv_id}_{tool_call_id}`，可猜测。
       不校验的话，用户 A 提交 B 的 confirm_id 就能批准 B 正在等待的危险操作。
       user_id 为 None（匿名连接）时一律拒绝，因为 pending 记录里存的是真实 user_id，
       匿名者不可能匹配上，显式拒绝比依赖不匹配更清楚。
    """
    entry = _pending_tool_confirmations.get(confirm_id)
    if entry is None:
        logger.warning("收到无效的确认响应: confirm_id=%s（不存在或已过期）", confirm_id)
        return False

    if user_id is None:
        logger.warning("匿名连接试图确认危险操作: confirm_id=%s", confirm_id)
        return False

    if entry.get("user_id") != user_id:
        logger.error(
            "确认归属校验失败（疑似越权）: confirm_id=%s, 发起者=%s, 尝试者=%s",
            confirm_id, entry.get("user_id"), user_id,
        )
        return False

    entry["approved"] = bool(approved)
    entry["event"].set()
    logger.info(
        "危险工具确认已解析: confirm_id=%s, tool=%s, approved=%s",
        confirm_id, entry.get("tool_name"), entry["approved"],
    )
    return True


class AIService:

    def __init__(self, model=None):
        self.client = OpenAI(
            api_key=current_app.config["OPENAI_API_KEY"],
            base_url=current_app.config["OPENAI_BASE_URL"],
        )
        self.model = model or current_app.config["OPENAI_MODEL"]
        self.fallback_model = current_app.config.get("FALLBACK_MODEL", "")

    def _call_with_retry(self, call_func, max_retries=None):
        """带重试和降级的 API 调用"""
        if max_retries is None:
            max_retries = current_app.config.get("MAX_RETRIES", 3)
        
        delay = current_app.config.get("RETRY_DELAY_SECONDS", 2)
        last_exception = None
        
        for attempt in range(max_retries + 1):
            try:
                return call_func()
            except Exception as e:
                last_exception = e
                
                if attempt == max_retries:
                    logger.error(f"API 调用失败，已达到最大重试次数: {e}")
                    raise
                
                # 指数退避
                import time
                wait_time = delay * (2 ** attempt)
                logger.warning(
                    f"API 调用失败 (尝试 {attempt + 1}/{max_retries + 1})，"
                    f"{wait_time}秒后重试: {e}"
                )
                time.sleep(wait_time)
        
        raise last_exception

    @traceable(name="chat_stream_response", run_type="llm")
    def stream_response(self, messages, on_chunk=None, on_tool_call=None, stop_event=None, on_confirm_request=None, conversation_id=None, user_id=None, on_usage=None, on_reset_content=None):
        """流式响应，支持token用量统计
        
        Args:
            on_usage: 回调函数，接收 (input_tokens, output_tokens, cached_tokens) 参数
            on_reset_content: 回调函数，工具调用完成、开启下一轮前调用，
                              用于通知外层丢弃本轮引导性正文，只保留最后一轮为正式答案
        """
        full_content = ""
        tool_calls_accumulator = {}
        total_input_tokens = 0
        total_output_tokens = 0
        total_cached_tokens = 0  # 缓存命中的token数
        tool_rounds = 0          # 工具调用轮次计数，防止死循环
        # 用户拒绝过危险工具 → 之后撤掉工具，不再给模型降级换工具的机会
        user_denied = False

        while True:
            if stop_event and stop_event.is_set():
                if on_usage:
                    on_usage(total_input_tokens, total_output_tokens)
                yield "[已打断]"
                return

            has_tool_calls = False

            # 撤掉工具强制模型收尾作答的两种情形：① 达到轮次上限；② 用户拒绝过危险工具。
            # 两者用同一招：tools=None + 注入 system 收尾提示。
            #
            # ⚠️ 这里刻意**不**用「提示只注入一次」的标志位守卫：那是死代码。
            #    下面的兜底拦截保证「撤工具后模型仍要调工具 → 立刻 break」，
            #    所以收尾提示注入之后循环必然终止，不存在第二次注入的路径。
            #    （实测：拒绝后 API 调用恰好 2 次——第 1 次带工具、第 2 次 tools=None
            #    拿到纯文本就 break；若第 2 次仍要调工具则被兜底拦截 break。）
            hit_round_cap = tool_rounds >= MAX_TOOL_ROUNDS
            if hit_round_cap or user_denied:
                tools = None
                if user_denied:
                    # ⚠️ 用户拒绝 ≠「这个工具不行，换一个」。
                    #    若此处只是 continue 而不撤工具，那条拒绝错误串就只是普通的
                    #    tool result，模型会合理地理解成「换条路再试」——于是每一次
                    #    人工拒绝都自动变成一次降级邀请。实测：拒绝 run_shell 后，
                    #    模型改用 list_dir（不在 DANGEROUS_TOOLS，不弹确认）拿到了
                    #    目录清单，等于绕过了人工确认这道关。
                    #    所以必须在这里关掉工具，把「拒绝」变成终止而不是改道。
                    logger.info("用户拒绝了危险工具调用，撤掉工具并强制收尾作答")
                    hint = (
                        "用户已明确拒绝本次工具调用，所有工具均已对你关闭。"
                        "禁止尝试用其他工具、其他参数或其他途径达成同一目的——"
                        "用户拒绝的是这件事本身，不只是某一个工具。"
                        "请基于已经获取到的信息直接作答；"
                        "如果已有信息不足以回答，就明确告知用户：因其拒绝了必要的操作，"
                        "本次无法完成该请求，并说明还需要哪些授权。不要编造未获取的内容。"
                    )
                else:
                    logger.warning(
                        f"工具调用已达最大轮次 {MAX_TOOL_ROUNDS}，撤掉工具强制模型直接作答"
                    )
                    hint = (
                        "你已达到本次对话的工具调用次数上限，不能再调用任何工具。"
                        "请基于已获取的信息直接给出最终回答；"
                        "如果信息不足以完整回答，请明确说明哪些部分无法确认。"
                    )
                messages = list(messages) + [{"role": "system", "content": hint}]
            else:
                tools = get_tools(user_id)
            
            # 带重试的 API 调用
            def call_api():
                return self.client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    tools=tools if tools else None,
                    tool_choice="auto" if tools else None,
                    stream=True,
                    stream_options={"include_usage": True}  # 请求返回usage信息
                )
            
            try:
                response = self._call_with_retry(call_api)
            except Exception as e:
                # 主模型失败，尝试降级模型
                if self.fallback_model and self.model != self.fallback_model:
                    logger.warning(f"主模型 {self.model} 失败，降级到 {self.fallback_model}")
                    original_model = self.model
                    self.model = self.fallback_model
                    try:
                        response = self._call_with_retry(call_api)
                        self.model = original_model  # 恢复
                    except Exception as fallback_error:
                        self.model = original_model
                        raise fallback_error
                else:
                    raise

            for chunk in response:
                if stop_event and stop_event.is_set():
                    if on_usage:
                        on_usage(total_input_tokens, total_output_tokens, total_cached_tokens)
                    yield "[已打断]"
                    return

                # 捕获token用量数据（在最后一个chunk中）
                if hasattr(chunk, 'usage') and chunk.usage:
                    total_input_tokens += chunk.usage.prompt_tokens
                    total_output_tokens += chunk.usage.completion_tokens
                    # 安全获取cached_tokens，兼容不提供此字段的提供商
                    if hasattr(chunk.usage, 'prompt_tokens_details') and chunk.usage.prompt_tokens_details:
                        cached = getattr(chunk.usage.prompt_tokens_details, 'cached_tokens', 0)
                        if cached:
                            total_cached_tokens += cached

                delta = chunk.choices[0].delta if chunk.choices else None
                if not delta:
                    continue

                if delta.tool_calls:
                    has_tool_calls = True
                    for tc in delta.tool_calls:
                        idx = tc.index
                        if idx not in tool_calls_accumulator:
                            tool_calls_accumulator[idx] = {
                                "id": "",
                                "type": "function",
                                "function": {"name": "", "arguments": ""}
                            }
                        if tc.id:
                            tool_calls_accumulator[idx]["id"] = tc.id
                        if tc.function:
                            if tc.function.name:
                                tool_calls_accumulator[idx]["function"]["name"] = tc.function.name
                            if tc.function.arguments:
                                tool_calls_accumulator[idx]["function"]["arguments"] += tc.function.arguments

                if delta.content:
                    full_content += delta.content
                    if on_chunk:
                        on_chunk(delta.content)
                    yield delta.content

            if not has_tool_calls:
                break

            # 兜底保护：已撤掉工具却仍收到 tool_calls（部分模型不遵守 tools=None）。
            # 必须在执行前拦截，否则危险工具（如 run_shell）会被实际执行。
            # ⚠️ 这里必须连 user_denied 一起判：用户拒绝后同样撤了工具，
            #    若只判轮次上限，不守规矩的模型仍可能在拒绝后执行危险工具。
            if tool_rounds >= MAX_TOOL_ROUNDS or user_denied:
                logger.error(
                    f"工具已撤下（轮次上限={MAX_TOOL_ROUNDS}，用户拒绝={user_denied}）"
                    f"但模型仍返回 tool_calls，拒绝执行并终止循环"
                )
                notice = (
                    "\n\n> ⚠️ 你已拒绝该操作，本次回答仅基于已获取的信息生成，"
                    "未再调用任何其他工具。"
                    if user_denied else
                    "\n\n> ⚠️ 已达工具调用次数上限，本次回答基于已获取的信息生成。"
                )
                # ⚠️ 必须走 on_chunk，否则这段提示不会累积进 full_content：
                #    它会显示在前端却不落库，用户刷新页面后提示凭空消失
                #    （轮次上限那条此前就有这个 bug）。
                full_content += notice
                if on_chunk:
                    on_chunk(notice)
                yield notice
                break

            tool_calls_list = list(tool_calls_accumulator.values())
            messages = list(messages) + [
                {
                    "role": "assistant",
                    "content": full_content or None,
                    "tool_calls": tool_calls_list
                }
            ]

            for tc in tool_calls_list:
                tool_name = tc["function"]["name"]
                tool_args = tc["function"]["arguments"]
                
                # 中断检查：用户点了中断就不再执行后续工具
                if stop_event and stop_event.is_set():
                    if on_usage:
                        on_usage(total_input_tokens, total_output_tokens, total_cached_tokens)
                    yield "[已打断]"
                    return
                
                # 检查是否为危险工具
                if is_dangerous_tool(tool_name) and on_confirm_request and conversation_id:
                    # 发送确认请求给前端
                    confirm_id = f"{conversation_id}_{tc['id']}"
                    confirm_event = threading.Event()
                    _pending_tool_confirmations[confirm_id] = {
                        "event": confirm_event,
                        "approved": False,
                        "tool_name": tool_name,
                        "tool_args": tool_args,
                        # ⚠️ 必须记录发起者，解析确认时校验归属。
                        # confirm_id 是 `{conv_id}_{tool_call_id}` 这种可猜测格式，
                        # 不校验归属的话，用户 A 提交 B 的 confirm_id 就能批准
                        # B 正在等待确认的危险操作（水平越权）。
                        "user_id": user_id,
                    }
                    
                    # 通知前端需要确认
                    on_confirm_request({
                        "confirm_id": confirm_id,
                        "tool_name": tool_name,
                        "description": get_dangerous_tool_reason(tool_name),
                        "arguments": tool_args
                    })
                    
                    # 等待用户确认；超时按"拒绝"处理（fail-safe）
                    confirmed = confirm_event.wait(timeout=CONFIRM_TIMEOUT_SECONDS)
                    
                    # 中断检查：等待确认期间用户可能点了中断
                    if stop_event and stop_event.is_set():
                        _pending_tool_confirmations.pop(confirm_id, None)
                        if on_usage:
                            on_usage(total_input_tokens, total_output_tokens, total_cached_tokens)
                        yield "[已打断]"
                        return
                    
                    # 清理待确认记录
                    confirm_data = _pending_tool_confirmations.pop(confirm_id, None)
                    
                    if not confirmed or not (confirm_data and confirm_data.get("approved")):
                        # 用户拒绝或超时。
                        # ⚠️ 不能在这里 break/return —— 同一批 tool_calls 里的其余
                        #    调用还没有 tool 消息，OpenAI 协议要求 assistant.tool_calls
                        #    与 tool 消息一一对应，缺一即 400。所以先标 user_denied，
                        #    给本批剩余调用全部补上拒绝结果，下一轮再撤工具收尾。
                        user_denied = True
                        result = json.dumps({
                            "error": "用户拒绝执行此操作",
                            "policy_denied": True,
                            "instruction": (
                                "用户拒绝的是这件事本身，不是这一个工具。"
                                "请不要再尝试用其他工具或其他参数达成同一目的。"
                            ),
                        }, ensure_ascii=False)
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": result,
                        })
                        if on_tool_call:
                            on_tool_call(tc, result)
                        continue
                
                # 执行工具
                result = execute_tool(tool_name, tool_args, user_id=user_id)
                if on_tool_call:
                    on_tool_call(tc, result)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result,
                })

            # 工具已执行完毕，即将开启下一轮 LLM 调用。
            # 本轮正文属于"工具调用引导语"，不是最终答案，通知外层丢弃，
            # 避免引导语与工具返回后的最终答案拼在一起造成重复。
            if full_content and on_reset_content:
                on_reset_content()

            full_content = ""
            tool_calls_accumulator = {}
            tool_rounds += 1

        # 正常结束时回调usage数据
        if on_usage:
            on_usage(total_input_tokens, total_output_tokens, total_cached_tokens)

    @traceable(name="chat_sync_complete", run_type="llm")
    def sync_complete(self, prompt, system_prompt=None):
        """同步调用（用于摘要、验证等内部场景）"""
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        def call_api():
            return self.client.chat.completions.create(
                model=self.model,
                messages=messages,
            )
        
        try:
            response = self._call_with_retry(call_api)
        except Exception as e:
            # 主模型失败，尝试降级模型
            if self.fallback_model and self.model != self.fallback_model:
                logger.warning(f"主模型 {self.model} 失败，降级到 {self.fallback_model}")
                original_model = self.model
                self.model = self.fallback_model
                try:
                    response = self._call_with_retry(call_api)
                    self.model = original_model
                except Exception as fallback_error:
                    self.model = original_model
                    raise fallback_error
            else:
                raise
        
        return response.choices[0].message.content

    def estimate_tokens(self, text):
        """粗略估算 token 数"""
        return estimate_tokens(text)
