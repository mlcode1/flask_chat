"""生成任务生命周期：拒绝即终止 + 断连宽限期停止。

覆盖两个真实缺口（2026-12-11）：

**A. 用户拒绝危险工具后，模型会自动降级换工具绕过人工确认。**
   实测：拒绝 `run_shell` 后模型改用 `list_dir`（不在 DANGEROUS_TOOLS、
   不弹确认框）拿到了目录清单。根因是拒绝分支只 `continue`，
   那条错误串对模型而言就是普通 tool result，等于邀请它换条路再试。
   修法：拒绝后撤掉工具（tools=None）+ 注入收尾提示，强制基于已有信息作答。

**B. 用户关闭浏览器后，后台生成仍在跑，白烧 token。**
   `handle_disconnect` 原本 docstring 就写着「后台生成继续」。
   修法：宽限期后若该用户已无任何存活连接，停掉其名下生成中的任务。
   ⚠️ 判据是「用户还有没有连接」而非「房间还有没有人」——
   前端切换对话会 emit('leave')，按房间判会误杀。
"""
import json
import threading
from types import SimpleNamespace

import pytest

from app.services import ai_service as svc
from app import websocket as ws


# ════════════════════════════════════════════════════════════
# 全局状态隔离
# ════════════════════════════════════════════════════════════
#
# _active_generations / _connected_users / _pending_tool_confirmations 都是
# 模块级全局字典。app fixture 是 session 级，不清理会跨用例泄漏 ——
# 典型症状是上一个用例残留的 'generating' 记录被本用例的清理逻辑误停。


@pytest.fixture(autouse=True)
def _reset_module_state():
    ws._active_generations.clear()
    ws._connected_users.clear()
    svc._pending_tool_confirmations.clear()
    yield
    ws._active_generations.clear()
    ws._connected_users.clear()
    svc._pending_tool_confirmations.clear()


# ════════════════════════════════════════════════════════════
# 假 LLM：按队列返回流式响应，并记录每次调用的入参
# ════════════════════════════════════════════════════════════
#
# 记录 kwargs 是关键：断言「拒绝后 tools 变成 None」必须有证据，
# 只看最终输出文本是抓不到「模型仍被允许调工具」这个缺陷的。


def _chunk(tool_calls=None, content=None, usage=None):
    delta = SimpleNamespace(tool_calls=tool_calls, content=content)
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta)] if (tool_calls or content) else [],
        usage=usage,
    )


def _tool_call_chunk(tc_id, name, args, index=0):
    return _chunk(tool_calls=[SimpleNamespace(
        index=index,
        id=tc_id,
        function=SimpleNamespace(name=name, arguments=args),
    )])


def _two_tool_calls_chunk():
    """一轮里同时要求两个危险工具（测协议合法性：两个都要补 tool 消息）。"""
    return _chunk(tool_calls=[
        SimpleNamespace(index=0, id="call_a",
                        function=SimpleNamespace(name="run_shell",
                                                 arguments='{"command": "ls -la"}')),
        SimpleNamespace(index=1, id="call_b",
                        function=SimpleNamespace(name="execute_code",
                                                 arguments='{"code": "x"}')),
    ])


class _RecordingCompletions:
    def __init__(self, rounds):
        self._rounds = rounds
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        idx = min(len(self.calls) - 1, len(self._rounds) - 1)
        return iter(self._rounds[idx])


def _make_service(rounds):
    """跳过 __init__ 构造 AIService，避免建真实 OpenAI 客户端。"""
    obj = svc.AIService.__new__(svc.AIService)
    completions = _RecordingCompletions(rounds)
    obj.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    obj.model = "fake-model"
    obj.fallback_model = ""
    return obj, completions


def _run_stream(app, monkeypatch, rounds, confirm_action, *,
                user_id=7, conv_id=42, timeout=2):
    """跑真实 stream_response，返回 (输出文本, completions, 执行过的工具, chunks)。"""
    monkeypatch.setattr(svc, "get_tools", lambda uid=None: [{"type": "function"}])

    executed = []
    monkeypatch.setattr(
        svc, "execute_tool",
        lambda name, args, user_id=None: executed.append(name) or '{"ok": true}',
    )

    def on_confirm_request(data):
        cid = data["confirm_id"]
        if confirm_action is None:
            return
        threading.Thread(
            target=svc.resolve_tool_confirmation,
            args=(cid, confirm_action == "approve"),
            kwargs={"user_id": user_id},
            daemon=True,
        ).start()

    monkeypatch.setattr(svc, "CONFIRM_TIMEOUT_SECONDS", timeout)

    obj, completions = _make_service(rounds)
    out, chunks = [], []

    with app.app_context():
        for token in obj.stream_response(
            [{"role": "user", "content": "执行 ls -la"}],
            on_chunk=chunks.append,
            on_confirm_request=on_confirm_request,
            conversation_id=conv_id,
            user_id=user_id,
        ):
            out.append(token)

    return "".join(out), completions, executed, chunks


def _system_messages(completions, call_index):
    """取第 N 次 API 调用里 messages 中所有 system 文案。"""
    msgs = completions.calls[call_index]["messages"]
    return [m["content"] for m in msgs if m.get("role") == "system"]


def _assistant_tool_call_ids(messages):
    """取最后一条带 tool_calls 的 assistant 消息的全部 id。"""
    for m in reversed(messages):
        if m.get("role") == "assistant" and m.get("tool_calls"):
            return [tc["id"] for tc in m["tool_calls"]]
    return []


def _tool_message_ids(messages, after_index):
    return [m["tool_call_id"] for m in messages[after_index:]
            if m.get("role") == "tool"]


# ════════════════════════════════════════════════════════════
# A. 拒绝后立即终止工具循环
# ════════════════════════════════════════════════════════════


@pytest.fixture
def reject_rounds():
    """第一轮要 run_shell，第二轮纯文本收尾。"""
    return [
        [_tool_call_chunk("call_1", "run_shell", '{"command": "ls -la"}')],
        [_chunk(content="因你已拒绝，本次无法完成。")],
    ]


class TestRejectionStopsToolLoop:

    def test_baseline_approval_still_executes(self, app, monkeypatch, reject_rounds):
        """前置断言：批准路径必须正常工作。

        没有这条，「拒绝后 tools=None」的断言可能是假通过 ——
        如果所有路径都把 tools 设成 None，拒绝用例照样绿。
        """
        _, completions, executed, _ = _run_stream(
            app, monkeypatch, reject_rounds, "approve")

        assert executed == ["run_shell"], "对照组：批准后工具必须真的执行"
        assert completions.calls[0]["tools"] is not None, "第一轮应带工具"

    def test_rejected_tool_not_executed(self, app, monkeypatch, reject_rounds):
        _, _, executed, _ = _run_stream(
            app, monkeypatch, reject_rounds, "reject")
        assert executed == [], "用户拒绝后工具绝不能执行"

    def test_tools_removed_after_rejection(self, app, monkeypatch, reject_rounds):
        """核心断言：拒绝后的下一轮 API 调用必须 tools=None。

        这是「降级绕过」的真正闸口。若 tools 仍非 None，模型就还能调
        list_dir / read_code_file 等不弹确认框的工具去达成同一目的。
        """
        _, completions, _, _ = _run_stream(
            app, monkeypatch, reject_rounds, "reject")

        assert len(completions.calls) >= 2, "应有第二轮收尾调用"
        assert completions.calls[0]["tools"] is not None, "前置：第一轮带工具"
        assert completions.calls[1]["tools"] is None, (
            "拒绝后必须撤掉工具，否则模型可降级到 list_dir 等免确认工具"
        )

    def test_wrapup_hint_injected_after_rejection(self, app, monkeypatch, reject_rounds):
        """收尾提示必须明确禁止换途径，并要求「不足就说不能回答」。"""
        _, completions, _, _ = _run_stream(
            app, monkeypatch, reject_rounds, "reject")

        assert not _system_messages(completions, 0), "前置：第一轮不该有收尾提示"
        hints = _system_messages(completions, 1)
        assert hints, "拒绝后必须注入 system 收尾提示"
        text = "".join(hints)
        assert "拒绝" in text, "提示必须点明是用户拒绝"
        assert "禁止" in text and "同一目的" in text, (
            "必须显式禁止用其他工具达成同一目的，否则模型会合理地降级"
        )
        assert "不足以回答" in text or "无法完成" in text, (
            "必须允许模型直接说「不能回答」，否则它会编造未获取的内容"
        )

    def test_round_cap_hint_not_used_for_rejection(self, app, monkeypatch, reject_rounds):
        """拒绝场景不能误用「已达工具调用次数上限」的文案——那是误导用户。"""
        _, completions, _, _ = _run_stream(
            app, monkeypatch, reject_rounds, "reject")

        text = "".join(_system_messages(completions, 1))
        assert "次数上限" not in text, (
            "用户明明点了拒绝，却被告知「次数上限」属于误导"
        )

    def test_timeout_also_removes_tools(self, app, monkeypatch, reject_rounds):
        """超时按拒绝处理（fail-safe），同样要撤工具。"""
        _, completions, executed, _ = _run_stream(
            app, monkeypatch, reject_rounds, None, timeout=1)

        assert executed == [], "超时不得执行工具"
        assert len(completions.calls) >= 2
        assert completions.calls[1]["tools"] is None, "超时同样要撤工具"

    def test_loop_terminates_when_model_disobeys(self, app, monkeypatch):
        """模型被撤工具后仍反复要求调工具 → 循环必须有界终止，不得继续烧 API。

        这守护的是可观察不变量，而非内部标志位：
        注入收尾提示的那次调用是最后一次 —— 之后模型再要工具就被兜底拦截 break，
        所以「提示至多注入一次」是控制流的**结果**。
        （实测：恰好 2 次 API 调用。原先这里写了个 wrapup_hint_sent 标志位
        来防重复注入，但兜底 break 已保证不可能重复 —— 那是死代码，已删除，
        改测这条真正可达的不变量。）
        """
        rounds = [
            [_tool_call_chunk("c1", "run_shell", '{"command": "ls"}')],
            [_tool_call_chunk("c2", "list_dir", '{"path": "."}')],
            [_tool_call_chunk("c3", "read_code_file", '{"path": "a"}')],
            [_chunk(content="不该走到这里")],
        ]
        _, completions, executed, _ = _run_stream(
            app, monkeypatch, rounds, "reject")

        assert len(completions.calls) == 2, (
            f"拒绝后应恰好 2 次 API 调用（撤工具收尾 + 兜底拦截 break），"
            f"实际 {len(completions.calls)} 次 —— 多了说明模型不守规矩时仍在烧钱"
        )
        assert executed == [], "全程不得执行任何工具"
        # 最后一次调用里收尾提示恰好出现一次（由 break 保证不会重复堆积）
        hints = [m for m in completions.calls[1]["messages"]
                 if m.get("role") == "system" and "拒绝" in m.get("content", "")]
        assert len(hints) == 1, f"收尾提示应恰好一次，实际 {len(hints)}"


class TestMultiToolCallProtocolLegality:
    """同一轮多个 tool_calls 时，每个都必须有对应 tool 消息。

    OpenAI 协议要求 assistant.tool_calls 与后续 tool 消息一一对应，
    缺一个就是 400。所以拒绝分支绝不能直接 break —— 必须先给本批
    剩余调用补完 tool 消息。
    """

    @pytest.fixture
    def multi_rounds(self):
        return [
            [_two_tool_calls_chunk()],
            [_chunk(content="已按你的拒绝收尾")],
        ]

    def test_all_tool_calls_get_tool_messages(self, app, monkeypatch, multi_rounds):
        _, completions, executed, _ = _run_stream(
            app, monkeypatch, multi_rounds, "reject")

        assert executed == [], "两个危险工具都不得执行"
        # 第二轮调用的 messages 里必须两个 tool_call_id 都补齐了
        msgs = completions.calls[1]["messages"]
        ids = _assistant_tool_call_ids(msgs)
        assert ids == ["call_a", "call_b"], "前置：assistant 确实请求了两个工具"

        assistant_idx = max(i for i, m in enumerate(msgs)
                            if m.get("role") == "assistant" and m.get("tool_calls"))
        tool_ids = _tool_message_ids(msgs, assistant_idx)
        assert sorted(tool_ids) == sorted(ids), (
            f"每个 tool_call 都必须有 tool 消息，否则 OpenAI 返回 400。"
            f" tool_calls={ids} tool_messages={tool_ids}"
        )

    def test_both_rejections_recorded(self, app, monkeypatch, multi_rounds):
        """两个工具都应记录为拒绝结果，且带 policy_denied 标记。"""
        _, completions, _, _ = _run_stream(
            app, monkeypatch, multi_rounds, "reject")

        msgs = completions.calls[1]["messages"]
        rejected = [m for m in msgs if m.get("role") == "tool"
                    and "拒绝" in m.get("content", "")]
        assert len(rejected) == 2, f"两条拒绝结果，实际 {len(rejected)}"
        for m in rejected:
            payload = json.loads(m["content"])
            assert payload.get("policy_denied") is True, (
                "拒绝要带 policy_denied：否则安全拒绝会被计入熔断器，"
                "反复拒绝 5 次即可 DoS 掉整个工具（见 DESIGN.md 8.11）"
            )
            assert "instruction" in payload, (
                "拒绝结果本身也要告诉模型别换工具，双保险"
            )


class TestDisobedientModelGuard:
    """tools=None 后模型仍返回 tool_calls（部分模型不遵守）。"""

    @pytest.fixture
    def disobedient_rounds(self):
        return [
            [_tool_call_chunk("c1", "run_shell", '{"command": "ls -la"}')],
            [_tool_call_chunk("c2", "list_dir", '{"path": "."}')],
            [_chunk(content="不该走到这里")],
        ]

    def test_blocked_tool_never_executed(self, app, monkeypatch, disobedient_rounds):
        """兜底拦截必须连 user_denied 一起判，否则拒绝后仍能执行危险工具。"""
        _, _, executed, _ = _run_stream(
            app, monkeypatch, disobedient_rounds, "reject")

        assert "list_dir" not in executed, (
            "撤掉工具后模型仍要求调用 → 必须在执行前拦下，否则拒绝形同虚设"
        )
        assert executed == [], "全程不得执行任何工具"

    def test_notice_mentions_rejection_not_round_cap(self, app, monkeypatch,
                                                      disobedient_rounds):
        """用户可见的提示要说清是「你拒绝了」，不是「次数上限」。"""
        out, _, _, chunks = _run_stream(
            app, monkeypatch, disobedient_rounds, "reject")

        assert "拒绝" in out, f"提示应说明是用户拒绝，实际输出：{out!r}"
        assert "次数上限" not in out, "拒绝场景误用「次数上限」会误导用户"

    def test_notice_reaches_on_chunk_so_it_persists(self, app, monkeypatch,
                                                    disobedient_rounds):
        """提示必须走 on_chunk，否则不落库——前端显示了、刷新页面就消失。"""
        out, _, _, chunks = _run_stream(
            app, monkeypatch, disobedient_rounds, "reject")

        joined = "".join(chunks)
        assert "拒绝" in joined, (
            "提示只 yield 不经 on_chunk 就不会累积进 full_content，"
            "导致显示在前端却不存数据库（轮次上限那条此前就有这个 bug）"
        )
        assert joined.endswith(out[out.rfind(">"):]) or "拒绝" in joined


# ════════════════════════════════════════════════════════════
# B. 断连宽限期停止后台生成
# ════════════════════════════════════════════════════════════


class _FakeManager:
    def __init__(self, connected_sids):
        self._connected = set(connected_sids)

    def is_connected(self, sid, namespace="/"):
        return sid in self._connected


class _FakeSocketIO:
    def __init__(self, connected_sids=()):
        self.server = SimpleNamespace(manager=_FakeManager(connected_sids))
        self.bg_tasks = []
        self.handlers = {}

    def start_background_task(self, fn, *args, **kwargs):
        self.bg_tasks.append((fn, args, kwargs))

    def on(self, event):
        def deco(fn):
            self.handlers[event] = fn
            return fn
        return deco


def _seed_generation(msg_id, user_id, status="generating", stop_event=None):
    ev = stop_event or threading.Event()
    ws._active_generations[msg_id] = {
        "content": "",
        "stop_event": ev,
        "status": status,
        "room": f"conv_{msg_id}",
        "user_id": user_id,
    }
    return ev


class TestStopOrphanedGenerations:
    """直接测宽限期清理逻辑（幂等检查，不维护 timer 句柄）。"""

    def test_offline_user_generation_stopped(self, app, monkeypatch):
        monkeypatch.setattr("app.socketio", _FakeSocketIO(connected_sids=()))
        ev = _seed_generation(101, user_id=7)

        with app.app_context():
            ws._stop_orphaned_generations(app, 7, 0)

        assert ev.is_set(), "用户已离线 → 必须停止其名下生成任务以节省成本"

    def test_alive_connection_keeps_generation(self, app, monkeypatch):
        """多标签页/多设备：另一个连接还活着就不能停。"""
        monkeypatch.setattr("app.socketio",
                            _FakeSocketIO(connected_sids={"sid_other"}))
        ws._connected_users["sid_other"] = 7
        ev = _seed_generation(102, user_id=7)

        with app.app_context():
            ws._stop_orphaned_generations(app, 7, 0)

        assert not ev.is_set(), "该用户仍有存活连接，不得停止生成"

    def test_reconnect_within_grace_not_stopped(self, app, monkeypatch):
        """断连后又重连（新 sid 已登记且连通）→ 检查落空。

        这正是「幂等检查」优于「定时器+取消」的地方：
        不需要在重连时去取消任何东西，检查自然不生效。
        """
        monkeypatch.setattr("app.socketio",
                            _FakeSocketIO(connected_sids={"sid_new"}))
        ws._connected_users["sid_new"] = 7
        ev = _seed_generation(103, user_id=7)

        with app.app_context():
            ws._stop_orphaned_generations(app, 7, 0)

        assert not ev.is_set(), "宽限期内重连必须保住生成任务"

    def test_other_user_generation_untouched(self, app, monkeypatch):
        """绝不能误停别人的任务（多用户隔离）。"""
        monkeypatch.setattr("app.socketio", _FakeSocketIO(connected_sids=()))
        mine = _seed_generation(104, user_id=7)
        theirs = _seed_generation(105, user_id=8)
        ws._connected_users["sid_8"] = 8   # 对方其实还在线

        with app.app_context():
            ws._stop_orphaned_generations(app, 7, 0)

        assert mine.is_set(), "自己的任务应被停止"
        assert not theirs.is_set(), "别人的任务绝不能被停"

    def test_completed_generation_not_touched(self, app, monkeypatch):
        """已完成的记录会在 _active_generations 滞留 10 秒（cleanup 延迟），
        不能被误碰。"""
        monkeypatch.setattr("app.socketio", _FakeSocketIO(connected_sids=()))
        done = _seed_generation(106, user_id=7, status="completed")
        running = _seed_generation(107, user_id=7, status="generating")

        with app.app_context():
            ws._stop_orphaned_generations(app, 7, 0)

        assert not done.is_set(), "已完成任务不该被动 stop_event"
        assert running.is_set(), "进行中的任务要停"

    def test_legacy_entry_without_user_id_not_stopped(self, app, monkeypatch):
        """无 user_id 归属的历史记录：fail-closed，不动它。"""
        monkeypatch.setattr("app.socketio", _FakeSocketIO(connected_sids=()))
        ev = threading.Event()
        ws._active_generations[108] = {
            "content": "", "stop_event": ev, "status": "generating",
            "room": "conv_108",
        }

        with app.app_context():
            ws._stop_orphaned_generations(app, 7, 0)

        assert not ev.is_set(), "归属不明的任务不应被停（无法确认是离线用户的）"

    def test_missing_manager_is_safe(self, app, monkeypatch):
        """拿不到 socketio manager 时应安全跳过，不抛异常、不误停。"""
        monkeypatch.setattr("app.socketio", SimpleNamespace(server=None))
        ev = _seed_generation(109, user_id=7)

        with app.app_context():
            ws._stop_orphaned_generations(app, 7, 0)

        assert not ev.is_set(), "无法判活时不得贸然停止"

    def test_already_stopped_not_double_counted(self, app, monkeypatch):
        """用户已点过停止的任务不该被重复处理。"""
        monkeypatch.setattr("app.socketio", _FakeSocketIO(connected_sids=()))
        ev = threading.Event()
        ev.set()
        _seed_generation(110, user_id=7, stop_event=ev)

        with app.app_context():
            ws._stop_orphaned_generations(app, 7, 0)   # 不应抛异常

        assert ev.is_set()


class TestDisconnectHandler:
    """测 handle_disconnect 的注册行为与宽限期开关。"""

    def _register(self, app, fake):
        ws.register_handlers(fake, app)
        return fake.handlers["disconnect"]

    def _call_disconnect(self, app, handler, sid):
        import flask
        with app.test_request_context():
            flask.request.sid = sid
            handler()

    def test_grace_zero_disables_mechanism(self, app, monkeypatch):
        """<=0 表示关闭机制（生成跑到底），不是「立即停止」。"""
        monkeypatch.setitem(app.config, "GENERATION_DISCONNECT_GRACE_SECONDS", 0)
        fake = _FakeSocketIO()
        monkeypatch.setattr("app.socketio", fake)
        handler = self._register(app, fake)

        ws._connected_users["sid_a"] = 7
        ev = _seed_generation(201, user_id=7)
        self._call_disconnect(app, handler, "sid_a")

        assert fake.bg_tasks == [], "宽限期<=0 时不该启动检查任务"
        assert not ev.is_set(), "关闭机制后生成应照常跑到底"

    def test_negative_grace_also_disables(self, app, monkeypatch):
        monkeypatch.setitem(app.config, "GENERATION_DISCONNECT_GRACE_SECONDS", -5)
        fake = _FakeSocketIO()
        monkeypatch.setattr("app.socketio", fake)
        handler = self._register(app, fake)

        ws._connected_users["sid_a"] = 7
        self._call_disconnect(app, handler, "sid_a")

        assert fake.bg_tasks == [], "负值同样视为关闭"

    def test_positive_grace_schedules_check(self, app, monkeypatch):
        monkeypatch.setitem(app.config, "GENERATION_DISCONNECT_GRACE_SECONDS", 30)
        fake = _FakeSocketIO()
        monkeypatch.setattr("app.socketio", fake)
        handler = self._register(app, fake)

        ws._connected_users["sid_a"] = 7
        _seed_generation(202, user_id=7)
        self._call_disconnect(app, handler, "sid_a")

        assert len(fake.bg_tasks) == 1, "应调度一次宽限期检查"
        fn, args, _ = fake.bg_tasks[0]
        assert fn is ws._stop_orphaned_generations
        assert args == (app, 7, 30), f"实参应为 (app, user_id, grace)，实际 {args}"

    def test_sid_removed_from_connected_users(self, app, monkeypatch):
        """断开后必须清掉 sid 映射，否则判活会把它算成存活连接。"""
        monkeypatch.setitem(app.config, "GENERATION_DISCONNECT_GRACE_SECONDS", 30)
        fake = _FakeSocketIO()
        monkeypatch.setattr("app.socketio", fake)
        handler = self._register(app, fake)

        ws._connected_users["sid_a"] = 7
        self._call_disconnect(app, handler, "sid_a")

        assert "sid_a" not in ws._connected_users, "断开的 sid 必须被移除"

    def test_anonymous_disconnect_is_noop(self, app, monkeypatch):
        """匿名连接（未登录）名下任务无法归属，保持原行为不动。"""
        monkeypatch.setitem(app.config, "GENERATION_DISCONNECT_GRACE_SECONDS", 30)
        fake = _FakeSocketIO()
        monkeypatch.setattr("app.socketio", fake)
        handler = self._register(app, fake)

        self._call_disconnect(app, handler, "sid_anon")   # 未登记 user_id

        assert fake.bg_tasks == [], "匿名断连不该调度检查"

    def test_unknown_sid_disconnect_is_noop(self, app, monkeypatch):
        """重复 disconnect（同一 sid 两次）不得崩溃。"""
        monkeypatch.setitem(app.config, "GENERATION_DISCONNECT_GRACE_SECONDS", 30)
        fake = _FakeSocketIO()
        monkeypatch.setattr("app.socketio", fake)
        handler = self._register(app, fake)

        ws._connected_users["sid_a"] = 7
        self._call_disconnect(app, handler, "sid_a")
        self._call_disconnect(app, handler, "sid_a")   # 第二次：已 pop

        assert len(fake.bg_tasks) == 1, "第二次断连不应再调度检查"


class TestActiveGenerationsBookkeeping:
    """登记信息是断连清理的前提，字段缺失会让机制静默失效。"""

    def test_generation_record_carries_user_id_and_room(self, app, monkeypatch):
        """前置断言：记录里必须有 user_id，否则清理逻辑无从归属。"""
        import inspect

        src = inspect.getsource(ws)
        # 定位 _active_generations[msg_id] = {...} 的登记块
        assert "'user_id': user_id" in src, (
            "_active_generations 登记时必须写入 user_id，"
            "否则 _stop_orphaned_generations 无法判断任务归属"
        )
        assert "'stop_event': stop_event" in src, "必须登记 stop_event"
        assert "'status': 'generating'" in src, "必须登记初始状态"

    def test_stop_orphaned_signature_has_no_dead_params(self):
        """签名诚实：不留未使用的参数（空头承诺）。"""
        import inspect

        params = list(inspect.signature(ws._stop_orphaned_generations).parameters)
        assert params == ["app", "user_id", "grace_seconds"], (
            f"实参列表应精简且全部被使用，实际 {params}"
        )
        src = inspect.getsource(ws._stop_orphaned_generations)
        for p in params:
            assert src.count(p) >= 2, f"参数 {p} 疑似未被使用"
