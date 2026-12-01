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

        while True:
            if stop_event and stop_event.is_set():
                if on_usage:
                    on_usage(total_input_tokens, total_output_tokens)
                yield "[已打断]"
                return

            has_tool_calls = False

            # 达到最大轮次后撤掉工具，强制模型基于已有信息直接作答
            if tool_rounds >= MAX_TOOL_ROUNDS:
                logger.warning(
                    f"工具调用已达最大轮次 {MAX_TOOL_ROUNDS}，撤掉工具强制模型直接作答"
                )
                tools = None
                messages = list(messages) + [{
                    "role": "system",
                    "content": (
                        "你已达到本次对话的工具调用次数上限，不能再调用任何工具。"
                        "请基于已获取的信息直接给出最终回答；"
                        "如果信息不足以完整回答，请明确说明哪些部分无法确认。"
                    )
                }]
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
            if tool_rounds >= MAX_TOOL_ROUNDS:
                logger.error(
                    f"工具调用轮次已达上限 {MAX_TOOL_ROUNDS} 但模型仍返回 tool_calls，"
                    f"拒绝执行并终止循环"
                )
                yield "\n\n> ⚠️ 已达工具调用次数上限，本次回答基于已获取的信息生成。"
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
                        # 用户拒绝或超时
                        result = json.dumps({"error": "用户拒绝执行此操作"})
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
