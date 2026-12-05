"""RAG 知识库的用户隔离与缓存隔离安全测试

覆盖两个此前存在的缺陷（均为 fail-open：`user_id` 为空时不加过滤）：

  1. **user_id=None 跨用户检索/删除**
     `rag_service` 四个函数原本的写法都是「user_id 为 None 就不过滤」：
       - `_hybrid_search`: `if user_id is not None: filter(...)` → 搜全部用户的文档
       - `list_documents`:  else 分支 `Document.query.order_by(...)` → 列出全部
       - `delete_document`: `if user_id is not None and doc.user_id != user_id`
                            → 归属校验被整体跳过，可删任何人的文档
       - `process_and_store`: user_id=None 直接入库 → 产生谁都看不见的孤儿文档
     而 user_id 为 None 的路径真实存在：`routes/rag.py` 四个接口原本都无认证
     装饰器，写的是 `user.id if user else None`；WebSocket `handle_connect`
     也允许匿名连接，`_connected_users.get(sid)` 返回 None 后一路传到
     `knowledge_search` 工具。

  2. **RAG 响应缓存跨用户串台**
     `search()` 的缓存键是 `f"rag_{top_k}"`，**不含 user_id**。
     两个用户搜同一 query 会命中同一条缓存 —— 后搜的用户直接拿到先搜用户的
     结果，`_hybrid_search` 根本不会被调用。
     这个缺陷比 #1 更严重：它发生在两个**已登录的合法用户**之间，
     必然触发，且即使修好 user_id=None 也依然存在。

验证手法说明（沿用 test_code_index_security.py 的做法）：
  user_id=None 的用例把 `_hybrid_search` 换成**记录型 mock**（只记录入参、
  不抛异常）。这样断言"它从未被调用"才有鉴别力 —— 若改用抛异常的哨兵，
  异常可能被上层的宽泛 `except Exception` 吞掉，删掉修复后测试依然绿。
  ⚠️ 本项目曾踩过这个坑：会抛异常的 mock + 宽泛 catch = 假绿。

⚠️ CACHE_ENABLED 已在 conftest._restore_global_config 的 watched 列表中，
   用例里临时打开不会跨用例泄漏。
"""
import json

import pytest

from app.services import rag_service
from app.services import tool_service
from app.models import Document, DocumentChunk


@pytest.fixture
def recording_hybrid(monkeypatch):
    """把 _hybrid_search 换成记录型 mock。

    返回 list，元素是每次调用收到的 user_id。
    不抛异常 —— 只记录，让"是否被调用"成为可断言的事实。
    """
    calls = []

    def fake(query, top_k=None, user_id=None):
        calls.append(user_id)
        return [{
            "document_id": (user_id or 0) * 100,
            "chunk_index": 0,
            "score": 1.0,
            "content": f"属于 user_id={user_id} 的私密内容",
            "filename": f"u{user_id}.pdf",
        }]

    monkeypatch.setattr(rag_service, "_hybrid_search", fake)
    return calls


@pytest.fixture
def fresh_cache(app):
    """独立的内存缓存实例，避免用例间互相污染。"""
    from app.services.cache_service import MemoryCacheService
    cache = MemoryCacheService()
    original = rag_service.cache_service_module.cache_service
    rag_service.cache_service_module.cache_service = cache
    app.config["CACHE_ENABLED"] = True
    app.config["RAG_TOP_K"] = 3
    app.config["RAG_QUERY_REWRITE_ENABLED"] = False
    app.config["RAG_RERANK_ENABLED"] = False
    yield cache
    rag_service.cache_service_module.cache_service = original


class TestSearchRequiresUserId:
    """search / _hybrid_search 的 fail-closed"""

    def test_search_without_user_id_returns_empty(self, app, recording_hybrid):
        with app.app_context():
            assert rag_service.search("公司机密文档", top_k=3, user_id=None) == []

    def test_search_without_user_id_never_queries_vector_store(
        self, app, recording_hybrid
    ):
        """核心断言：检索层根本没被触达（不只是"恰好返回空"）"""
        with app.app_context():
            rag_service.search("公司机密文档", top_k=3, user_id=None)
        assert recording_hybrid == [], (
            "_hybrid_search 被调用了，说明 user_id=None 未被拦截"
        )

    def test_hybrid_search_directly_without_user_id(self, app, monkeypatch):
        """直接调 _hybrid_search 也必须 fail-closed。

        必须单独覆盖：search() 层的 guard 不能代替它 —— _hybrid_search 是
        独立函数，将来若有人新增调用方，这一层才是最后防线。
        mock get_embeddings 以便在 embedding 之前就该返回（顺带验证不浪费算力）。
        """
        called = []
        monkeypatch.setattr(
            rag_service, "get_embeddings",
            lambda texts: (called.append(texts), [[0.0] * 4096])[1],
        )
        with app.app_context():
            assert rag_service._hybrid_search("q", top_k=3, user_id=None) == []
        assert called == [], "user_id=None 时不应调用 embedding（浪费外部算力）"

    def test_search_with_user_id_passes_it_through(self, app, recording_hybrid):
        with app.app_context():
            rag_service.search("正常查询", top_k=3, user_id=7)
        assert recording_hybrid == [7], "user_id 必须原样传给检索层"


class TestCacheIsolationBetweenUsers:
    """缺陷 #2：缓存键必须含 user_id"""

    def test_two_users_same_query_get_own_results(
        self, app, fresh_cache, recording_hybrid
    ):
        with app.app_context():
            r1 = rag_service.search("公司机密文档", top_k=3, user_id=1)
            r2 = rag_service.search("公司机密文档", top_k=3, user_id=2)

        assert "user_id=1" in r1[0]["content"]
        assert "user_id=2" in r2[0]["content"], (
            "user_id=2 拿到了别人的缓存结果 —— 缓存键未含 user_id"
        )

    def test_each_user_triggers_own_retrieval(self, app, fresh_cache, recording_hybrid):
        with app.app_context():
            rag_service.search("公司机密文档", top_k=3, user_id=1)
            rag_service.search("公司机密文档", top_k=3, user_id=2)
        assert recording_hybrid == [1, 2], (
            f"期望两个用户各自触发一次检索，实际 {recording_hybrid}"
        )

    def test_cache_keys_differ_by_user(self, app, fresh_cache, recording_hybrid):
        """直接验证缓存键本身（白盒，防止将来改回不含 user 的键）

        ⚠️ 必须带 recording_hybrid：否则走真实 _hybrid_search 去查 document_chunks，
        而本用例没有 db fixture（表未创建），会 UndefinedTable。
        这里关心的是缓存键，不是检索本身。
        """
        with app.app_context():
            rag_service.search("公司机密文档", top_k=3, user_id=1)
            rag_service.search("公司机密文档", top_k=3, user_id=2)
        keys = list(fresh_cache._cache.keys())
        assert len(keys) == 2, f"两个用户应产生 2 条缓存，实际 {len(keys)}: {keys}"

    def test_same_user_still_hits_cache(self, app, fresh_cache, recording_hybrid):
        """隔离不能误伤缓存本身：同一用户二次查询应命中"""
        with app.app_context():
            first = rag_service.search("公司机密文档", top_k=3, user_id=1)
            second = rag_service.search("公司机密文档", top_k=3, user_id=1)
        assert recording_hybrid == [1], (
            f"同用户重复查询应命中缓存，实际检索了 {len(recording_hybrid)} 次"
        )
        assert first == second

    def test_anonymous_request_cannot_read_any_cache(
        self, app, fresh_cache, recording_hybrid
    ):
        """顺序关键：先让真实用户写缓存，再用 None 去读同一 query。

        这是缺陷 #1 与 #2 的交叉点 —— search() 的 guard 必须在缓存查询【之前】，
        否则匿名请求仍能命中真实用户写入的缓存。
        """
        with app.app_context():
            rag_service.search("公司机密文档", top_k=3, user_id=1)
            assert len(recording_hybrid) == 1

            anonymous = rag_service.search("公司机密文档", top_k=3, user_id=None)
        assert anonymous == [], "匿名请求读到了真实用户的缓存"


class TestListDocumentsRequiresUserId:
    def test_list_without_user_id_returns_empty(self, app, db, test_user):
        with app.app_context():
            d = Document(filename="a.pdf", file_type="pdf", file_size=1,
                         chunk_count=1, user_id=test_user.id)
            db.session.add(d)
            db.session.commit()

            assert rag_service.list_documents(user_id=None) == []

    def test_list_returns_only_own_documents(self, app, db, test_user, second_user):
        with app.app_context():
            for uid, name in ((test_user.id, "a.pdf"), (second_user.id, "b.pdf")):
                db.session.add(Document(
                    filename=name, file_type="pdf", file_size=1,
                    chunk_count=1, user_id=uid,
                ))
            db.session.commit()

            docs = rag_service.list_documents(user_id=test_user.id)
        assert [d["filename"] for d in docs] == ["a.pdf"]


class TestDeleteDocumentRequiresUserId:
    def _make_doc(self, db, owner_id):
        doc = Document(filename="x.pdf", file_type="pdf", file_size=1,
                       chunk_count=1, user_id=owner_id)
        db.session.add(doc)
        db.session.commit()
        return doc

    def test_delete_without_user_id_refused(self, app, db, test_user):
        with app.app_context():
            doc = self._make_doc(db, owner_id=test_user.id)
            assert rag_service.delete_document(doc.id, user_id=None) is False
            # 文档必须真的还在
            assert db.session.get(Document, doc.id) is not None

    def test_delete_other_users_document_refused(
        self, app, db, test_user, second_user
    ):
        with app.app_context():
            doc = self._make_doc(db, owner_id=test_user.id)
            assert rag_service.delete_document(doc.id, user_id=second_user.id) is False
            assert db.session.get(Document, doc.id) is not None

    def test_delete_own_document_succeeds(self, app, db, test_user):
        """fail-closed 不能误伤正常路径"""
        with app.app_context():
            doc = self._make_doc(db, owner_id=test_user.id)
            assert rag_service.delete_document(doc.id, user_id=test_user.id) is True
            assert db.session.get(Document, doc.id) is None


class TestProcessAndStoreRequiresUserId:
    def test_store_without_user_id_raises(self, app, db):
        """否则会创建谁都看不见的孤儿文档（list/search 都要求 user_id 非空）"""
        with app.app_context():
            with pytest.raises(ValueError, match="归属"):
                rag_service.process_and_store(None, user_id=None)


class TestRoutesRequireAuthentication:
    """路由层：匿名请求必须 401，而不是静默返回空"""

    def test_anonymous_search_rejected_401(self, client):
        r = client.post("/api/documents/search", json={"query": "机密"})
        assert r.status_code == 401

    def test_anonymous_list_rejected_401(self, client):
        assert client.get("/api/documents").status_code == 401

    def test_anonymous_delete_rejected_401(self, client):
        assert client.delete("/api/documents/1").status_code == 401

    def test_anonymous_upload_rejected_401(self, client):
        r = client.post("/api/documents/upload", data={})
        assert r.status_code == 401

    def test_authed_list_returns_own_documents(
        self, auth_client, test_user, second_user, app, db
    ):
        """加认证后正常路径仍可用，且只返回本人文档（回归保护 + 越权保护）"""
        with app.app_context():
            db.session.add(Document(filename="mine.pdf", file_type="pdf",
                                    file_size=1, chunk_count=1, user_id=test_user.id))
            db.session.add(Document(filename="theirs.pdf", file_type="pdf",
                                    file_size=1, chunk_count=1, user_id=second_user.id))
            db.session.commit()

        r = auth_client.get("/api/documents")
        assert r.status_code == 200
        names = [d["filename"] for d in r.get_json()]
        assert names == ["mine.pdf"], f"越权：返回了他人文档 {names}"

    def test_authed_user_cannot_delete_others_document(
        self, app, client, auth_client, test_user, second_user, db
    ):
        with app.app_context():
            doc = Document(filename="victim.pdf", file_type="pdf", file_size=1,
                           chunk_count=1, user_id=second_user.id)
            db.session.add(doc)
            db.session.commit()
            doc_id = doc.id

        r = auth_client.delete(f"/api/documents/{doc_id}")
        assert r.status_code == 404
        with app.app_context():
            assert db.session.get(Document, doc_id) is not None


class TestReadFileToolIsolation:
    """缺陷 #3：read_file 工具按 filename 查文档时不按归属过滤。

    这是与 search/list/delete 同一漏洞家族的另一条路径 —— 工具调用入口。
    _exec_read_file 原本不接收 user_id，用户 A 能读到用户 B 上传的同名文档。
    修复：_dispatch_tool 把 user_id 透传进来，查询加 user_id 过滤 + fail-closed。

    ⚠️ KNOWLEDGE_SEARCH_ENABLED 已在 conftest watched 列表中，临时打开不会泄漏。
    """

    def _make_doc(self, db, owner_id, filename, content="机密内容"):
        doc = Document(filename=filename, file_type="pdf", file_size=1,
                       chunk_count=1, user_id=owner_id)
        db.session.add(doc)
        db.session.commit()
        db.session.add(DocumentChunk(
            document_id=doc.id, chunk_index=0, content=content,
        ))
        db.session.commit()
        return doc

    def test_read_file_without_user_id_refused(self, app, db, test_user):
        """user_id=None 必须 fail-closed（匿名 WebSocket 连接的场景）"""
        with app.app_context():
            app.config["KNOWLEDGE_SEARCH_ENABLED"] = True
            self._make_doc(db, test_user.id, "secret.pdf")
            out = json.loads(tool_service._exec_read_file(
                {"filename": "secret.pdf"}, user_id=None))
        assert "error" in out, f"user_id=None 时不应返回内容: {out}"

    def test_read_file_cannot_read_others_document(
        self, app, db, test_user, second_user
    ):
        """核心：A 不能读 B 上传的同名文档"""
        with app.app_context():
            app.config["KNOWLEDGE_SEARCH_ENABLED"] = True
            self._make_doc(db, second_user.id, "shared.pdf", content="B的私密内容")

            out = json.loads(tool_service._exec_read_file(
                {"filename": "shared.pdf"}, user_id=test_user.id))

        assert "error" in out, f"读到了他人文档: {out}"
        assert "content" not in out or "B的私密内容" not in out.get("content", "")

    def test_read_file_own_document_succeeds(self, app, db, test_user):
        """fail-closed 不能误伤正常路径：读自己的文档应成功"""
        with app.app_context():
            app.config["KNOWLEDGE_SEARCH_ENABLED"] = True
            self._make_doc(db, test_user.id, "mine.pdf", content="我的内容")

            out = json.loads(tool_service._exec_read_file(
                {"filename": "mine.pdf"}, user_id=test_user.id))

        assert "error" not in out, f"读自己的文档失败: {out}"
        assert out["content"] == "我的内容"

    def test_same_filename_different_owners_isolated(self, app, db, test_user, second_user):
        """同名文件分属不同用户时，各自只能读到自己的那份"""
        with app.app_context():
            app.config["KNOWLEDGE_SEARCH_ENABLED"] = True
            self._make_doc(db, test_user.id, "report.pdf", content="A的版本")
            self._make_doc(db, second_user.id, "report.pdf", content="B的版本")

            out_a = json.loads(tool_service._exec_read_file(
                {"filename": "report.pdf"}, user_id=test_user.id))
            out_b = json.loads(tool_service._exec_read_file(
                {"filename": "report.pdf"}, user_id=second_user.id))

        assert out_a.get("content") == "A的版本", f"A 读错内容: {out_a}"
        assert out_b.get("content") == "B的版本", f"B 读错内容: {out_b}"

    def test_dispatch_passes_user_id_to_read_file(self, app, db, test_user, monkeypatch):
        """白盒：验证 _dispatch_tool 确实把 user_id 透传给 _exec_read_file。

        用记录型 mock（不抛异常），断言收到的 user_id 正确 ——
        防止将来有人在 dispatch 里又把 user_id 漏掉（回归防护）。
        """
        captured = {}

        def fake_read_file(args, user_id=None):
            captured["user_id"] = user_id
            return json.dumps({"content": "ok"})

        monkeypatch.setattr(tool_service, "_exec_read_file", fake_read_file)
        with app.app_context():
            tool_service._dispatch_tool("read_file", {"filename": "x.pdf"}, user_id=test_user.id)
        assert captured.get("user_id") == test_user.id, (
            f"_dispatch_tool 未把 user_id 传给 read_file，收到 {captured.get('user_id')}"
        )
