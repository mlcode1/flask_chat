"""混合检索：向量 + BM25 双路独立召回 + RRF 融合

本文件覆盖三件事：

  1. **RRF 融合数学本身**（`_rrf_fuse`）
     纯函数，不打库。验证 score = Σ w_i/(k + rank_i)，以及"某一路没召回"
     时该路贡献为 0（rank/score 记为 None）。

  2. **BM25 现在是独立召回通道**
     这是引入 RRF 的**前提**。原实现把 BM25 索引建在向量已返回的 top_k*3 条
     之上，BM25 没有召回能力 —— 关键词精确命中但向量没召回的 chunk 永远进不了
     候选池。用例 `test_bm25_can_recall_what_vector_missed` 构造的正是这种 chunk：
     embedding 为全零向量（与任何 query 都不相似），但文本精确含关键词，
     必须由词法通道独立捞回。撤掉"独立召回"这条改动，该用例会失败。

  3. **降级路径**
     - embedding 全挂 → 只剩 BM25（原实现直接 return [] 让整个检索失效）
     - 语料超过 RAG_BM25_MAX_CHUNKS → 只剩向量
     - RAG_HYBRID_ENABLED=false → 纯向量，且 score 保持 cosine 语义

⚠️ 本文件所有用例都会清空 BM25 索引缓存（fresh_bm25_cache），
   并 mock get_embeddings 返回**确定性向量**，不打真实 embedding 服务。

⚠️ 向量由 mock 直接写入 document_chunks.embedding，不依赖 pgvector 的
   索引/扩展能力；但 cosine_distance 是真实 SQL，故这些用例**必须**走
   db fixture（真实 PostgreSQL 测试库）。
"""
import pytest

from app.services import rag_service
from app.models import Document, DocumentChunk


# ------------------------------------------------------------------
# fixtures
# ------------------------------------------------------------------

DIM = 4096


@pytest.fixture(autouse=True)
def fresh_bm25_cache():
    """每个用例从空的 BM25 索引缓存开始。

    ⚠️ 必须清：索引缓存按 user_id 键控，用例间复用同一 user_id 而语料不同，
    指纹（count/max_id/created_at）存在理论上的撞车窗口，
    不清就会拿到上一个用例的索引 —— 那种失败极难定位。
    """
    rag_service.invalidate_bm25_cache()
    yield
    rag_service.invalidate_bm25_cache()


def _no_retry_sleep(monkeypatch):
    """embedding 重试会 sleep 1s，重试 2 次 = 白等 2 秒。测试里跳过。"""
    monkeypatch.setattr(rag_service.time, "sleep", lambda _s: None)


def _add_corpus(db, owner_id, chunks):
    """写入一个文档 + 若干 chunk。

    Args:
        chunks: [(content, embedding), ...]

    Returns:
        Document
    """
    doc = Document(
        filename="corpus.md", file_type="md", file_size=100,
        chunk_count=len(chunks), user_id=owner_id,
    )
    db.session.add(doc)
    db.session.flush()
    for i, (content, emb) in enumerate(chunks):
        db.session.add(DocumentChunk(
            document_id=doc.id, chunk_index=i, content=content, embedding=emb,
        ))
    db.session.commit()
    # 新增语料必须让索引缓存失效（本文件的 autouse fixture 已在用例开始时清过，
    # 这里是防止同一用例内多次写语料后索引陈旧）
    rag_service.invalidate_bm25_cache(owner_id)
    return doc


def _onehot(idx):
    """第 idx 维为 1 的单位向量。

    ⚠️ 一律用单位向量而非零向量：pgvector 的 cosine_distance 对零向量得 NaN，
    NaN 参与 ORDER BY 行为不可预期，会让断言以无法解释的方式失败。
    """
    v = [0.0] * DIM
    v[idx] = 1.0
    return v


QUERY_VEC = _onehot(0)     # query 向量：第 0 维


def _stub_embeddings(monkeypatch, mapping=None, fail=False, calls=None):
    """把 get_embeddings 换成确定性实现。

    Args:
        mapping: {text: vector}，未登记的文本返回 QUERY_VEC（见下方警告）
        fail:    True 时抛异常（模拟 Ollama 未启动）
        calls:   list，用于记录每次收到的 texts（验证是否白跑 embedding）

    ⚠️ 未登记的文本**绝不能**返回全零向量：pgvector 的 cosine_distance
       对零向量会得到 NaN，NaN 参与 ORDER BY 的行为不可预期，
       会让断言以无法解释的方式失败。默认值必须是合法的单位向量。

    ⚠️ fail 模式必须真的抛异常而不是返回坏向量 ——
       要验证的是 `_vector_search` 的重试与降级分支真的被走到。
    """

    def fake(texts):
        if calls is not None:
            calls.append(list(texts))
        if fail:
            raise RuntimeError("embedding 服务不可用（测试桩）")
        if mapping is not None:
            return [mapping.get(t, QUERY_VEC) for t in texts]
        return [QUERY_VEC for _ in texts]

    monkeypatch.setattr(rag_service, "get_embeddings", fake)


# ------------------------------------------------------------------
# 1. RRF 融合数学
# ------------------------------------------------------------------

class TestRrfFuse:
    def test_score_is_sum_of_weighted_reciprocal_ranks(self):
        """score(d) = Σ w_i / (k + rank_i)，rank 从 1 开始"""
        list_a = [("A", {"id": "A"}, 0.9), ("B", {"id": "B"}, 0.8)]
        list_b = [("B", {"id": "B"}, 5.0), ("C", {"id": "C"}, 4.0)]

        fused = rag_service._rrf_fuse([list_a, list_b], [0.7, 0.3], 60)

        assert fused["A"]["rrf"] == pytest.approx(0.7 / 61)
        assert fused["B"]["rrf"] == pytest.approx(0.7 / 62 + 0.3 / 61)
        assert fused["C"]["rrf"] == pytest.approx(0.3 / 62)

    def test_hit_in_both_lists_beats_single_list_top(self):
        """RRF 的核心价值：两路都召回的条目应压过单路第一名"""
        list_a = [("only_a", {}, 0.99), ("both", {}, 0.10)]
        list_b = [("only_b", {}, 99.0), ("both", {}, 0.01)]

        fused = rag_service._rrf_fuse([list_a, list_b], [0.5, 0.5], 60)
        ranked = sorted(fused, key=lambda k: -fused[k]["rrf"])

        assert ranked[0] == "both", (
            f"两路共同命中的条目没有排第一，实际顺序 {ranked}"
        )

    def test_missing_list_recorded_as_none(self):
        """未被某一路召回时，该路的 rank/score 必须是 None 而不是 0。

        0 与 None 语义完全不同：bm25_score=0 意味着"命中了但分数为 0"，
        None 才是"根本没被这一路召回"。前端与调用方要靠这个区分降级情况。
        """
        list_a = [("A", {}, 0.9)]
        fused = rag_service._rrf_fuse([list_a, []], [0.7, 0.3], 60)

        assert fused["A"]["ranks"] == [1, None]
        assert fused["A"]["scores"][1] is None

    def test_rrf_k_changes_head_dominance(self):
        """k 越小越接近赢者通吃，k 越大越"民主"（验证配置真的生效）。

        度量方式：同一列表内 rank1 与 rank2 的**分数比** = (k+2)/(k+1)。
        k→0 时比值→2（头部拿双倍，赢者通吃）；k→∞ 时比值→1（名次几乎不重要）。

        ⚠️ 不能用「两个 chunk 的分差」来度量：若其中一个被两路同时命中，
        它的分数恒高于单路命中者，分差的正负由召回路数决定、与 k 无关
        （本用例第一版就是这么写错的，断言恒假却看着像在测 k）。
        """
        ranked = [("head", {}, 0.9), ("second", {}, 0.8)]

        ratio_small_k = None
        ratio_large_k = None
        for k, holder in ((1, "small"), (1000, "large")):
            fused = rag_service._rrf_fuse([ranked, []], [1.0, 0.0], k)
            ratio = fused["head"]["rrf"] / fused["second"]["rrf"]
            if holder == "small":
                ratio_small_k = ratio
            else:
                ratio_large_k = ratio

        assert ratio_small_k == pytest.approx(3 / 2), (
            f"k=1 时 rank1/rank2 应为 (k+2)/(k+1)=1.5，实际 {ratio_small_k}"
        )
        assert ratio_large_k == pytest.approx(1002 / 1001), (
            f"k=1000 时比值应趋近 1，实际 {ratio_large_k}"
        )
        assert ratio_small_k > ratio_large_k, (
            "k 增大没有削弱头部名次优势，RRF 平滑常数未按预期生效"
        )

    def test_weights_scale_contribution(self):
        """权重按比例缩放各路贡献"""
        list_a = [("A", {}, 1.0)]
        w1 = rag_service._rrf_fuse([list_a, []], [1.0, 0.0], 60)["A"]["rrf"]
        w2 = rag_service._rrf_fuse([list_a, []], [2.0, 0.0], 60)["A"]["rrf"]
        assert w2 == pytest.approx(w1 * 2)

    def test_zero_weight_list_cannot_promote(self):
        """权重为 0 的一路不能把条目挤进结果（配置能真正关掉某一路）"""
        list_a = [("A", {}, 0.9)]
        list_b = [("B", {}, 999.0)]

        fused = rag_service._rrf_fuse([list_a, list_b], [1.0, 0.0], 60)
        ranked = sorted(fused, key=lambda k: -fused[k]["rrf"])

        assert ranked[0] == "A"
        assert fused["B"]["rrf"] == 0.0


# ------------------------------------------------------------------
# 2. BM25 独立召回能力（引入 RRF 的前提）
# ------------------------------------------------------------------

class TestBm25IsIndependentChannel:
    def test_bm25_can_recall_what_vector_missed(
        self, app, db, test_user, monkeypatch
    ):
        """核心用例：向量完全召不回、但关键词精确命中的 chunk 必须能进结果。

        构造：目标 chunk 的 embedding 与 query **正交**（余弦相似度 0，向量通道
        必然把它排在末尾），干扰 chunk 与 query 完全同向（相似度 1）但
        **完全不含关键词**。

        ⚠️ 两个必须同时成立的前提，少一个用例就没有鉴别力：
          ① 干扰项数量必须**超过候选池**（pool = top_k*3）。这里 top_k=2 →
             pool=6，给 6 个干扰项，目标 chunk 的向量名次是第 7，被挤出候选池。
             若语料少于 pool，向量通道会把全部 chunk 顺带捞进来，"漏召回"
             根本不发生 —— 实测确认过这种情况用例照样绿（假绿）。
          ② 词法权重必须高于向量权重。目标 chunk 只被 BM25 一路召回，
             RRF 分 = w_bm25/(k+1)；干扰项被向量召回，分 = w_vector/(k+1)。
             默认 w_vector=0.7 > w_bm25=0.3 时目标必然垫底，
             这不是 bug，正是 RRF 的语义（单路命中压不过另一路高名次）。

        实测确认：把词法通道限制回向量候选池（模拟旧实现），本用例会变红。
        """
        _stub_embeddings(monkeypatch, mapping={"查询": QUERY_VEC})

        with app.app_context():
            corpus = [
                # 6 个干扰项：向量与 query 完全同向，但文本不含关键词
                (f"第{i}段与向量高度相似但毫无关键词的内容", QUERY_VEC)
                for i in range(6)
            ]
            # 目标项：向量正交（相似度 0），但文本精确含罕见关键词
            corpus.append(("报错码 ERR_99117 的处理方式", _onehot(1)))
            _add_corpus(db, test_user.id, corpus)

            app.config["RAG_HYBRID_ENABLED"] = True
            app.config["RAG_TOP_K"] = 2
            app.config["RAG_VECTOR_WEIGHT"] = 0.3
            app.config["RAG_BM25_WEIGHT"] = 0.7

            # 前置校验：确认向量通道确实漏掉了目标 chunk。
            # 少了这一步，"融合后能召回"就无法归因到词法通道 ——
            # 可能只是向量通道恰好也捞到了（即本用例白测）。
            vector_only = rag_service._vector_search(
                "ERR_99117", test_user.id, limit=6)
            assert not any("ERR_99117" in p["content"] for _k, p, _s in vector_only), (
                "向量候选池里已含目标 chunk，本用例无法证明 BM25 的独立召回能力"
            )

            results = rag_service._hybrid_search(
                "ERR_99117", top_k=2, user_id=test_user.id)

        contents = " ".join(r["content"] for r in results)
        assert "ERR_99117" in contents, (
            f"词法通道没能独立召回关键词命中的 chunk，实际返回 {contents!r}"
        )
        hit = next(r for r in results if "ERR_99117" in r["content"])
        assert hit["bm25_rank"] is not None, "BM25 名次缺失"
        assert hit["bm25_score"] > 0
        assert hit["vector_rank"] is None, (
            "该 chunk 不该出现在向量候选池内（否则本用例前提不成立）"
        )
        assert hit["vector_score"] is None

    def test_bm25_hits_are_ordered_by_relevance(
        self, app, db, test_user, monkeypatch
    ):
        """词法召回的排序：命中更多查询词的 chunk 应排在前面"""
        _stub_embeddings(monkeypatch, mapping={"q": QUERY_VEC})

        with app.app_context():
            _add_corpus(db, test_user.id, [
                ("只提到数据库", _onehot(1)),
                ("数据库连接池配置参数详解", _onehot(2)),
                ("完全无关的天气内容", _onehot(3)),
            ])

            hits = rag_service._bm25_search(
                "数据库连接池", test_user.id, limit=10, max_chunks=1000,
            )

        assert hits, "词法通道没有任何召回"
        contents = [h[1]["content"] for h in hits]
        assert contents[0] == "数据库连接池配置参数详解", (
            f"命中更多查询词的 chunk 没有排第一，实际 {contents}"
        )
        assert "完全无关的天气内容" not in contents, "不相关的 chunk 不该被召回"

    def test_repeated_query_token_not_double_counted(
        self, app, db, test_user, monkeypatch
    ):
        """query 里重复出现的词只应贡献一次（原实现会拿双倍分）"""
        _stub_embeddings(monkeypatch)

        with app.app_context():
            _add_corpus(db, test_user.id, [
                ("数据库配置", _onehot(1)),
                ("其他内容", _onehot(2)),
            ])

            single = rag_service._bm25_search(
                "数据库", test_user.id, limit=5, max_chunks=1000)
            doubled = rag_service._bm25_search(
                "数据库 数据库", test_user.id, limit=5, max_chunks=1000)

        assert single and doubled
        assert doubled[0][2] == pytest.approx(single[0][2]), (
            f"重复 query 词被重复计分：{single[0][2]} vs {doubled[0][2]}"
        )

    def test_two_ranks_align_on_same_chunk(
        self, app, db, test_user, monkeypatch
    ):
        """两路召回同一个 chunk 时，RRF 必须把它们合并成一条（而非两条重复结果）"""
        _stub_embeddings(monkeypatch, mapping={"部署流程": QUERY_VEC})

        with app.app_context():
            _add_corpus(db, test_user.id, [
                ("部署流程说明文档", QUERY_VEC),          # 向量 + 词法都命中
                ("毫无关系的内容", _onehot(5)),
            ])

            results = rag_service._hybrid_search(
                "部署流程", top_k=4, user_id=test_user.id)

        keys = [(r["document_id"], r["chunk_index"]) for r in results]
        assert len(keys) == len(set(keys)), f"融合后出现重复 chunk: {keys}"

        both = next(r for r in results if r["content"] == "部署流程说明文档")
        assert both["vector_rank"] is not None and both["bm25_rank"] is not None
        assert both["vector_score"] is not None and both["bm25_score"] is not None


# ------------------------------------------------------------------
# 3. 降级路径
# ------------------------------------------------------------------

class TestDegradation:
    def test_embedding_down_falls_back_to_bm25(
        self, app, db, test_user, monkeypatch
    ):
        """embedding 全挂 → 仍应返回词法召回结果，而不是整个检索失效。

        原实现在 embedding 失败时直接 `return []`，知识库整体不可用。
        Ollama 未启动/冷启动是本地部署的常态，这条路必须能降级。
        """
        _stub_embeddings(monkeypatch, fail=True)
        _no_retry_sleep(monkeypatch)

        with app.app_context():
            # embedding 失败时向量通道会提前 return，不会对这些向量算 cosine；
            # 仍用合法单位向量而非零向量，避免后人调整该用例时踩 NaN。
            _add_corpus(db, test_user.id, [
                ("数据库连接池配置", _onehot(1)),
                ("无关内容", _onehot(2)),
            ])
            app.config["RAG_HYBRID_ENABLED"] = True

            results = rag_service._hybrid_search(
                "数据库连接池", top_k=4, user_id=test_user.id)

        assert results, "embedding 挂掉后整个检索返回空 —— 未降级到 BM25"
        assert "数据库" in results[0]["content"]
        for r in results:
            assert r["vector_score"] is None, "向量通道失败时不应有向量分"
            assert r["vector_rank"] is None

    def test_embedding_retry_happens_before_giving_up(
        self, app, db, test_user, monkeypatch
    ):
        """失败时确实重试（而不是第一次失败就放弃）"""
        calls = []
        _stub_embeddings(monkeypatch, fail=True, calls=calls)
        _no_retry_sleep(monkeypatch)

        with app.app_context():
            rag_service._vector_search("任意查询", test_user.id, limit=5)

        assert len(calls) == 3, f"期望 1 次 + 2 次重试 = 3 次，实际 {len(calls)}"

    def test_oversized_corpus_skips_bm25(
        self, app, db, test_user, monkeypatch
    ):
        """语料超过 RAG_BM25_MAX_CHUNKS → 跳过词法通道，退化为纯向量。

        真正的约束不是内存而是 eventlet：建索引是纯 CPU 密集，
        greenlet 没有让出点，语料过大会饿死 hub、卡住全进程 WebSocket。
        """
        _stub_embeddings(monkeypatch, mapping={"数据库": QUERY_VEC})

        with app.app_context():
            _add_corpus(db, test_user.id, [
                ("数据库配置", QUERY_VEC),
                ("数据库备份", QUERY_VEC),
            ])
            app.config["RAG_BM25_MAX_CHUNKS"] = 1     # 语料 2 > 上限 1

            hits = rag_service._bm25_search(
                "数据库", test_user.id, limit=10, max_chunks=1)
            assert hits == [], "语料超限后仍建了 BM25 索引"

            app.config["RAG_HYBRID_ENABLED"] = True
            results = rag_service._hybrid_search(
                "数据库", top_k=4, user_id=test_user.id)

        assert results, "降级后连向量结果也没了"
        for r in results:
            assert r["bm25_score"] is None, "语料超限后不应有 BM25 分数"
            assert r["vector_score"] is not None

    def test_max_chunks_zero_means_unlimited(
        self, app, db, test_user, monkeypatch
    ):
        """RAG_BM25_MAX_CHUNKS=0 是「不限制」，不是「禁用词法通道」。

        这个语义搞反会静默关掉整个 BM25，且没有任何报错。
        """
        _stub_embeddings(monkeypatch)

        with app.app_context():
            _add_corpus(db, test_user.id, [("数据库配置", _onehot(1))])

            hits = rag_service._bm25_search(
                "数据库", test_user.id, limit=10, max_chunks=0)

        assert hits, "max_chunks=0 被误当成禁用词法通道"

    def test_hybrid_disabled_returns_pure_vector_with_cosine_score(
        self, app, db, test_user, monkeypatch
    ):
        """RAG_HYBRID_ENABLED=false → 纯向量，且 score 保持 cosine 语义（0~1）。

        ⚠️ 绝不能在这里返回 RRF 分数：RRF 量纲是 Σw/(k+rank)，
        数量级 1e-2 上下，被当成"相似度百分比"读会完全误解。
        """
        _stub_embeddings(monkeypatch, mapping={"数据库": QUERY_VEC})

        with app.app_context():
            _add_corpus(db, test_user.id, [
                ("数据库配置", QUERY_VEC),      # 与 query 完全同向 → 相似度 1.0
                ("其他内容", _onehot(9)),
            ])
            app.config["RAG_HYBRID_ENABLED"] = False

            results = rag_service._hybrid_search(
                "数据库", top_k=4, user_id=test_user.id)

        assert results
        top = results[0]
        assert top["score"] == pytest.approx(1.0, abs=1e-6), (
            f"纯向量模式的 score 不是余弦相似度: {top['score']}"
        )
        assert top["bm25_score"] is None and top["bm25_rank"] is None
        assert top["vector_rank"] == 1

    def test_empty_corpus_returns_empty(self, app, db, test_user, monkeypatch):
        """没有任何文档时两路都空 → 返回空列表，不报错"""
        _stub_embeddings(monkeypatch, mapping={"任意": QUERY_VEC})

        with app.app_context():
            assert rag_service._hybrid_search(
                "任意查询", top_k=4, user_id=test_user.id) == []


# ------------------------------------------------------------------
# 4. 用户隔离（双路都必须隔离，与 test_rag_user_isolation.py 互补）
# ------------------------------------------------------------------

class TestDualChannelIsolation:
    """⚠️ 引入 BM25 独立召回后多了一条数据出口，必须单独验证隔离。

    原有的 user_id 过滤只覆盖向量 SQL；BM25 索引是**按 user_id 缓存的
    内存结构**，语料来自一次独立的全表查询。若这里漏了过滤，
    就等于开了第二条跨用户泄露通道 —— 而且它绕过 pgvector，
    原有测试完全测不到。
    """

    def test_bm25_index_cache_is_per_user(
        self, app, db, test_user, second_user, monkeypatch
    ):
        """两个用户的 BM25 索引必须各自独立，不能共用一份语料"""
        _stub_embeddings(monkeypatch)

        with app.app_context():
            _add_corpus(db, test_user.id, [("甲的机密文件内容", _onehot(1))])
            _add_corpus(db, second_user.id, [("乙的机密文件内容", _onehot(2))])

            hits_a = rag_service._bm25_search(
                "机密文件", test_user.id, limit=10, max_chunks=1000)
            hits_b = rag_service._bm25_search(
                "机密文件", second_user.id, limit=10, max_chunks=1000)

        texts_a = [h[1]["content"] for h in hits_a]
        texts_b = [h[1]["content"] for h in hits_b]

        assert texts_a and "甲" in texts_a[0]
        assert texts_b and "乙" in texts_b[0]
        assert not any("乙" in t for t in texts_a), f"A 的词法召回混入了 B 的内容: {texts_a}"
        assert not any("甲" in t for t in texts_b), f"B 的词法召回混入了 A 的内容: {texts_b}"

    def test_hybrid_search_never_returns_others_chunks(
        self, app, db, test_user, second_user, monkeypatch
    ):
        """端到端：融合后的结果里不能出现他人 chunk"""
        _stub_embeddings(monkeypatch, mapping={"机密": QUERY_VEC})

        with app.app_context():
            _add_corpus(db, test_user.id, [("我的机密资料", QUERY_VEC)])
            _add_corpus(db, second_user.id, [("他的机密资料", QUERY_VEC)])

            mine = rag_service._hybrid_search("机密", top_k=10, user_id=test_user.id)
            theirs = rag_service._hybrid_search("机密", top_k=10, user_id=second_user.id)

        assert [r["content"] for r in mine] == ["我的机密资料"]
        assert [r["content"] for r in theirs] == ["他的机密资料"]

    def test_bm25_without_user_id_returns_empty(self, app, db, test_user, monkeypatch):
        """BM25 通道自身也要 fail-closed（不能只靠上层入口拦）"""
        _stub_embeddings(monkeypatch)

        with app.app_context():
            _add_corpus(db, test_user.id, [("机密资料", _onehot(1))])

            assert rag_service._bm25_search(
                "机密", None, limit=10, max_chunks=1000) == []

    def test_vector_search_without_user_id_returns_empty(
        self, app, db, test_user, monkeypatch
    ):
        """向量通道：user_id 过滤必须无条件（fail-open 回归防护）"""
        _stub_embeddings(monkeypatch, mapping={"机密": QUERY_VEC})

        with app.app_context():
            _add_corpus(db, test_user.id, [("机密资料", QUERY_VEC)])

            assert rag_service._vector_search("机密", None, limit=10) == []


# ------------------------------------------------------------------
# 5. 结果契约（调用方依赖的字段）
# ------------------------------------------------------------------

class TestResultContract:
    def test_result_has_all_documented_fields(
        self, app, db, test_user, monkeypatch
    ):
        """字段契约：调用方（tool_service._exec_knowledge_search、routes/rag.py）
        依赖 content / document_id / filename / chunk_index；
        调试与前端依赖 score / *_score / *_rank。缺字段会静默产出空引用。
        """
        _stub_embeddings(monkeypatch, mapping={"数据库": QUERY_VEC})

        with app.app_context():
            _add_corpus(db, test_user.id, [("数据库配置", QUERY_VEC)])
            results = rag_service._hybrid_search(
                "数据库", top_k=4, user_id=test_user.id)

        assert results
        required = {
            "content", "document_id", "filename", "chunk_index",
            "score", "vector_score", "bm25_score", "vector_rank", "bm25_rank",
        }
        missing = required - set(results[0].keys())
        assert not missing, f"结果缺少字段: {missing}"
        assert results[0]["filename"] == "corpus.md"

    def test_results_sorted_by_fused_score_desc(
        self, app, db, test_user, monkeypatch
    ):
        """输出必须按融合分降序（search() 依赖这一点做 max-merge）"""
        _stub_embeddings(monkeypatch, mapping={"数据库配置备份": QUERY_VEC})

        with app.app_context():
            _add_corpus(db, test_user.id, [
                ("数据库配置备份策略", QUERY_VEC),
                ("数据库日常维护", _onehot(1)),
                ("数据库连接池参数", _onehot(2)),
                ("完全无关的内容", _onehot(3)),
            ])
            results = rag_service._hybrid_search(
                "数据库配置备份", top_k=4, user_id=test_user.id)

        scores = [r["score"] for r in results]
        assert scores == sorted(scores, reverse=True), f"结果未按融合分降序: {scores}"

    def test_top_k_is_respected(self, app, db, test_user, monkeypatch):
        """返回条数不超过 top_k"""
        _stub_embeddings(monkeypatch, mapping={"数据库": QUERY_VEC})

        with app.app_context():
            _add_corpus(db, test_user.id, [
                (f"数据库内容{i}", QUERY_VEC if i % 2 == 0 else _onehot(i + 1))
                for i in range(10)
            ])
            results = rag_service._hybrid_search(
                "数据库", top_k=3, user_id=test_user.id)

        assert len(results) <= 3, f"top_k=3 却返回 {len(results)} 条"

    def test_deterministic_ordering(self, app, db, test_user, monkeypatch):
        """同一 query 两次检索顺序必须一致（tie-break 生效）。

        分数相同的 chunk 若顺序随机，会让「命中缓存 vs 未命中缓存」的结果
        不一致，测试也会随机失败。
        """
        _stub_embeddings(monkeypatch, mapping={"数据库": QUERY_VEC})

        with app.app_context():
            _add_corpus(db, test_user.id, [
                ("数据库配置", QUERY_VEC),
                ("数据库备份", QUERY_VEC),
                ("数据库监控", QUERY_VEC),
            ])
            first = rag_service._hybrid_search("数据库", top_k=3, user_id=test_user.id)
            rag_service.invalidate_bm25_cache(test_user.id)
            second = rag_service._hybrid_search("数据库", top_k=3, user_id=test_user.id)

        assert [r["content"] for r in first] == [r["content"] for r in second], (
            "同一 query 两次检索顺序不一致 —— tie-break 缺失"
        )
