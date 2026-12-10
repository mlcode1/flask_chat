"""
RAG 服务：解析、分块、嵌入、存储、混合检索（向量 + BM25 双路独立召回，RRF 融合）、查询改写
"""
import io
import re
import math
import json
import time
import logging
import threading
from collections import defaultdict, OrderedDict
from openai import OpenAI
from flask import current_app
from langsmith import traceable
from sqlalchemy import func
from app.extensions import db
from app.models import Document, DocumentChunk
from app.services import cache_service as cache_service_module

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {"txt", "md", "pdf", "docx"}


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def parse_file(file_storage):
    filename = file_storage.filename
    ext = filename.rsplit(".", 1)[1].lower()

    if ext == "txt" or ext == "md":
        return file_storage.read().decode("utf-8")

    if ext == "pdf":
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(file_storage.read()))
        pages = []
        for page in reader.pages:
            text = page.extract_text()
            if text:
                pages.append(text)
        return "\n\n".join(pages)

    if ext == "docx":
        from docx import Document as DocxDocument
        doc = DocxDocument(io.BytesIO(file_storage.read()))
        return "\n\n".join(p.text for p in doc.paragraphs if p.text.strip())

    raise ValueError(f"不支持的文件类型: {ext}")


def chunk_text(text, chunk_size=None, overlap=None):
    if chunk_size is None:
        chunk_size = current_app.config["CHUNK_SIZE"]
    if overlap is None:
        overlap = current_app.config["CHUNK_OVERLAP"]

    text = text.strip()
    if not text:
        return []

    chunks = []
    start = 0
    while start < len(text):
        end = start + chunk_size
        if end >= len(text):
            chunks.append(text[start:])
            break
        chunk = text[start:end]
        last_sep = -1
        for sep in ["\n\n", "\n", "。", ".", "！", "!", "？", "?", "；", ";", " ", ""]:
            idx = chunk.rfind(sep)
            if idx > chunk_size // 3:
                last_sep = idx + len(sep)
                break
        if last_sep > 0:
            chunk = chunk[:last_sep]
            end = start + last_sep
        chunks.append(chunk.strip())
        start = end - overlap if end > overlap else end

    return [c for c in chunks if c]


def get_embedding_client():
    return OpenAI(
        api_key=current_app.config.get("EMBEDDING_API_KEY", "ollama"),
        base_url=current_app.config["EMBEDDING_BASE_URL"],
    )


def get_embeddings(texts):
    if not texts:
        return []
    client = get_embedding_client()
    model = current_app.config["EMBEDDING_MODEL"]
    response = client.embeddings.create(model=model, input=texts)
    return [item.embedding for item in response.data]


# ============================================================
# BM25 词法检索（独立召回通道）
# ============================================================

# ⚠️ 架构要点：BM25 必须是**独立召回**通道，不能只对向量结果重排。
# 原实现把 BM25 索引建在「向量检索已经返回的 top_k*3 条」之上，于是 BM25
# 完全没有召回能力 —— 一个向量没召回、但关键词精确命中的 chunk
# （典型：错误码、函数名、配置项、专有名词、罕见缩写）永远进不了候选池，
# 后面的"融合"只是给向量的排序做了次微调。而这类精确匹配查询恰恰是
# 词法检索的主场，也是 RRF 能带来收益的前提。
# 现在两路各自独立取候选，再用 RRF 按**排名**融合。

_BM25_K1 = 1.5
_BM25_B = 0.75

# 按 user_id 缓存的 BM25 索引：{user_id: (fingerprint, index)}
# ⚠️ 缓存键必须含 user_id —— 索引语料是「该用户的全部 chunk」，
# 全局共用一份会让用户之间的词法召回互相串台（与 RAG 响应缓存同一坑）。
_bm25_cache = OrderedDict()
_bm25_lock = threading.Lock()

# 缓存多少个用户的索引。用 LRU 而不是无界 dict：
# 索引常驻内存，多用户部署下不设上限等于慢性内存泄漏。
_BM25_CACHE_MAX_USERS = 64


def _tokenize(text):
    """简单的中英文分词"""
    if not text:
        return []
    # 中文：按字切分；英文/数字：按词切分
    tokens = re.findall(r'[\u4e00-\u9fff]|[a-zA-Z0-9]+', text.lower())
    return tokens


def _corpus_fingerprint(user_id):
    """该用户语料的失效指纹：(chunk 总数, 最大 chunk id, 最新文档 created_at)。

    用一次聚合查询代替「把全部 (document_id, chunk_index) 拉回内存排序比对」——
    原实现每次检索都构造一个大 tuple 做相等比较，语料一大就是纯浪费
    （O(n log n) 排序 + O(n) 比较，每次查询都付一遍）。

    三个分量缺一不可，各自补一个盲区：
      - count            → 净增删文档
      - max(chunk id)    → 序列单调递增，「同秒内删旧文档+建新文档且 chunk 数相同」
                           只有它能察觉（count 与 created_at 都会撞车）
      - max(created_at)  → 文档新增的时间线变化

    Returns:
        指纹元组；查询失败或 user_id 为空时返回 None（调用方按"无索引"处理）
    """
    if user_id is None:
        return None
    try:
        row = db.session.query(
            func.count(DocumentChunk.id),
            func.max(DocumentChunk.id),
            func.max(Document.created_at),
        ).join(
            Document, DocumentChunk.document_id == Document.id
        ).filter(
            Document.user_id == user_id
        ).one()
        count = int(row[0] or 0)
        max_id = int(row[1] or 0)
        latest = row[2]
        return (count, max_id, int(latest.timestamp()) if latest else 0)
    except Exception as e:
        logger.warning("读取 BM25 语料指纹失败: %s", e)
        try:
            db.session.rollback()
        except Exception:
            pass
        return None


def invalidate_bm25_cache(user_id=None):
    """显式失效 BM25 索引缓存。

    常规路径不需要调用 —— `_load_bm25_index` 每次都会用 `_corpus_fingerprint`
    自愈式校验。本函数用于两类必须立刻生效的场景：
      ① 测试：用例间复用同一 user_id 且语料内容不同，指纹有理论上的撞车窗口，
         显式清空才能保证断言确定性；
      ② 运维：怀疑索引与库不一致时的兜底重置。

    Args:
        user_id: 指定用户；None 表示清空全部用户
    """
    with _bm25_lock:
        if user_id is None:
            _bm25_cache.clear()
        else:
            _bm25_cache.pop(user_id, None)


def _build_bm25_index(rows):
    """构建 BM25 倒排索引。

    Args:
        rows: [(chunk_id, document_id, chunk_index, filename, content), ...]

    倒排表存 (行下标, 词频)，查询时只遍历命中词的 posting ——
    原实现对每个候选文档都重新全量分词再算 TF（O(候选数 × 文档长度)），
    等于把"索引"退化成了线性扫描，缓存了个寂寞。
    """
    n = len(rows)
    if n == 0:
        return None

    postings = defaultdict(list)   # token -> [(row_idx, tf), ...]
    doc_lens = [0] * n
    total_len = 0

    for i, row in enumerate(rows):
        tf_map = defaultdict(int)
        for tok in _tokenize(row[4]):
            tf_map[tok] += 1
        doc_len = sum(tf_map.values())
        doc_lens[i] = doc_len
        total_len += doc_len
        for tok, tf in tf_map.items():
            postings[tok].append((i, tf))

    return {
        "k1": _BM25_K1,
        "b": _BM25_B,
        "n": n,
        "avg_dl": total_len / n,
        "postings": dict(postings),
        "doc_lens": doc_lens,
        "rows": rows,
    }


def _load_bm25_index(user_id, max_chunks):
    """取该用户的 BM25 索引（带缓存 + 语料规模上限）。

    Returns:
        index，无可用语料或语料超限时返回 None
    """
    fingerprint = _corpus_fingerprint(user_id)
    if fingerprint is None:
        return None
    if fingerprint[0] == 0:
        return None

    if max_chunks and fingerprint[0] > max_chunks:
        # ⚠️ 语料过大时不建全量索引。真正的约束不是内存而是 eventlet：
        # monkey_patch 后执行体是 greenlet，只在遇到 IO 让出点时切换，
        # 全量分词是纯 CPU 密集、没有任何让出点 —— 会把 hub 饿死，
        # 期间整个进程的 WebSocket 全部卡住。这与 docs/DESIGN.md 第 3.1 节
        # 「greenlet 只在遇到 IO 让出点时切换」列出的"超时/中断失效"是同一个坑。
        # 此时降级为纯向量召回，而不是拖垮整个服务。
        logger.warning(
            "BM25 语料 %d chunks 超过 RAG_BM25_MAX_CHUNKS=%s，本次跳过词法召回（仅用向量）",
            fingerprint[0], max_chunks,
        )
        return None

    cached = _bm25_cache.get(user_id)
    if cached is not None and cached[0] == fingerprint:
        _bm25_cache.move_to_end(user_id)
        return cached[1]

    # IO 放在锁外：持锁查库会让其他 greenlet 排队等一次完整的数据库往返
    rows = [
        tuple(r) for r in db.session.query(
            DocumentChunk.id,
            DocumentChunk.document_id,
            DocumentChunk.chunk_index,
            Document.filename,
            DocumentChunk.content,
        ).join(
            Document, DocumentChunk.document_id == Document.id
        ).filter(
            Document.user_id == user_id
        ).all()
    ]

    with _bm25_lock:
        # double-check：等锁期间可能已被别的 greenlet 建好
        cached = _bm25_cache.get(user_id)
        if cached is not None and cached[0] == fingerprint:
            _bm25_cache.move_to_end(user_id)
            return cached[1]

        index = _build_bm25_index(rows)
        _bm25_cache[user_id] = (fingerprint, index)
        _bm25_cache.move_to_end(user_id)
        while len(_bm25_cache) > _BM25_CACHE_MAX_USERS:
            _bm25_cache.popitem(last=False)

    return index


def _bm25_search(query, user_id, limit, max_chunks):
    """词法召回（独立通道）。

    Returns:
        [(key, payload, bm25_score), ...]，按分数降序，最多 limit 条。
        key = (document_id, chunk_index)，与向量通道一致，供 RRF 对齐同一 chunk。

    ⚠️ user_id 为 None 时 fail-closed。不能依赖下游 SQL 兜底 ——
    `Document.user_id == None` 会被 SQLAlchemy 翻译成 `IS NULL`，
    那恰好会捞出 user_id 为 NULL 的历史遗留孤儿文档。
    """
    if user_id is None:
        logger.warning("拒绝无归属的词法检索：user_id 为空")
        return []

    query_tokens = _tokenize(query)
    if not query_tokens:
        return []

    index = _load_bm25_index(user_id, max_chunks)
    if not index:
        return []

    k1, b, n, avg_dl = index["k1"], index["b"], index["n"], index["avg_dl"]
    doc_lens = index["doc_lens"]
    postings = index["postings"]

    scores = defaultdict(float)
    # set() 去重：query 里重复出现的词只应贡献一次。
    # 原实现直接遍历 query_tokens，"数据库 数据库" 会拿到双倍分。
    for tok in set(query_tokens):
        plist = postings.get(tok)
        if not plist:
            continue
        df = len(plist)
        idf = math.log((n - df + 0.5) / (df + 0.5) + 1)
        for row_idx, tf in plist:
            denom = tf + k1 * (1 - b + b * doc_lens[row_idx] / max(avg_dl, 1.0))
            scores[row_idx] += idf * (tf * (k1 + 1)) / denom

    if not scores:
        return []

    rows = index["rows"]
    # tie-break 用行下标：分数相同的 chunk 顺序必须确定，
    # 否则同一 query 两次检索可能返回不同顺序，测试断言会随机失败。
    ranked = sorted(
        scores.items(), key=lambda kv: (-kv[1], kv[0])
    )[:limit]
    return [
        (
            (rows[i][1], rows[i][2]),
            {
                "content": rows[i][4],
                "document_id": rows[i][1],
                "filename": rows[i][3],
                "chunk_index": rows[i][2],
            },
            score,
        )
        for i, score in ranked
    ]


# ============================================================
# 向量召回 + RRF 融合
# ============================================================

def _vector_search(query, user_id, limit):
    """向量召回（独立通道，含 embedding 重试）。

    Returns:
        [(key, payload, similarity), ...]，按相似度降序，最多 limit 条。
        embedding 彻底失败时返回 []。

    ⚠️ 失败时返回空列表而不是抛异常/让整个检索返回空：双路架构下一路挂掉
    不该让知识库整体不可用（Ollama 未启动或冷启动是常态），调用方会
    自动退化为纯 BM25 词法召回。原实现是 `return []` 直接放弃整个查询。

    ⚠️ user_id 为 None 时 fail-closed，理由同 `_bm25_search`：
    `== None` 会被翻译成 `IS NULL`，正好捞出历史遗留的孤儿文档。
    """
    if user_id is None:
        logger.warning("拒绝无归属的向量召回：user_id 为空")
        return []

    query_embedding = None
    max_retries = 2
    for attempt in range(max_retries + 1):
        try:
            query_embedding = get_embeddings([query])[0]
            break
        except Exception as e:
            if attempt < max_retries:
                logger.warning(f"Embedding 请求失败 (尝试 {attempt + 1}/{max_retries + 1}): {e}")
                time.sleep(1)
            else:
                logger.error(f"Embedding 请求最终失败，本次降级为纯 BM25 词法召回: {e}")
                return []

    # ⚠️ filter(Document.user_id == user_id) 必须无条件。
    # 原写法是 `if user_id is not None: filter(...)`，即 user_id 为 None 时
    # **不加任何过滤**，等于跨全部用户的文档做向量检索（fail-open）。
    # user_id 的非空校验在 _hybrid_search 入口，这里是最后一道防线。
    distance = DocumentChunk.embedding.cosine_distance(query_embedding)
    rows = (
        db.session.query(DocumentChunk, Document.filename, distance.label("distance"))
        .join(Document, DocumentChunk.document_id == Document.id)
        .filter(Document.user_id == user_id)
        .order_by(distance)
        .limit(limit)
        .all()
    )

    return [
        (
            (chunk.document_id, chunk.chunk_index),
            {
                "content": chunk.content,
                "document_id": chunk.document_id,
                "filename": filename,
                "chunk_index": chunk.chunk_index,
            },
            # cosine distance → similarity
            max(0.0, 1.0 - float(dist)),
        )
        for chunk, filename, dist in rows
    ]


def _rrf_fuse(rank_lists, weights, rrf_k):
    """Reciprocal Rank Fusion（加权版）。

        score(d) = Σ_i  w_i / (rrf_k + rank_i(d))

    RRF 只吃**排名**不吃原始分数，这正是它相对「归一化后加权求和」的价值：
    cosine similarity（0~1、分布密集）与 BM25（无上界、长尾）量纲根本不可比。
    原实现用 min-max 归一化硬凑，而 min-max 对离群值极其敏感 ——
    一个超高分 chunk 会把其余全部压到接近 0，配置的权重形同虚设；
    两路都只有一个候选时 range=0，还得靠兜底常量硬撑。
    RRF 用名次代替分值，天然免疫量纲与离群值问题。

    rrf_k 是平滑常数（Cormack 原论文的经典取值 60）：k 越大，头部名次的
    优势越被削弱，两路分歧时更"民主"；k 越小越接近赢者通吃。

    Args:
        rank_lists: 每个元素是一路**已按相关性降序**的 [(key, payload, score), ...]
        weights:    与 rank_lists 等长
        rrf_k:      平滑常数

    Returns:
        {key: {"rrf": float, "ranks": [int|None], "scores": [float|None], "payload": dict}}
        ranks[i] / scores[i] 为 None 表示该 chunk 未被第 i 路召回。
    """
    n_lists = len(rank_lists)
    fused = {}
    for list_idx, ranked in enumerate(rank_lists):
        weight = weights[list_idx]
        for rank, (key, payload, score) in enumerate(ranked, start=1):
            entry = fused.get(key)
            if entry is None:
                entry = fused[key] = {
                    "rrf": 0.0,
                    "ranks": [None] * n_lists,
                    "scores": [None] * n_lists,
                    # 各路对同一 chunk 的 payload 等价，保留首次写入的即可
                    "payload": payload,
                }
            entry["rrf"] += weight / (rrf_k + rank)
            entry["ranks"][list_idx] = rank
            entry["scores"][list_idx] = score
    return fused


def _hybrid_search(query, top_k=None, user_id=None):
    """混合检索：向量 + BM25 双路独立召回，RRF 融合。

    Returns:
        list[dict]，每项含 content / document_id / filename / chunk_index /
        score（RRF 融合分）/ vector_score / bm25_score / vector_rank / bm25_rank。
        未命中某一路时对应的 *_score / *_rank 为 None。
    """
    # ⚠️ 放在最前面：user_id 缺失时 fail-closed 直接返回，
    # 既避免跨用户数据泄露，也避免为注定失败的请求白跑一次 embedding
    # （embedding 是外部调用，Ollama 冷启动时还要重试最多 2 次）。
    # user_id 为 None 的路径真实存在：/api/documents/search 未登录、
    # WebSocket 匿名连接（handle_connect 允许匿名，_connected_users.get(sid)
    # 返回 None）。与 code_index_service.list_indexed_repos 的处理保持一致。
    if user_id is None:
        logger.warning("拒绝无归属的向量检索：user_id 为空（可能导致跨用户数据泄露）")
        return []

    if top_k is None:
        top_k = current_app.config["RAG_TOP_K"]

    hybrid_enabled = current_app.config.get("RAG_HYBRID_ENABLED", True)
    rrf_k = max(1, int(current_app.config.get("RAG_RRF_K", 60)))
    vector_weight = float(current_app.config.get("RAG_VECTOR_WEIGHT", 0.7))
    bm25_weight = float(current_app.config.get("RAG_BM25_WEIGHT", 0.3))
    bm25_max_chunks = int(current_app.config.get("RAG_BM25_MAX_CHUNKS", 20000))

    # 确保数据库会话干净（WebSocket 线程中可能有残留事务）
    try:
        db.session.rollback()
    except Exception:
        pass

    # 候选池取 top_k*3：RRF 的收益恰恰来自「一路排得靠后、另一路排得靠前」
    # 的 chunk 被捞回来，池子只取 top_k 就没有翻盘空间了。
    pool = max(top_k * 3, 1)

    vector_hits = _vector_search(query, user_id, pool)

    if not hybrid_enabled:
        # 纯向量：score 保持 cosine similarity 语义（0~1）。
        # 这里绝不能返回 RRF 分数 —— 那个量纲是 Σw/(k+rank)，
        # 数量级在 1e-2 上下，按"相似度"读会完全误解。
        return [
            dict(payload, score=score, vector_score=score,
                 bm25_score=None, vector_rank=rank, bm25_rank=None)
            for rank, (_key, payload, score) in enumerate(vector_hits[:top_k], start=1)
        ]

    bm25_hits = _bm25_search(query, user_id, pool, bm25_max_chunks)

    if not vector_hits and not bm25_hits:
        return []

    fused = _rrf_fuse(
        [vector_hits, bm25_hits], [vector_weight, bm25_weight], rrf_k
    )
    # tie-break 用 key（document_id, chunk_index）：RRF 分数相同时顺序必须确定，
    # 否则同一 query 两次调用可能给出不同排序，既有测试不稳定，
    # 也让「命中缓存 vs 未命中缓存」的结果不一致。
    ordered = sorted(
        fused.items(), key=lambda kv: (-kv[1]["rrf"], kv[0])
    )[:top_k]

    return [
        dict(
            entry["payload"],
            score=entry["rrf"],
            vector_score=entry["scores"][0],
            bm25_score=entry["scores"][1],
            vector_rank=entry["ranks"][0],
            bm25_rank=entry["ranks"][1],
        )
        for _key, entry in ordered
    ]


# ============================================================
# 查询改写
# ============================================================

def _rewrite_query(query):
    """使用 LLM 改写查询，生成多个检索变体以提升召回率"""
    if not current_app.config.get("RAG_QUERY_REWRITE_ENABLED", False):
        return [query]

    try:
        from app.services.ai_service import AIService
        ai = AIService()
        
        # 生成 3 个查询变体（包括原始查询）
        prompt = f"""请将以下用户问题改写为 3 个不同的搜索查询，用于在知识库中检索相关内容。
要求：
1. 保留核心意图
2. 每个查询使用不同的关键词和表达方式
3. 可以扩展相关概念
4. 每行一个查询

原始问题：{query}

搜索查询："""
        
        rewritten = ai.sync_complete(prompt)
        if not rewritten:
            return [query]
        
        # 解析多行结果
        queries = [line.strip() for line in rewritten.strip().split('\n') if line.strip()]
        
        # 确保原始查询在列表中
        if query not in queries:
            queries.insert(0, query)
        
        # 限制最多 3 个查询
        return queries[:3]
        
    except Exception as e:
        logger.warning("查询改写失败: %s", e)
        return [query]


def _rerank_results(query, results, top_k=None):
    """使用 LLM 对检索结果进行重排序"""
    if top_k is None:
        top_k = current_app.config["RAG_TOP_K"]
    
    if not current_app.config.get("RAG_RERANK_ENABLED", False):
        return results[:top_k]
    
    if len(results) <= top_k:
        return results
    
    try:
        from app.services.ai_service import AIService
        ai = AIService()
        
        # 构建候选列表
        candidates = []
        for i, r in enumerate(results[:top_k * 3], 1):
            preview = r['content'][:100] + '...' if len(r['content']) > 100 else r['content']
            candidates.append(f"[{i}] {preview}")
        
        prompt = f"""根据以下用户问题，对检索结果按相关性重新排序。
只返回排序后的编号列表（如：3,1,4,2），不要解释。

用户问题：{query}

检索结果：
{chr(10).join(candidates)}

排序后的编号（从最相关到最不相关）："""
        
        reranked = ai.sync_complete(prompt)
        if not reranked:
            return results[:top_k]
        
        # 解析排序结果
        order = [int(x.strip()) - 1 for x in reranked.replace('，', ',').split(',') if x.strip().isdigit()]
        
        # 按新顺序重排
        reranked_results = []
        for idx in order:
            if 0 <= idx < len(results):
                reranked_results.append(results[idx])
        
        # 补充未被排序的结果
        used_indices = set(order)
        for i, r in enumerate(results):
            if i not in used_indices and len(reranked_results) < top_k:
                reranked_results.append(r)
        
        return reranked_results[:top_k]
        
    except Exception as e:
        logger.warning("重排序失败: %s", e)
        return results[:top_k]


# ============================================================
# 公共接口
# ============================================================

@traceable(name="rag_process_and_store")
def process_and_store(file_storage, user_id=None):
    """处理并存储文档
    
    Args:
        file_storage: 上传的文件对象
        user_id: 文档归属者ID，必填
    
    ⚠️ fail-closed：user_id 为空时拒绝。否则会创建出**任何人都看不见的孤儿文档**
    （list_documents / search 现在都要求 user_id 非空）。抛 ValueError 与
    "文件中没有提取到有效内容" 一致，调用方 routes/rag.py 会捕获并返回 400。
    """
    if user_id is None:
        raise ValueError("无法确定文档归属用户，请先登录")

    filename = file_storage.filename
    ext = filename.rsplit(".", 1)[1].lower()
    file_size = file_storage.content_length or 0

    content = parse_file(file_storage)
    chunks = chunk_text(content)

    if not chunks:
        raise ValueError("文件中没有提取到有效内容")

    embeddings = get_embeddings(chunks)

    doc = Document(
        filename=filename,
        file_type=ext,
        file_size=file_size,
        chunk_count=len(chunks),
        user_id=user_id,
    )
    db.session.add(doc)
    db.session.flush()

    for i, (chunk, embedding) in enumerate(zip(chunks, embeddings)):
        dc = DocumentChunk(
            document_id=doc.id,
            chunk_index=i,
            content=chunk,
            embedding=embedding,
        )
        db.session.add(dc)

    db.session.commit()
    return doc


@traceable(name="rag_search")
def search(query, top_k=None, user_id=None):
    """搜索知识库（支持缓存 + 多查询 + 混合检索 + 重排序）"""
    # ⚠️ fail-closed：user_id 缺失直接返回，且必须在缓存查询【之前】。
    # 缓存查询先于 _hybrid_search 执行，若不在这里拦住，一个 user_id=None 的
    # 请求仍可能命中其他真实用户写入的缓存、拿到别人的检索结果。
    if user_id is None:
        logger.warning("拒绝无归属的知识库检索：user_id 为空")
        return []

    if top_k is None:
        top_k = current_app.config["RAG_TOP_K"]

    # ⚠️ 缓存键必须含 user_id。原来只用 f"rag_{top_k}"，不含用户维度 →
    # 两个用户搜同一 query 会命中同一条缓存（PoC 已验证：user_id=2 直接返回
    # user_id=1 的结果，_hybrid_search 根本没被调用）。
    cache_scope = f"rag_{top_k}_u{user_id}"

    # 0. 检查缓存（相同查询直接返回）
    if current_app.config.get("CACHE_ENABLED", True):
        cached = cache_service_module.cache_service.get(query, cache_scope)
        if cached is not None:
            logger.info(f"RAG cache hit: {query[:50]}")
            return cached

    # 1. 查询改写（生成多个查询变体）
    queries = _rewrite_query(query)

    # 2. 对每个查询变体执行混合检索并合并去重
    #    这里的 score 是 _hybrid_search 的 RRF 融合分（Σ w_i/(k+rank_i)），
    #    同一 user_id 与同一 RAG_RRF_K 下量纲一致，跨变体取 max 合并才有意义。
    all_results = {}
    for q in queries:
        results = _hybrid_search(q, top_k=top_k * 2, user_id=user_id)  # 多取一些用于合并
        for r in results:
            key = (r['document_id'], r['chunk_index'])
            if key not in all_results or all_results[key]['score'] < r['score']:
                all_results[key] = r

    # 3. 按分数排序
    merged_results = sorted(all_results.values(), key=lambda x: x['score'], reverse=True)

    # 4. 重排序（可选）
    final_results = _rerank_results(query, merged_results, top_k=top_k)

    # 5. 存入缓存（同 cache_scope，按用户隔离）
    if current_app.config.get("CACHE_ENABLED", True):
        cache_service_module.cache_service.set(query, final_results, cache_scope, ttl_hours=1)

    return final_results


def delete_document(doc_id, user_id=None):
    """删除文档
    
    Args:
        doc_id: 文档ID
        user_id: 文档归属者ID，必填
    
    ⚠️ fail-closed：原写法 `if user_id is not None and doc.user_id != user_id`
    在 user_id 为 None 时会**跳过归属校验直接删除**——未登录请求可删任何人的文档。
    RAG 没有"公共文档"概念（documents.user_id 为 NULL 只是历史遗留），
    因此这里要求必须有归属者，且必须匹配。
    """
    if user_id is None:
        logger.warning(f"拒绝无归属的删除请求: doc_id={doc_id}")
        return False

    doc = db.session.get(Document, doc_id)
    if not doc:
        return False
    
    # 验证文档归属（user_id 已确保非空）
    if doc.user_id != user_id:
        logger.warning(f"用户 {user_id} 试图删除不属于自己的文档 {doc_id}")
        return False
    
    db.session.delete(doc)
    db.session.commit()
    return True


def list_documents(user_id=None):
    """列出文档
    
    Args:
        user_id: 用户ID，必填
    
    Returns:
        该用户的文档列表；user_id 为空时返回空列表
    
    ⚠️ fail-closed：原写法在 user_id 为 None 时返回**全部用户**的文档。
    """
    if user_id is None:
        logger.warning("拒绝无归属的文档列表请求：user_id 为空")
        return []

    docs = Document.query.filter_by(user_id=user_id).order_by(Document.created_at.desc()).all()
    
    return [
        {
            "id": d.id,
            "filename": d.filename,
            "file_type": d.file_type,
            "file_size": d.file_size,
            "chunk_count": d.chunk_count,
            "created_at": d.created_at.isoformat(),
        }
        for d in docs
    ]
