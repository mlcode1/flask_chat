"""危险工具确认机制的测试。

覆盖的核心风险：
  1. **水平越权**：confirm_id 形如 `{conv_id}_{tool_call_id}`，完全可猜测。
     若 resolve_tool_confirmation 不校验 user_id，用户 A 提交 B 的 confirm_id
     就能批准 B 正在等待的危险操作。
  2. **"点了允许仍被拒绝"**：stream_response 的流程是
     `event.wait()` 返回后再 `pop(confirm_id)` 并从 pop 结果读 approved。
     如果 resolve 先 pop 掉，主循环拿到 None → 用户明确批准却仍判为拒绝。
     这是最容易写错的一处，必须有测试守住。
  3. **fail-open**：ai_service 的条件是
     `if is_dangerous_tool(...) and on_confirm_request and conversation_id`，
     回调没传就等于危险工具直接执行、零确认。修复前正是这个状态。
"""
import threading
import time

import pytest

from app.services.ai_service import (
    CONFIRM_TIMEOUT_SECONDS,
    _pending_tool_confirmations,
    resolve_tool_confirmation,
)


@pytest.fixture(autouse=True)
def _clear_pending_confirmations():
    """清空进程级待确认表，避免用例间互相污染。

    _pending_tool_confirmations 是模块级 dict，跨测试存活；不清空的话
    上一个用例留下的 confirm_id 会让"未知 id 应返回 False"的断言假失败。
    """
    _pending_tool_confirmations.clear()
    yield
    _pending_tool_confirmations.clear()


def _make_pending(confirm_id, user_id=7, tool_name="run_shell"):
    """构造一条待确认记录，字段与 ai_service.stream_response 里写入的保持一致。"""
    entry = {
        "event": threading.Event(),
        "approved": False,
        "tool_name": tool_name,
        "tool_args": '{"command": "rm -rf ./build"}',
        "user_id": user_id,
    }
    _pending_tool_confirmations[confirm_id] = entry
    return entry


# ════════════════════════════════════════════════════════════
# 1. resolve_tool_confirmation 的基本行为
# ════════════════════════════════════════════════════════════

class TestResolveConfirmation:
    def test_approve_sets_flag_and_wakes_waiter(self):
        entry = _make_pending("42_call_1", user_id=7)
        ok = resolve_tool_confirmation("42_call_1", True, user_id=7)

        assert ok is True
        assert entry["approved"] is True, "批准后 approved 必须为 True"
        assert entry["event"].is_set(), "必须唤醒正在 wait 的主循环"

    def test_reject_keeps_flag_false_but_wakes_waiter(self):
        entry = _make_pending("42_call_2", user_id=7)
        ok = resolve_tool_confirmation("42_call_2", False, user_id=7)

        assert ok is True
        assert entry["approved"] is False, "拒绝后 approved 必须为 False"
        assert entry["event"].is_set(), "拒绝也要唤醒，否则主循环干等到超时"

    def test_unknown_confirm_id_returns_false(self):
        assert resolve_tool_confirmation("999_nope", True, user_id=7) is False

    def test_expired_confirm_id_returns_false(self):
        """已被主循环 pop 掉的 id（用户重复点击/迟到响应）应返回 False。"""
        _make_pending("42_call_3", user_id=7)
        _pending_tool_confirmations.pop("42_call_3")
        assert resolve_tool_confirmation("42_call_3", True, user_id=7) is False


class TestOwnershipEnforcement:
    """水平越权防护 —— confirm_id 可猜测，必须靠 user_id 归属校验兜底。"""

    def test_other_user_cannot_approve(self):
        entry = _make_pending("42_call_9", user_id=7)
        ok = resolve_tool_confirmation("42_call_9", True, user_id=8)

        assert ok is False, "别的用户不应能批准"
        assert entry["approved"] is False, "越权尝试不得修改 approved"
        assert not entry["event"].is_set(), "越权尝试不得唤醒等待方"

    def test_other_user_cannot_reject_either(self):
        """拒绝也是越权：恶意用户可通过抢先拒绝来破坏受害者的操作。"""
        entry = _make_pending("42_call_10", user_id=7)
        ok = resolve_tool_confirmation("42_call_10", False, user_id=8)

        assert ok is False
        assert not entry["event"].is_set()

    def test_anonymous_cannot_approve(self):
        entry = _make_pending("42_call_11", user_id=7)
        assert resolve_tool_confirmation("42_call_11", True, user_id=None) is False
        assert not entry["event"].is_set()

    def test_anonymous_cannot_approve_anonymous_pending(self):
        """pending 记录的 user_id 也是 None 时，匿名者仍不得确认。

        若只写 `entry.user_id != user_id` 就放行，None == None 会成立，
        等于让匿名连接能确认匿名记录 —— 危险工具不应有匿名通道。
        """
        entry = _make_pending("42_call_12", user_id=None)
        assert resolve_tool_confirmation("42_call_12", True, user_id=None) is False
        assert not entry["event"].is_set()

    def test_guessed_confirm_id_pattern_rejected(self):
        """按已知格式构造 id 猜测：归属校验应挡住。"""
        _make_pending("5_call_abc123", user_id=1)
        # 攻击者能猜出 id 格式，但猜不出 user_id
        assert resolve_tool_confirmation("5_call_abc123", True, user_id=2) is False


class TestNoPopContract:
    """守住"resolve 绝不能 pop"这个不变量。

    这是最隐蔽的一处：pop 之后主循环 `confirm_data = pop(confirm_id)` 得到 None，
    `if not confirmed or not (confirm_data and confirm_data.get("approved"))`
    会判为拒绝 —— 用户点了"允许"却被告知"用户拒绝执行此操作"。
    """

    def test_entry_survives_after_resolve(self):
        _make_pending("42_call_20", user_id=7)
        resolve_tool_confirmation("42_call_20", True, user_id=7)

        assert "42_call_20" in _pending_tool_confirmations, (
            "resolve 不得 pop 记录，否则主循环读不到 approved，"
            "用户批准会被误判为拒绝"
        )

    def test_main_loop_reads_approved_after_resolve(self):
        """完整模拟主循环的读取时序，证明批准能正确传导。"""
        _make_pending("42_call_21", user_id=7)

        resolve_tool_confirmation("42_call_21", True, user_id=7)

        # 主循环侧：wait 返回后 pop，再从 pop 结果读 approved
        confirmed = _pending_tool_confirmations["42_call_21"]["event"].wait(timeout=2)
        confirm_data = _pending_tool_confirmations.pop("42_call_21", None)

        assert confirmed is True
        assert confirm_data is not None, "主循环应能 pop 到记录"
        assert confirm_data["approved"] is True, "主循环应读到批准结果"

        # 复刻 ai_service 里的判定表达式
        rejected = not confirmed or not (confirm_data and confirm_data.get("approved"))
        assert rejected is False, "用户已批准，不应被判为拒绝"

    def test_rejection_path_judges_correctly(self):
        entry = _make_pending("42_call_22", user_id=7)
        resolve_tool_confirmation("42_call_22", False, user_id=7)

        confirmed = entry["event"].wait(timeout=2)
        confirm_data = _pending_tool_confirmations.pop("42_call_22", None)

        rejected = not confirmed or not (confirm_data and confirm_data.get("approved"))
        assert rejected is True, "用户已拒绝，应判为拒绝"


class TestWaitsUnblocked:
    def test_wait_returns_immediately_after_resolve(self):
        """resolve 后 wait 必须立刻返回，不能耗满超时。"""
        entry = _make_pending("42_call_30", user_id=7)
        t0 = time.time()
        resolve_tool_confirmation("42_call_30", True, user_id=7)
        confirmed = entry["event"].wait(timeout=CONFIRM_TIMEOUT_SECONDS)
        elapsed = time.time() - t0

        assert confirmed is True
        assert elapsed < 1.0, f"wait 应立即返回，实际耗时 {elapsed:.2f}s"

    def test_concurrent_resolve_from_another_thread(self):
        """模拟真实场景：主循环 wait，另一个线程（socket handler）resolve。"""
        entry = _make_pending("42_call_31", user_id=7)
        results = {}

        def waiter():
            results["confirmed"] = entry["event"].wait(timeout=10)
            results["approved"] = entry["approved"]

        t = threading.Thread(target=waiter)
        t.start()
        # 稍等再 resolve，确保 waiter 已进入阻塞态（否则测不到真实的唤醒路径）
        time.sleep(0.2)
        resolved = resolve_tool_confirmation("42_call_31", True, user_id=7)
        t.join(timeout=10)

        assert resolved is True
        assert results.get("confirmed") is True
        # 这条断言同时验证了"先写 approved 再 set 事件"的次序契约：
        # 顺序若颠倒，waiter 可能在 approved 写入前就被唤醒而读到 False。
        assert results.get("approved") is True, "wait 返回后 approved 必须已写入"


# ════════════════════════════════════════════════════════════
# 2. fail-open 回归防护：回调必须真的被传进 stream_response
# ════════════════════════════════════════════════════════════

class TestCallbackActuallyWired:
    """守住"on_confirm_request 必须被传入"。

    ai_service 的条件是 `... and on_confirm_request and conversation_id`，
    回调缺失 → 条件短路 → 危险工具**不经确认直接执行**。
    修复前就是这个状态，而且不会报错，属于静默 fail-open。
    """

    def test_websocket_passes_on_confirm_request(self):
        """静态验证 websocket.py 的 stream_response 调用确实传了回调。"""
        import ast
        from pathlib import Path

        src = Path("app/websocket.py").read_text(encoding="utf-8")
        tree = ast.parse(src)

        found = False
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_stream = (
                isinstance(func, ast.Attribute) and func.attr == "stream_response"
            )
            if not is_stream:
                continue
            keywords = {kw.arg for kw in node.keywords}
            assert "on_confirm_request" in keywords, (
                "stream_response 调用未传 on_confirm_request —— "
                "危险工具会不经确认直接执行（fail-open）"
            )
            found = True

        assert found, "没找到 stream_response 调用，测试本身失效"

    def test_confirm_callback_defined_in_websocket(self):
        """回调函数本体必须存在（避免只传名字却没定义）。"""
        from pathlib import Path

        src = Path("app/websocket.py").read_text(encoding="utf-8")
        assert "def on_confirm_request(confirm_data):" in src

    def test_send_confirm_request_emits_expected_event(self):
        """_send_confirm_request 应 emit tool_confirm_request 且带 timeout 字段。"""
        from unittest.mock import patch

        from app import websocket as ws

        emitted = {}

        class _FakeSocketIO:
            def emit(self, event, data, room=None):
                emitted["event"] = event
                emitted["data"] = data
                emitted["room"] = room

        # 不用 create=True：app.socketio 是真实存在的属性，加上 create=True
        # 反而危险 —— 万一 patch 路径写错，它会静默创建一个假属性，
        # 于是 emit 打到假对象上、断言却可能照样通过（假通过）。
        with patch("app.socketio", _FakeSocketIO()):
            ws._send_confirm_request("conv_42", "msg_1", {
                "confirm_id": "42_call_1",
                "tool_name": "run_shell",
                "description": "执行 shell 命令可能影响系统安全",
                "arguments": '{"command": "ls"}',
            })

        assert emitted["event"] == "tool_confirm_request"
        assert emitted["room"] == "conv_42", "应发到对话房间，多标签页都能应答"
        assert emitted["data"]["confirm_id"] == "42_call_1"
        assert emitted["data"]["tool_name"] == "run_shell"
        assert emitted["data"]["timeout"] == CONFIRM_TIMEOUT_SECONDS, (
            "前端需要 timeout 做倒计时，否则服务端超时后弹窗会永久挂着"
        )


# ════════════════════════════════════════════════════════════
# 3. 端到端：用假 LLM 客户端驱动真实的 stream_response
# ════════════════════════════════════════════════════════════
#
# 上面的单元测试验证的是各个零件；这一组验证**整条链路真的通**：
# LLM 请求危险工具 → 主循环阻塞 → 确认结果送达 → 工具执行或被跳过。
# 零件都对但组装错了（比如 confirm_id 拼法两边不一致）只有这种测试能抓到。

from types import SimpleNamespace  # noqa: E402


def _chunk(tool_calls=None, content=None, usage=None):
    """构造一个符合 OpenAI SDK 流式格式的 chunk。

    stream_response 会访问 chunk.usage / chunk.choices[0].delta，
    delta 上再访问 .tool_calls / .content；tool_calls 元素需要
    .index / .id / .function.name / .function.arguments。
    字段名必须与真实 SDK 一致，否则测的就不是真实路径。
    """
    delta = SimpleNamespace(tool_calls=tool_calls, content=content)
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta)] if (tool_calls or content) else [],
        usage=usage,
    )


def _tool_call_chunk(tc_id, name, args):
    return _chunk(tool_calls=[SimpleNamespace(
        index=0,
        id=tc_id,
        function=SimpleNamespace(name=name, arguments=args),
    )])


class _FakeCompletions:
    """假的 chat.completions：按预置队列依次返回流式响应。"""

    def __init__(self, rounds):
        self._rounds = rounds
        self.call_count = 0

    def create(self, **kwargs):
        idx = min(self.call_count, len(self._rounds) - 1)
        self.call_count += 1
        return iter(self._rounds[idx])


def _run_stream(app, monkeypatch, rounds, confirm_action, *,
                tool_name="run_shell", tool_args='{"command": "ls"}',
                conv_id=42, user_id=7, timeout=3):
    """跑一轮真实的 stream_response，返回 (输出文本, 执行过的工具, 收到的确认请求)。

    confirm_action: 'approve' / 'reject' / None（不响应，测超时）
    """
    from app.services import ai_service as svc

    # get_tools 会触碰 MCP/技能系统，桩掉以免测试依赖外部环境
    monkeypatch.setattr(svc, "get_tools", lambda uid=None: [{"type": "function"}])

    executed = []
    monkeypatch.setattr(
        svc, "execute_tool",
        lambda name, args, user_id=None: executed.append(name) or '{"ok": true}',
    )

    confirm_requests = []

    def on_confirm_request(data):
        confirm_requests.append(data)
        cid = data["confirm_id"]
        if confirm_action is None:
            return   # 不响应，让服务端超时
        # 模拟 socket handler：另一个线程送回确认结果
        threading.Thread(
            target=svc.resolve_tool_confirmation,
            args=(cid, confirm_action == "approve"),
            kwargs={"user_id": user_id},
            daemon=True,
        ).start()

    # 超时用例必须调小，否则每个用例干等 60 秒
    monkeypatch.setattr(svc, "CONFIRM_TIMEOUT_SECONDS", timeout)

    svc_obj = svc.AIService.__new__(svc.AIService)   # 跳过 __init__，避免建真实 OpenAI 客户端
    svc_obj.client = SimpleNamespace(
        chat=SimpleNamespace(completions=_FakeCompletions(rounds)))
    svc_obj.model = "fake-model"
    svc_obj.fallback_model = ""

    out = []
    with app.app_context():
        # _call_with_retry 读 current_app.config，需要在 app context 内跑
        for token in svc_obj.stream_response(
            [{"role": "user", "content": "do it"}],
            on_confirm_request=on_confirm_request,
            conversation_id=conv_id,
            user_id=user_id,
        ):
            out.append(token)
    return "".join(out), executed, confirm_requests


@pytest.fixture
def two_round_llm():
    """第一轮要求调危险工具，第二轮给纯文本收尾（否则工具循环不会结束）。"""
    return [
        [_tool_call_chunk("call_x1", "run_shell", '{"command": "ls"}')],
        [_chunk(content="已完成")],
    ]


class TestEndToEnd:
    def test_approved_tool_actually_executes(self, app, monkeypatch, two_round_llm):
        _, executed, confirms = _run_stream(
            app, monkeypatch, two_round_llm, "approve")

        assert len(confirms) == 1, "应当收到一次确认请求"
        assert confirms[0]["tool_name"] == "run_shell"
        assert executed == ["run_shell"], "用户批准后工具必须真的执行"

    def test_rejected_tool_is_not_executed(self, app, monkeypatch, two_round_llm):
        _, executed, confirms = _run_stream(
            app, monkeypatch, two_round_llm, "reject")

        assert len(confirms) == 1
        assert executed == [], "用户拒绝后工具绝不能执行"

    def test_timeout_treated_as_rejection(self, app, monkeypatch, two_round_llm):
        """无人应答 → 超时 → 按拒绝处理（fail-safe），工具不得执行。"""
        _, executed, confirms = _run_stream(
            app, monkeypatch, two_round_llm, None, timeout=1)

        assert len(confirms) == 1
        assert executed == [], "超时后必须按拒绝处理，不得执行工具"

    def test_confirm_id_format_matches_between_layers(self, app, monkeypatch,
                                                     two_round_llm):
        """confirm_id 是两层的唯一约定，格式不一致则整条链路静默失效。"""
        _, _, confirms = _run_stream(
            app, monkeypatch, two_round_llm, "approve", conv_id=42)

        cid = confirms[0]["confirm_id"]
        assert cid == "42_call_x1", (
            f"confirm_id 格式应为 {{conv_id}}_{{tool_call_id}}，实际 {cid}"
        )

    def test_wrong_user_cannot_approve_end_to_end(self, app, monkeypatch,
                                                 two_round_llm):
        """端到端越权：确认请求里的 user_id 若与发起者不符，工具不得执行。

        这里模拟攻击者用自己的 user_id 去批准别人的 confirm_id ——
        resolve 应拒绝，主循环超时后按拒绝处理。
        """
        from app.services import ai_service as svc

        monkeypatch.setattr(svc, "get_tools", lambda uid=None: [{"type": "function"}])
        executed = []
        monkeypatch.setattr(
            svc, "execute_tool",
            lambda name, args, user_id=None: executed.append(name) or '{"ok": true}',
        )
        monkeypatch.setattr(svc, "CONFIRM_TIMEOUT_SECONDS", 1)

        def attacker_confirm(data):
            # 攻击者：user_id=999，与发起者 7 不符
            svc.resolve_tool_confirmation(data["confirm_id"], True, user_id=999)

        svc_obj = svc.AIService.__new__(svc.AIService)
        svc_obj.client = SimpleNamespace(
            chat=SimpleNamespace(completions=_FakeCompletions(two_round_llm)))
        svc_obj.model = "fake-model"
        svc_obj.fallback_model = ""

        with app.app_context():
            for _ in svc_obj.stream_response(
                [{"role": "user", "content": "do it"}],
                on_confirm_request=attacker_confirm,
                conversation_id=42,
                user_id=7,
            ):
                pass

        assert executed == [], "越权批准不得让工具执行"


# ════════════════════════════════════════════════════════════
# 4. socket handler 层：user_id 必须取自服务端会话，不信任客户端
# ════════════════════════════════════════════════════════════
#
# 上面的测试直接调 resolve_tool_confirmation，**绕过了 handler**。
# 但"user_id 取自 _connected_users[request.sid]、绝不取自客户端传参"
# 这个安全约束的落点恰好在 handler 里 —— 如果 handler 写错（信任 data['user_id']、
# 或者传 None 进去），resolve 层的归属校验在真实链路上就是零覆盖，
# 而前面那些测试照样全绿。所以这一层必须单独测。
#
# 驱动方式：handler 是 register_handlers() 里的闭包，拿不到函数引用，
# 于是传一个假 socketio 对象进去把 handler 捕获下来，再手动调用。

class _HandlerCaptureSocketIO:
    """假 socketio：只负责把 @socketio.on 注册的 handler 收下来。"""

    def __init__(self):
        self.handlers = {}

    def on(self, event):
        def decorator(fn):
            self.handlers[event] = fn
            return fn
        return decorator

    def start_background_task(self, *a, **k):
        return None


@pytest.fixture
def captured_handler(app, db, monkeypatch):
    """捕获真实的 tool_confirm_response handler，并桩掉它依赖的外部状态。

    返回一个 call(data, sid, user_id=None) 函数：把 sid 登记为已认证连接
    （写入 _connected_users，模拟 connect 握手时做的事），再以该身份调用 handler，
    并把 handler 内部 emit 的事件收集出来供断言。

    ⚠️ 必须显式登记 _connected_users：handler 的身份来源就是它。
    若漏登记，所有用例的 user_id 都是 None，"归属者可以批准"的用例会失败，
    而"越权/未登录不得确认"的用例会**假通过**（None 恰好也匹配不上）——
    后者更危险，因为安全断言看起来是绿的，实际什么都没验证。
    """
    from app import websocket as ws

    captured = _HandlerCaptureSocketIO()
    ws.register_handlers(captured, app)

    assert "tool_confirm_response" in captured.handlers, (
        "handler 未注册到 socketio —— 前端应答将无人处理"
    )
    handler = captured.handlers["tool_confirm_response"]

    emitted = []

    def fake_emit(event, data=None, **kwargs):
        emitted.append((event, data))

    monkeypatch.setattr(ws, "emit", fake_emit)

    def call(data, sid, user_id=None):
        """以 sid 身份调用 handler（user_id 非 None 表示该连接已认证）。"""
        emitted.clear()
        # 模拟 connect 握手时写入的会话状态；user_id=None 表示未登录连接
        if user_id is not None:
            ws._connected_users[sid] = user_id
        else:
            ws._connected_users.pop(sid, None)
        # handler 内部读 request.sid → 用假 request 对象顶替模块级导入名
        monkeypatch.setattr(ws, "request", SimpleNamespace(sid=sid))
        handler(data)
        return list(emitted)

    yield call

    # 清理，避免 sid 映射泄漏到后续用例
    ws._connected_users.clear()


class TestSocketHandler:
    def test_owner_can_approve(self, captured_handler, test_user):
        """连接归属者与 pending 发起者一致 → 批准生效。"""
        entry = _make_pending("42_call_h1", user_id=test_user.id)

        captured_handler(
            {"confirm_id": "42_call_h1", "approved": True},
            sid="sid_owner", user_id=test_user.id,
        )

        assert entry["event"].is_set(), "归属者批准后应唤醒主循环"
        assert entry["approved"] is True

    def test_client_supplied_user_id_is_ignored(self, captured_handler, test_user,
                                               second_user):
        """★核心安全断言：客户端在 payload 里塞 user_id 必须被无视。

        handler 只能从 _connected_users[sid] 取身份。若它信任 data['user_id']，
        攻击者填受害者的 id 即可绕过归属校验。
        """
        entry = _make_pending("42_call_h2", user_id=test_user.id)

        # 攻击者以自己的身份登录（second_user），却在 payload 里冒充受害者
        captured_handler(
            {"confirm_id": "42_call_h2", "approved": True, "user_id": test_user.id},
            sid="sid_attacker", user_id=second_user.id,
        )

        assert not entry["event"].is_set(), (
            "客户端传入的 user_id 被采信了 —— 归属校验被绕过"
        )
        assert entry["approved"] is False

    def test_unauthenticated_connection_cannot_confirm(self, captured_handler,
                                                      test_user):
        """未登录连接（_connected_users 里查不到 sid）不得确认。"""
        entry = _make_pending("42_call_h3", user_id=test_user.id)
        # 不传 user_id → 该 sid 未登记为已认证
        emitted = captured_handler(
            {"confirm_id": "42_call_h3", "approved": True}, sid="sid_unknown")

        assert not entry["event"].is_set()
        assert entry["approved"] is False
        assert any(e == "tool_confirm_error" for e, _ in emitted), (
            "失败时应回告前端，否则弹窗一直挂着"
        )

    def test_missing_approved_defaults_to_reject(self, captured_handler, test_user):
        """payload 缺 approved 字段 → 按拒绝处理（fail-safe）。"""
        entry = _make_pending("42_call_h4", user_id=test_user.id)

        captured_handler({"confirm_id": "42_call_h4"},
                         sid="sid_owner", user_id=test_user.id)

        assert entry["event"].is_set(), "缺字段也要唤醒，否则主循环干等到超时"
        assert entry["approved"] is False, "缺 approved 必须按拒绝"

    def test_truthy_non_bool_approved_is_coerced(self, captured_handler, test_user):
        """approved 传非布尔真值也应视为批准，但存进 entry 的必须是 bool。"""
        entry = _make_pending("42_call_h5", user_id=test_user.id)

        captured_handler(
            {"confirm_id": "42_call_h5", "approved": "yes"},
            sid="sid_owner", user_id=test_user.id)

        assert entry["approved"] is True

    def test_unknown_confirm_id_emits_error(self, captured_handler, test_user):
        emitted = captured_handler(
            {"confirm_id": "999_does_not_exist", "approved": True},
            sid="sid_owner", user_id=test_user.id)

        assert any(e == "tool_confirm_error" for e, _ in emitted)

    def test_malformed_payload_ignored(self, captured_handler, test_user):
        """非 dict 的 payload（字符串/列表/null）不得让 handler 崩溃。

        handler 在 socketio 事件回调里，抛异常会污染日志且客户端收不到任何回应。
        """
        for bad in ["not-a-dict", ["a", "list"], None, 42]:
            emitted = captured_handler(bad, sid="sid_owner", user_id=test_user.id)
            assert isinstance(emitted, list), f"payload={bad!r} 时 handler 异常"

    def test_missing_confirm_id_ignored(self, captured_handler, test_user):
        entry = _make_pending("42_call_h6", user_id=test_user.id)
        emitted = captured_handler({"approved": True},
                                   sid="sid_owner", user_id=test_user.id)

        assert not entry["event"].is_set(), "没有 confirm_id 不得误唤醒任何等待方"
        assert emitted == [], "缺 confirm_id 时无从判断该回告哪个弹窗，直接忽略"

    def test_handler_resolves_through_real_resolve_function(
        self, captured_handler, test_user, monkeypatch
    ):
        """handler 必须真的调用 resolve_tool_confirmation，而不是自己改 pending。

        若 handler 自己 `entry['approved'] = True; entry['event'].set()`，
        就会绕过 resolve 里的归属校验 —— 这正是要防的写法。
        """
        from app.services import ai_service as svc

        calls = []
        real_resolve = svc.resolve_tool_confirmation

        def spy(confirm_id, approved, user_id=None):
            calls.append({"confirm_id": confirm_id, "approved": approved,
                          "user_id": user_id})
            return real_resolve(confirm_id, approved, user_id=user_id)

        monkeypatch.setattr(svc, "resolve_tool_confirmation", spy)
        _make_pending("42_call_h7", user_id=test_user.id)

        captured_handler(
            {"confirm_id": "42_call_h7", "approved": True},
            sid="sid_owner", user_id=test_user.id)

        assert len(calls) == 1, "应经由 resolve_tool_confirmation 处理"
        assert calls[0]["user_id"] == test_user.id, (
            "传给 resolve 的 user_id 必须来自服务端会话状态"
        )


