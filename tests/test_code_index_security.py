"""代码库两层索引的安全测试

覆盖三个此前存在的缺陷：

  1. **SQL 注入**：仓库名被直接拼进向量表名
     （`f"data_code_summaries_{repo_name}"` / `f"data_code_chunks_{repo_name}"`）。
     SQL 的表名位置无法参数化绑定，因此只能靠字符集白名单拦截。
     此前唯一的"校验"只是创建仓库时判空 + 查重名，
     而 `search_code` 的 repo_name 来自 LLM 的工具参数、根本没经过创建接口。

  2. **Agent 路径越权**：`/api/agent/run` 调 `execute_tool(name, args)` 时
     不传 user_id，导致 `search_code(user_id=None)` 走进
     `if user_id is not None` 的假分支，**完全跳过仓库归属校验**，
     任何调用者都能搜到别人索引的代码。

  3. **Agent 路径无危险工具确认**：确认机制实现在 ai_service.stream_response 里，
     依赖 conversation_id 与 on_confirm_request 回调；AgentWorkflow 走 sync_complete，
     两者都没有。一旦为修复 #2 而传入 user_id，
     文件写工具的 allowed_paths 会从"空=全拒"放宽为"该用户的仓库"，
     等于在没有确认通道的路径上放开了 write_file/edit_file/run_shell。
     故 Agent 路径对 DANGEROUS_TOOLS 一律 fail-closed。

验证手法说明：
  非法仓库名的用例都把数据库连接替换成**抛异常的哨兵**。
  这样"测试通过"证明的是 payload 根本没走到 DB 层，
  而不只是"恰好返回了空结果"—— 后者可能因为表不存在等原因假通过。

⚠️ CODE_INDEX_ENABLED 已在 conftest._restore_global_config 的 watched 列表中，
   用例里临时打开不会跨用例泄漏。
"""
import json

import pytest

from app.services import code_index_service
from app.services import agent_service
from app.utils import is_valid_repo_name, assert_valid_repo_name


# psycopg2 允许多语句执行，`;` 后接任意 SQL 会被真实执行。
# 实测：payload "ai_research; SELECT current_user" 曾返回数据库用户名。
INJECTION_PAYLOADS = [
    "ai_research; SELECT current_user",
    "x; DROP TABLE users",
    "a'; DELETE FROM code_repositories; --",
    "repo UNION SELECT 1,2,3",
    "r WHERE 1=1 OR 1=1",
    "name with spaces",
    "repo.name",
    "../etc/passwd",
    "tab\tname",
    "",           # 空名
    None,         # 缺省
    "a" * 65,     # 超长
]

VALID_NAMES = [
    "code_index",
    "ai_research",
    "rag-skill",
    "Repo123",
    "a",
    "a" * 64,     # 上限长度
]


@pytest.fixture
def poison_db(monkeypatch):
    """把 code_index_service 的数据库连接替换为哨兵。

    任何走到 DB 层的调用都会抛错，用于证明非法输入在拼 SQL 之前就被拦下。
    """
    def _boom(*args, **kwargs):
        raise AssertionError("非法仓库名不应到达数据库层")

    monkeypatch.setattr(code_index_service, "get_code_index_db_connection", _boom)
    # 查询向量化也不应发生（校验应在 embedding 调用之前）
    monkeypatch.setattr(code_index_service, "get_query_embedding", _boom)
    return _boom


@pytest.fixture
def sql_recorder(monkeypatch):
    """记录真正被执行到的 SQL，用于强验证。

    poison_db 的哨兵会抛 AssertionError，而 search_code 内部有宽泛的
    `except Exception` 兜底 —— 哨兵被吞掉后函数照样返回空列表，
    断言"结果为空"就会**假通过**（即使白名单校验被删掉也照样绿）。

    这个 fixture 不抛异常，而是把 cursor.execute 收到的 SQL 原样记下来，
    于是可以直接断言"注入 payload 从未出现在任何被执行的 SQL 中"。
    撤掉白名单校验时该断言必然变红。
    """
    executed = []

    class _FakeCursor:
        def execute(self, sql, params=None):
            executed.append((sql, params))
            self._result = []

        def fetchall(self):
            return getattr(self, "_result", [])

        def fetchone(self):
            rows = getattr(self, "_result", [])
            return rows[0] if rows else (0,)

        def close(self):
            pass

    class _FakeConn:
        def cursor(self):
            return _FakeCursor()

        def close(self):
            pass

    monkeypatch.setattr(
        code_index_service, "get_code_index_db_connection", lambda: _FakeConn()
    )
    # 返回长度正确的假向量，避免 embedding 服务被真实调用
    monkeypatch.setattr(code_index_service, "get_query_embedding", lambda text: [0.0] * 8)
    return executed


class TestRepoNameValidation:
    """仓库名白名单本身"""

    @pytest.mark.parametrize("name", VALID_NAMES)
    def test_accepts_valid_names(self, name):
        assert is_valid_repo_name(name) is True
        assert assert_valid_repo_name(name) == name

    @pytest.mark.parametrize("name", INJECTION_PAYLOADS)
    def test_rejects_injection_payloads(self, name):
        assert is_valid_repo_name(name) is False

    @pytest.mark.parametrize("name", INJECTION_PAYLOADS)
    def test_assert_raises_for_invalid(self, name):
        with pytest.raises(ValueError):
            assert_valid_repo_name(name)

    def test_rejects_non_string_types(self):
        # 类型混淆：LLM 可能给出数字或对象，不能因为 int 可格式化就放行
        for bad in (123, 12.5, ["a"], {"a": 1}, True):
            assert is_valid_repo_name(bad) is False

    def test_existing_production_repo_names_still_pass(self):
        # 白名单不能把现存仓库挡在门外，否则修复会直接打断可用功能
        for name in ("code_index", "ai_research", "rag_skill"):
            assert is_valid_repo_name(name) is True


class TestSearchCodeRejectsInjection:
    """search_code 是注入的主入口（repo_name 来自 LLM 工具参数）"""

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    def test_returns_empty_without_touching_db(self, app, poison_db, payload):
        with app.app_context():
            app.config["CODE_INDEX_ENABLED"] = True
            assert code_index_service.search_code("查询内容", repo_name=payload) == []

    def test_rejects_even_when_user_id_is_none(self, app, poison_db):
        """越权路径：user_id=None 会跳过归属校验，但白名单必须仍然生效"""
        with app.app_context():
            app.config["CODE_INDEX_ENABLED"] = True
            assert code_index_service.search_code(
                "查询内容",
                repo_name="ai_research; SELECT current_user",
                user_id=None,
            ) == []

    def test_filters_invalid_names_from_indexed_repos(self, app, poison_db, monkeypatch):
        """未指定 repo 时，仓库名来自表名推断，需逐个复检。

        历史数据可能残留不合规命名（此前创建接口不校验格式）。
        """
        with app.app_context():
            app.config["CODE_INDEX_ENABLED"] = True
            monkeypatch.setattr(
                code_index_service,
                "list_indexed_repos",
                lambda user_id=None: ["good_repo", "bad; DROP TABLE users"],
            )
            # 合法仓库仍会走到 DB 层 —— 此处哨兵抛错属预期，
            # 关键在于结果里不含注入 payload。
            results = code_index_service.search_code("查询内容", user_id=None)
            assert all("DROP" not in json.dumps(r) for r in results)

    def test_returns_empty_when_all_repos_invalid(self, app, poison_db, monkeypatch):
        with app.app_context():
            app.config["CODE_INDEX_ENABLED"] = True
            monkeypatch.setattr(
                code_index_service,
                "list_indexed_repos",
                lambda user_id=None: ["bad; DROP TABLE users", "also bad"],
            )
            assert code_index_service.search_code("查询内容", user_id=None) == []

    @pytest.mark.parametrize("payload", [
        "ai_research; SELECT current_user",
        "x; DROP TABLE users",
        "a'; DELETE FROM code_repositories; --",
        "repo UNION SELECT 1,2,3",
    ])
    def test_payload_never_reaches_executed_sql(self, app, sql_recorder, payload):
        """强验证：注入 payload 不得出现在任何被执行的 SQL 中。

        与 poison_db 的用例不同，这里哨兵**不抛异常**，而是把 cursor.execute
        收到的 SQL 原样记下。原因：search_code 内部有宽泛的 `except Exception`，
        poison_db 抛出的 AssertionError 会被吞掉、函数照样返回空列表 ——
        那样"结果为空"的断言在**删掉白名单校验后依然为真**（假通过）。

        本用例直接断言 SQL 内容，撤掉校验时 payload 会拼进表名并必然变红。
        """
        with app.app_context():
            app.config["CODE_INDEX_ENABLED"] = True
            code_index_service.search_code("查询内容", repo_name=payload, user_id=None)

        for sql, params in sql_recorder:
            assert payload not in sql, f"注入 payload 进入了 SQL: {sql!r}"
            # 参数化位置也不应携带 payload
            if params:
                assert all(payload not in str(p) for p in params)
        # 校验生效时，压根不该执行到任何 SQL
        assert sql_recorder == []


class TestOtherTableBuildingEntryPoints:
    """其余拼表名的入口同样要设防（纵深防御）"""

    def test_diagnose_index_rejects_payload(self, app, poison_db):
        with app.app_context():
            result = code_index_service.diagnose_index("x; DROP TABLE users")
            assert result["status"] == "invalid_repo_name"
            # scripts/diagnose_index.py 会直接读这两个键，缺失会 KeyError
            assert "message" in result

    def test_test_search_rejects_payload(self, app, sql_recorder):
        """test_search 内部有宽泛 except，断言 SQL 内容才不会假绿"""
        payload = "x; DROP TABLE users"
        with app.app_context():
            result = code_index_service.test_search("查询", payload)
            assert result["results"] == []
            assert "error" in result
            for sql, params in sql_recorder:
                assert payload not in sql
            assert sql_recorder == []

    def test_get_repo_stats_rejects_payload(self, app, sql_recorder):
        payload = "x; DROP TABLE users"
        with app.app_context():
            app.config["CODE_INDEX_ENABLED"] = True
            result = code_index_service.get_repo_stats(payload)
            # 与"表不存在"分支保持一致的键，调用方不必特判
            assert result["indexed"] is False
            assert result.get("error") == "仓库名不合规"
            for sql, params in sql_recorder:
                assert payload not in sql
            assert sql_recorder == []

    def test_diagnose_index_never_puts_payload_in_sql(self, app, sql_recorder):
        """diagnose_index 走的是 information_schema 参数化查询 + COUNT(*) 拼接。

        前半段安全（payload 作为绑定参数传入），后半段是表名拼接，
        必须靠白名单挡住。
        """
        payload = "x; DROP TABLE users"
        with app.app_context():
            result = code_index_service.diagnose_index(payload)
            assert result["status"] == "invalid_repo_name"
            for sql, params in sql_recorder:
                assert payload not in sql
            assert sql_recorder == []

    def test_delete_index_rejects_payload_before_connecting(self, app, monkeypatch):
        """delete_index 拼的是 DROP TABLE，注入后果最严重。

        校验必须发生在 create_engine 之前：非法输入不应产生任何数据库连接。
        """
        from app.services import code_index_builder

        # delete_index 内部 `from sqlalchemy import create_engine`，
        # 故 patch sqlalchemy 命名空间即可覆盖。
        import sqlalchemy

        def _no_engine(*args, **kwargs):
            raise AssertionError("非法仓库名不应建立数据库连接")

        monkeypatch.setattr(sqlalchemy, "create_engine", _no_engine)

        with app.app_context():
            result = code_index_builder.delete_index("x; DROP TABLE users")
            assert result["status"] == "error"
            assert "非法仓库名" in result["error"]

    def test_delete_indexed_files_fails_closed(self, app, db, monkeypatch):
        """非法名必须抛错，不能"跳过 SQL 但删掉 IndexedFile 记录"。

        后者更危险：向量还在、记录没了，下次增量索引认为文件从未索引过，
        重复写入新向量。
        """
        from app.services import code_index_builder

        # delete_indexed_files 内部 `import psycopg2` 后调 psycopg2.connect，
        # 用哨兵确保校验发生在建连接之前。
        import psycopg2

        def _no_connect(*args, **kwargs):
            raise AssertionError("非法仓库名不应建立数据库连接")

        monkeypatch.setattr(psycopg2, "connect", _no_connect)

        with app.app_context():
            with pytest.raises(ValueError, match="非法仓库名"):
                code_index_builder.delete_indexed_files(
                    repo_id=1,
                    repo_name="x; DROP TABLE users",
                    file_paths=["a.py"],
                )

    def test_build_index_rejects_payload_before_scan(self, app, monkeypatch, temp_dir):
        """build_index 校验要早于文件系统访问"""
        from app.services import code_index_builder

        scanned = []

        def _no_scan(*args, **kwargs):
            scanned.append(1)
            raise AssertionError("非法仓库名不应扫描文件系统")

        monkeypatch.setattr(code_index_builder, "SimpleDirectoryReader", _no_scan)

        with app.app_context():
            result = code_index_builder.build_index(
                repo_id=1,
                repo_name="x; DROP TABLE users",
                repo_path=temp_dir,
            )
            assert result["status"] == "error"
            assert "非法仓库名" in result["error"]
            assert scanned == []


class TestCreateRepoRouteValidation:
    """创建接口：源头拦截，避免不合规名字落库"""

    def test_rejects_invalid_name(self, client, test_user):
        response = client.post('/api/code-repos', json={
            'name': 'bad; DROP TABLE users',
            'path': '/tmp',
        })
        assert response.status_code == 400
        assert '仓库名称' in response.get_json()['message']

    def test_rejects_empty_name(self, client, test_user):
        response = client.post('/api/code-repos', json={'name': '', 'path': '/tmp'})
        assert response.status_code == 400

    def test_rejects_overlong_name(self, client, test_user):
        response = client.post('/api/code-repos', json={
            'name': 'a' * 65, 'path': '/tmp',
        })
        assert response.status_code == 400

    def test_accepts_valid_name(self, client, test_user, temp_dir):
        response = client.post('/api/code-repos', json={
            'name': 'my-repo_1',
            'path': temp_dir,
        })
        assert response.status_code == 201
        assert response.get_json()['repo']['name'] == 'my-repo_1'


class TestAgentPathPassesUserId:
    """修复越权：/api/agent/run 必须把 user_id 透传到工具层"""

    @pytest.fixture
    def scripted_agent(self, app, db, monkeypatch):
        """让 LLM 按脚本依次返回：调工具 → 给最终答案。

        返回 (captured_kwargs, monkeypatched_tool) 用于断言。
        """
        captured = {}
        tool_calls = []

        def fake_execute_tool(name, arguments, user_id=None):
            captured["name"] = name
            captured["arguments"] = arguments
            captured["user_id"] = user_id
            tool_calls.append((name, arguments, user_id))
            return json.dumps({"results": []})

        monkeypatch.setattr(agent_service, "execute_tool", fake_execute_tool)

        responses = iter([
            json.dumps({
                "thinking": "需要搜索代码",
                "action": "use_tool",
                "tool_name": "search_code",
                "tool_args": {"query": "登录逻辑"},
            }),
            json.dumps({
                "thinking": "信息够了",
                "action": "final_answer",
                "final_answer": "完成",
            }),
        ])

        monkeypatch.setattr(
            agent_service.AIService, "sync_complete",
            lambda self, prompt, system_prompt=None: next(responses),
        )
        return captured, tool_calls

    def test_user_id_reaches_tool_layer(self, app, scripted_agent):
        captured, _ = scripted_agent
        with app.app_context():
            agent = agent_service.AgentWorkflow(max_steps=3)
            result = agent.run("找登录逻辑", user_id=42)

        assert result.success is True
        assert captured["name"] == "search_code"
        assert captured["user_id"] == 42, (
            "user_id 未透传到工具层 —— search_code 会跳过仓库归属校验"
        )

    def test_anonymous_run_passes_none_explicitly(self, app, scripted_agent):
        """未登录时传 None 是有意的：search_code 会因此拒绝所有私有仓库。

        这里断言的是"参数确实被传下去了"，而非依赖默认值。
        """
        captured, _ = scripted_agent
        with app.app_context():
            agent = agent_service.AgentWorkflow(max_steps=3)
            agent.run("找登录逻辑")

        assert "user_id" in captured
        assert captured["user_id"] is None

    def test_route_passes_authenticated_user_id(self, client, test_user, monkeypatch):
        """路由层：get_current_user 的结果必须传给 AgentWorkflow.run"""
        captured = {}

        def fake_run(self, task, context="", on_step=None, user_id=None):
            captured["user_id"] = user_id
            return agent_service.AgentResult(
                success=True, final_answer="ok", steps=[]
            )

        monkeypatch.setattr(agent_service.AgentWorkflow, "run", fake_run)
        monkeypatch.setattr(
            agent_service.AIService, "sync_complete",
            lambda self, prompt, system_prompt=None: "{}",
        )

        # 未带 JWT：get_current_user 返回 None，不应崩溃
        response = client.post('/api/agent/run', json={'task': '测试'})
        assert response.status_code == 200
        assert captured["user_id"] is None


class TestAgentPathBlocksDangerousTools:
    """传入 user_id 会放宽文件写工具的路径白名单，
    而 Agent 路径没有确认通道，故危险工具必须 fail-closed。"""

    @pytest.fixture
    def tool_capture(self, monkeypatch):
        calls = []

        def fake_execute_tool(name, arguments, user_id=None):
            calls.append((name, user_id))
            return json.dumps({"ok": True})

        monkeypatch.setattr(agent_service, "execute_tool", fake_execute_tool)
        return calls

    def _script(self, monkeypatch, tool_name, tool_args=None):
        responses = iter([
            json.dumps({
                "thinking": "执行工具",
                "action": "use_tool",
                "tool_name": tool_name,
                "tool_args": tool_args or {},
            }),
            json.dumps({
                "thinking": "结束",
                "action": "final_answer",
                "final_answer": "done",
            }),
        ])
        monkeypatch.setattr(
            agent_service.AIService, "sync_complete",
            lambda self, prompt, system_prompt=None: next(responses),
        )

    @pytest.mark.parametrize("dangerous_tool", [
        "write_file", "edit_file", "run_shell",
        "execute_code", "query_database", "web_search",
    ])
    def test_dangerous_tools_are_refused(self, app, monkeypatch, tool_capture,
                                         dangerous_tool):
        self._script(monkeypatch, dangerous_tool)
        with app.app_context():
            agent = agent_service.AgentWorkflow(max_steps=3)
            result = agent.run("删库", user_id=42)

        assert tool_capture == [], f"危险工具 {dangerous_tool} 不应被执行"
        # 拒绝信息要回灌进对话历史，让 LLM 知道该工具不可用
        refused = [s for s in result.steps
                   if s.step_type == "tool_call" and s.tool_result]
        assert refused, "应记录一条带拒绝结果的工具调用步骤"
        assert "不支持执行危险工具" in refused[0].tool_result

    def test_safe_tools_still_work(self, app, monkeypatch, tool_capture):
        """不能一刀切禁掉所有工具，否则 Agent 功能整体失效"""
        self._script(monkeypatch, "get_current_time")
        with app.app_context():
            agent = agent_service.AgentWorkflow(max_steps=3)
            result = agent.run("现在几点", user_id=42)

        assert tool_capture == [("get_current_time", 42)]
        assert result.success is True

    def test_search_code_still_works(self, app, monkeypatch, tool_capture):
        """search_code 不在 DANGEROUS_TOOLS 中，且靠 user_id 做隔离，应放行"""
        self._script(monkeypatch, "search_code", {"query": "登录"})
        with app.app_context():
            agent = agent_service.AgentWorkflow(max_steps=3)
            agent.run("找登录逻辑", user_id=7)

        assert tool_capture == [("search_code", 7)]
