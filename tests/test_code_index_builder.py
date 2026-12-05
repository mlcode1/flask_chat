"""代码库两层索引的构建逻辑测试

覆盖三个此前存在的缺陷：

  1. **CodeSplitter 从未生效**：`Settings.transformations` 在首次访问时就把
     `_transformations` 固化为当时的 node_parser。构建流程先设 SentenceSplitter
     （第一层摘要用）触发固化，之后恢复 CodeSplitter 只改了 `Settings.node_parser`，
     `_transformations` 不再重算 —— 第二层实际用的仍是 SentenceSplitter。

  2. **超过首批的文件整篇入库**：`insert_nodes()` 不做任何切分，
     而旧实现给后续批次传的是 Document 而非 node。
     `batch_size = max(10, len(files)//10)`，于是文件数 >10 的仓库，
     第 11 个文件起每个都变成单条向量（实测有 20022 字符的 markdown 整篇入库）。

  3. **增量索引 file_path 绝对/相对不一致**：全量模式经 SimpleDirectoryReader
     写入绝对路径，增量模式经 relative_to 写入相对路径。
     增量删除按 `metadata_->>'file_path' IN (...)` 定位旧向量，
     相对路径匹配绝对路径 → 0 行命中，旧向量永远删不掉、重复堆积。
     另外全量模式从不登记 IndexedFile，导致首次增量把所有文件误判为新增，
     且 /stats 的 total_files 恒为 0。

这些测试直接验证构建函数的行为，不依赖真实的 embedding 服务或 pgvector 表。
"""
import os
from collections import Counter
from pathlib import Path

import pytest

from app.services import code_index_builder
from app.services.code_index_builder import (
    _make_splitter,
    _relative_file_path,
    _scan_repo_files,
    _split_documents,
    _upsert_indexed_files,
    sanitize_sensitive_content,
)
from llama_index.core import Document


# 构造足够长的代码，确保能触发切分（短内容只有 1 个 node，测不出问题）
def _long_python(n_funcs=60):
    return "\n\n".join(
        f"def f{i}(alpha, beta):\n    total = alpha + beta\n    return total * {i}"
        for i in range(n_funcs)
    )


def _long_markdown(n_paras=400):
    return "\n\n".join(f"第 {i} 段说明文字，用于填充长度。" for i in range(n_paras))


class TestRelativeFilePath:
    """路径归一化：两种模式必须产出同一种格式"""

    def test_absolute_path_becomes_relative(self, temp_dir):
        abs_path = os.path.join(temp_dir, "app", "main.py")
        assert _relative_file_path(temp_dir, abs_path) == os.path.join("app", "main.py")

    def test_relative_path_stays_relative(self, temp_dir):
        # 幂等：已是相对路径时原样返回
        assert _relative_file_path(temp_dir, "app/main.py") == "app/main.py"

    def test_path_outside_repo_is_preserved(self, temp_dir):
        """不在 repo_path 下时保留原值，不抛错中断整批索引"""
        outside = "/some/other/place/x.py"
        assert _relative_file_path(temp_dir, outside) == outside

    def test_empty_path(self, temp_dir):
        assert _relative_file_path(temp_dir, "") == ""

    def test_both_modes_agree_on_format(self, temp_dir):
        """核心回归：全量（绝对）与增量（相对）归一化后必须一致"""
        os.makedirs(os.path.join(temp_dir, "pkg"), exist_ok=True)
        target = os.path.join(temp_dir, "pkg", "mod.py")
        with open(target, "w", encoding="utf-8") as f:
            f.write("print(1)\n")

        full_mode_path = target                                   # SimpleDirectoryReader 给的绝对路径
        incr_mode_path = str(Path(target).relative_to(temp_dir))  # scan_files_for_incremental 给的相对路径

        assert full_mode_path != incr_mode_path, "前置条件：两种模式原始格式确实不同"
        assert _relative_file_path(temp_dir, full_mode_path) == \
               _relative_file_path(temp_dir, incr_mode_path), \
               "归一化后两种模式必须得到同一个相对路径"


class TestSplitterSelection:
    """按扩展名选 parser；语法包缺失时降级但仍要能切分"""

    def test_python_uses_code_splitter_when_available(self):
        try:
            import tree_sitter_python  # noqa: F401
        except ImportError:
            pytest.skip("tree-sitter-python 未安装，跳过 CodeSplitter 正向用例")

        from llama_index.core.node_parser import CodeSplitter
        parser = _make_splitter(".py", 50, 5, 1500, 512, 50)
        assert isinstance(parser, CodeSplitter)

    def test_markdown_uses_sentence_splitter(self):
        from llama_index.core.node_parser import SentenceSplitter
        # .md 没有语法结构，不在 _TS_LANG_MAP 中
        assert isinstance(_make_splitter(".md", 50, 5, 1500, 512, 50), SentenceSplitter)

    def test_unknown_extension_falls_back(self):
        from llama_index.core.node_parser import SentenceSplitter
        assert isinstance(_make_splitter(".xyz", 50, 5, 1500, 512, 50), SentenceSplitter)

    def test_missing_tree_sitter_package_degrades_gracefully(self, monkeypatch):
        """语法包缺失时必须静默降级到 SentenceSplitter，不能让索引整体失败。

        语法包是可选依赖：requirements 之外的语言（.rs/.cpp/.json 等）本来就没装。
        """
        import importlib

        real_import = importlib.import_module

        def fake_import(name):
            if name.startswith("tree_sitter"):
                raise ImportError(f"No module named '{name}'")
            return real_import(name)

        monkeypatch.setattr(importlib, "import_module", fake_import)

        assert code_index_builder._load_tree_sitter_parser(".py") is None

        from llama_index.core.node_parser import SentenceSplitter
        assert isinstance(_make_splitter(".py", 50, 5, 1500, 512, 50), SentenceSplitter)


class TestSplitDocuments:
    """_split_documents 是替代 Settings.text_splitter 的显式切分入口"""

    def test_every_file_produces_multiple_nodes(self):
        """长文件必须被切成多块，而不是整篇当一个 node"""
        docs = [
            Document(text=_long_python(), metadata={"file_path": "a.py"}),
            Document(text=_long_markdown(), metadata={"file_path": "b.md"}),
        ]
        nodes = _split_documents(docs, chunk_lines=50, chunk_lines_overlap=5, max_chars=1500)

        per_file = Counter(n.metadata["file_path"] for n in nodes)
        assert per_file["a.py"] > 1, "Python 文件未被切分"
        assert per_file["b.md"] > 1, "Markdown 文件未被切分"

    def test_no_oversized_single_node(self):
        """核心回归：不得出现整篇入库的巨型单块。

        旧缺陷下 20000 字符的 markdown 只产生 1 个 node。
        """
        docs = [Document(text=_long_markdown(800), metadata={"file_path": "big.md"})]
        nodes = _split_documents(docs, chunk_lines=50, chunk_lines_overlap=5, max_chars=1500)

        assert len(nodes) > 1
        # max_chars=1500 是软上限（叶子节点超限不再递归），放宽到 4000 足以区分
        oversized = [len(n.text) for n in nodes if len(n.text) > 4000]
        assert oversized == [], f"存在整篇入库的巨型块: {oversized}"

    def test_cross_batch_files_all_chunked(self):
        """核心回归：文件数超过 batch_size(10) 时，后续批次同样要切分。

        旧实现只有第一批走 from_documents（会切分），
        其余批次走 insert_nodes(Document) —— 完全不切分。
        """
        docs = []
        for i in range(25):  # 25 > 10，必然跨批
            if i % 2 == 0:
                docs.append(Document(text=_long_python(), metadata={"file_path": f"f{i}.py"}))
            else:
                docs.append(Document(text=_long_markdown(), metadata={"file_path": f"f{i}.md"}))

        nodes = _split_documents(docs, chunk_lines=50, chunk_lines_overlap=5, max_chars=1500)
        per_file = Counter(n.metadata["file_path"] for n in nodes)

        assert len(per_file) == 25, "有文件完全没产生 node"
        missing = [f"f{i}" for i in range(25) if per_file.get(f"f{i}.py", 0) == 0
                   and per_file.get(f"f{i}.md", 0) == 0]
        assert missing == []
        # 第 11 个及以后的文件也必须被切成多块
        for i in range(10, 25):
            name = f"f{i}.py" if i % 2 == 0 else f"f{i}.md"
            assert per_file[name] > 1, f"第 {i} 个文件 {name} 未被切分（跨批次漏切）"

    def test_metadata_preserved_on_nodes(self):
        """切分后必须保留 layer/file_path，检索期靠它们关联两层"""
        docs = [Document(
            text=_long_python(),
            metadata={"file_path": "svc/a.py", "file_name": "a.py", "layer": "chunk", "repo": "r"},
        )]
        nodes = _split_documents(docs, chunk_lines=50, chunk_lines_overlap=5, max_chars=1500)

        assert nodes
        for n in nodes:
            assert n.metadata["file_path"] == "svc/a.py"
            assert n.metadata["layer"] == "chunk"

    def test_python_chunks_start_at_function_boundary(self):
        """CodeSplitter 的价值所在：切分点落在函数边界，不从签名中间断开。

        仅在本机装了 tree-sitter-python 时有意义，否则降级切分不保证该性质。
        """
        try:
            import tree_sitter_python  # noqa: F401
        except ImportError:
            pytest.skip("tree-sitter-python 未安装")

        docs = [Document(text=_long_python(80), metadata={"file_path": "a.py"})]
        nodes = _split_documents(docs, chunk_lines=50, chunk_lines_overlap=5, max_chars=1500)

        if len(nodes) < 2:
            pytest.skip("内容未跨块，无法验证边界")
        # 至少有一块的开头是完整的 def 语句，而不是残片（如 "b):"）
        assert any(n.text.lstrip().startswith("def ") for n in nodes), \
            "没有任何代码块从函数定义开始，切分点可能落在语法结构中间"


class TestScanRepoFiles:
    """扫描函数：全量与增量共用，保证路径格式唯一"""

    def test_returns_relative_paths(self, temp_dir):
        os.makedirs(os.path.join(temp_dir, "pkg"), exist_ok=True)
        for rel in ("main.py", "pkg/mod.py"):
            with open(os.path.join(temp_dir, rel), "w", encoding="utf-8") as f:
                f.write("x = 1\n")

        result = _scan_repo_files(temp_dir, [".py"], [".git", "__pycache__"])

        assert set(result.keys()) == {"main.py", os.path.join("pkg", "mod.py")}
        for rel, info in result.items():
            assert not os.path.isabs(rel), "扫描结果必须是相对路径"
            assert info["file_path"] == rel
            assert len(info["content_hash"]) == 64  # SHA256 hex
            assert info["file_size"] > 0

    def test_respects_exclude_patterns(self, temp_dir):
        os.makedirs(os.path.join(temp_dir, "node_modules"), exist_ok=True)
        with open(os.path.join(temp_dir, "keep.py"), "w", encoding="utf-8") as f:
            f.write("x = 1\n")
        with open(os.path.join(temp_dir, "node_modules", "skip.py"), "w", encoding="utf-8") as f:
            f.write("y = 2\n")

        result = _scan_repo_files(temp_dir, [".py"], ["node_modules"])
        assert set(result.keys()) == {"keep.py"}

    def test_filters_by_extension(self, temp_dir):
        for name in ("a.py", "b.md", "c.txt"):
            with open(os.path.join(temp_dir, name), "w", encoding="utf-8") as f:
                f.write("content\n")

        result = _scan_repo_files(temp_dir, [".py"], [])
        assert set(result.keys()) == {"a.py"}


class TestUpsertIndexedFiles:
    """登记 IndexedFile：全量模式也必须写，否则首次增量全量误判为新增"""

    def test_creates_records(self, app, db, temp_dir):
        from app.models import CodeRepository, IndexedFile

        with app.app_context():
            repo = CodeRepository(name="repo_a", path=temp_dir, status="indexed")
            db.session.add(repo)
            db.session.commit()

            infos = [{
                "file_path": "main.py",
                "content_hash": "a" * 64,
                "file_size": 12,
                "last_modified_time": None,
            }]
            written = _upsert_indexed_files(repo.id, infos, {"main.py": 3})
            assert written == 1

            record = IndexedFile.query.filter_by(repo_id=repo.id, file_path="main.py").first()
            assert record is not None
            assert record.content_hash == "a" * 64
            # chunk_count 此前建了却从未写入，恒为 0
            assert record.chunk_count == 3

    def test_updates_existing_record(self, app, db, temp_dir):
        from app.models import CodeRepository, IndexedFile

        with app.app_context():
            repo = CodeRepository(name="repo_b", path=temp_dir, status="indexed")
            db.session.add(repo)
            db.session.commit()

            _upsert_indexed_files(repo.id, [{
                "file_path": "main.py", "content_hash": "a" * 64,
                "file_size": 12, "last_modified_time": None,
            }], {"main.py": 2})

            # 内容变化后重新登记：应更新而非新增（(repo_id, file_path) 唯一约束）
            written = _upsert_indexed_files(repo.id, [{
                "file_path": "main.py", "content_hash": "b" * 64,
                "file_size": 99, "last_modified_time": None,
            }], {"main.py": 5})

            assert written == 1
            records = IndexedFile.query.filter_by(repo_id=repo.id, file_path="main.py").all()
            assert len(records) == 1, "重复登记产生了多条记录"
            assert records[0].content_hash == "b" * 64
            assert records[0].file_size == 99
            assert records[0].chunk_count == 5

    def test_empty_list_is_noop(self, app, db, temp_dir):
        from app.models import IndexedFile

        with app.app_context():
            assert _upsert_indexed_files(1, [], {}) == 0
            assert IndexedFile.query.count() == 0

    def test_incremental_detects_unchanged_file(self, app, db, temp_dir):
        """端到端回归：全量登记后，增量扫描应把未改动的文件判为 skip 而非新增。

        这是"全量不登记 IndexedFile"缺陷的直接后果 ——
        旧实现下首次增量会把所有文件当新增，旧向量未删又写一遍。
        """
        from app.models import CodeRepository, IndexedFile
        from app.services.code_index_builder import scan_files_for_incremental

        with app.app_context():
            with open(os.path.join(temp_dir, "main.py"), "w", encoding="utf-8") as f:
                f.write("x = 1\n")

            repo = CodeRepository(name="repo_c", path=temp_dir, status="indexed")
            db.session.add(repo)
            db.session.commit()

            # 模拟全量索引完成后的登记
            scanned = _scan_repo_files(temp_dir, [".py"], [])
            _upsert_indexed_files(repo.id, list(scanned.values()), {"main.py": 1})

            # 未改动任何文件，增量扫描应全部 skip
            to_index, to_delete, skipped = scan_files_for_incremental(
                repo.id, temp_dir, [".py"], []
            )
            assert to_index == [], "未改动的文件被判为需要重新索引"
            assert to_delete == []
            assert skipped == ["main.py"]

    def test_incremental_detects_changed_file(self, app, db, temp_dir):
        """文件内容变化后，增量必须能识别（靠 content_hash 比对）"""
        from app.models import CodeRepository
        from app.services.code_index_builder import scan_files_for_incremental

        with app.app_context():
            target = os.path.join(temp_dir, "main.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")

            repo = CodeRepository(name="repo_d", path=temp_dir, status="indexed")
            db.session.add(repo)
            db.session.commit()

            scanned = _scan_repo_files(temp_dir, [".py"], [])
            _upsert_indexed_files(repo.id, list(scanned.values()), {"main.py": 1})

            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 2  # changed\n")

            to_index, to_delete, skipped = scan_files_for_incremental(
                repo.id, temp_dir, [".py"], []
            )
            assert [f["file_path"] for f in to_index] == ["main.py"]
            assert skipped == []

    def test_incremental_detects_deleted_file(self, app, db, temp_dir):
        """文件被删除后，增量必须给出 files_to_delete，且路径与向量表一致（相对路径）"""
        from app.models import CodeRepository
        from app.services.code_index_builder import scan_files_for_incremental

        with app.app_context():
            gone = os.path.join(temp_dir, "gone.py")
            with open(gone, "w", encoding="utf-8") as f:
                f.write("x = 1\n")

            repo = CodeRepository(name="repo_e", path=temp_dir, status="indexed")
            db.session.add(repo)
            db.session.commit()

            scanned = _scan_repo_files(temp_dir, [".py"], [])
            _upsert_indexed_files(repo.id, list(scanned.values()), {"gone.py": 1})

            os.remove(gone)

            to_index, to_delete, skipped = scan_files_for_incremental(
                repo.id, temp_dir, [".py"], []
            )
            assert to_delete == ["gone.py"]
            # 必须是相对路径：delete_indexed_files 用它匹配 metadata_->>'file_path'
            assert not any(os.path.isabs(p) for p in to_delete)


class TestBuildIndexIntegration:
    """build_index 端到端：验证真实入库的 node，而非只测辅助函数。

    单测 _split_documents 无法证明 build_index 真的调用了它 ——
    缺陷②恰恰是 build_index 把 Document 直接传给 insert_nodes（不切分）。
    这里用假的 VectorStoreIndex 捕获 insert_nodes 收到的 node，
    直接断言"入库的内容被切分了"。
    """

    @pytest.fixture
    def captured_index(self, app, db, temp_dir, monkeypatch):
        """构造一个捕获型 build_index 环境。

        替换掉需要真实服务的部分：
          - OllamaEmbedding / OpenAI：不实际联网
          - PGVectorStore.from_params：返回假 store
          - VectorStoreIndex：记录 insert_nodes 收到的 node
          - psycopg2：建表/统计走假连接
          - generate_file_summary：返回固定摘要，不调 LLM
        """
        from app.models import CodeRepository

        captured = {"summary_nodes": [], "chunk_nodes": []}

        # --- 假 VectorStoreIndex：区分两层、记录 node ---
        class FakeIndex:
            def __init__(self, nodes=None, storage_context=None, show_progress=False):
                self._sc = storage_context
                # 通过 storage_context 里挂的标记区分是哪一层
                self._layer = getattr(storage_context, "_layer_tag", "chunk")
                if nodes:
                    self._record(nodes)

            def _record(self, nodes):
                captured[f"{self._layer}_nodes"].extend(list(nodes))

            def insert_nodes(self, nodes, **kwargs):
                self._record(nodes)

        def fake_from_defaults(vector_store=None, **kwargs):
            sc = type("FakeSC", (), {})()
            sc._layer_tag = getattr(vector_store, "_layer_tag", "chunk")
            return sc

        def fake_pg_from_params(**kwargs):
            store = type("FakeStore", (), {})()
            table = kwargs.get("table_name", "")
            # 标记值必须与 captured 的键前缀一致（summary_nodes / chunk_nodes）
            store._layer_tag = "summary" if "summaries" in table else "chunk"
            return store

        monkeypatch.setattr(code_index_builder, "VectorStoreIndex", FakeIndex)
        monkeypatch.setattr(code_index_builder.StorageContext, "from_defaults",
                            staticmethod(fake_from_defaults))
        monkeypatch.setattr(code_index_builder.PGVectorStore, "from_params",
                            staticmethod(fake_pg_from_params))
        # Settings.embed_model 的 setter 会断言 isinstance(BaseEmbedding)，
        # 用 object() 占位会直接 AssertionError，必须给一个真的 embedding 实例。
        from llama_index.core.embeddings.mock_embed_model import MockEmbedding
        monkeypatch.setattr(code_index_builder, "OllamaEmbedding",
                            lambda **kw: MockEmbedding(embed_dim=4096))
        monkeypatch.setattr(code_index_builder, "OpenAI", lambda **kw: object())
        monkeypatch.setattr(code_index_builder, "generate_file_summary",
                            lambda path, content, client, model: f"摘要: {path}")

        # 假 psycopg2：清空表 / 统计行数都不真连库
        class FakeCursor:
            def __init__(self): self._n = 0
            def execute(self, sql, params=None):
                if "COUNT(*)" in sql.upper():
                    self._n += 1
            def fetchone(self):
                # 摘要表统计 → summary node 数；代码块表 → chunk node 数
                return (len(captured["summary_nodes"]) if self._n == 1
                        else len(captured["chunk_nodes"]),)
            def close(self): pass

        class FakeConn:
            def cursor(self): return FakeCursor()
            def commit(self): pass
            def close(self): pass

        import psycopg2
        monkeypatch.setattr(psycopg2, "connect", lambda **kw: FakeConn())

        with app.app_context():
            repo = CodeRepository(name="itest_repo", path=temp_dir, status="pending")
            db.session.add(repo)
            db.session.commit()
            repo_id = repo.id

        return captured, repo_id, temp_dir

    def test_all_files_chunked_regardless_of_batch(self, app, db, captured_index, monkeypatch):
        """核心回归：>10 个文件时，第 11 个及以后也必须被切分入库。

        旧实现只有第一批走 from_documents（切分），其余走 insert_nodes(Document)
        —— 整篇文档原样入库。
        """
        captured, repo_id, temp_dir = captured_index

        # 造 25 个长文件，必然跨批（batch_size = max(10, 25//10) = 10）
        for i in range(25):
            name = f"f{i}.py" if i % 2 == 0 else f"f{i}.md"
            content = _long_python() if name.endswith(".py") else _long_markdown()
            with open(os.path.join(temp_dir, name), "w", encoding="utf-8") as f:
                f.write(content)

        result = code_index_builder.build_index(
            repo_id=repo_id, repo_name="itest_repo", repo_path=temp_dir, mode="full",
        )
        assert result["status"] == "success", result.get("error")

        chunk_nodes = captured["chunk_nodes"]
        assert chunk_nodes, "没有任何代码块入库"

        per_file = Counter(n.metadata["file_path"] for n in chunk_nodes)
        assert len(per_file) == 25, f"入库文件数不足: {len(per_file)}"

        # 每个文件都必须 >1 块。旧实现下第 11~25 个文件会是 1 块。
        unsplit = [fp for fp, cnt in per_file.items() if cnt <= 1]
        assert unsplit == [], f"以下文件整篇入库、未被切分: {unsplit}"

    def test_no_oversized_chunk_persisted(self, app, db, captured_index):
        """核心回归：入库的 node 不得出现整篇文档级别的巨型块。"""
        captured, repo_id, temp_dir = captured_index

        for i in range(15):  # >10 确保跨批
            with open(os.path.join(temp_dir, f"big{i}.md"), "w", encoding="utf-8") as f:
                f.write(_long_markdown(800))

        result = code_index_builder.build_index(
            repo_id=repo_id, repo_name="itest_repo", repo_path=temp_dir, mode="full",
        )
        assert result["status"] == "success", result.get("error")

        oversized = [len(n.text) for n in captured["chunk_nodes"] if len(n.text) > 4000]
        assert oversized == [], f"存在整篇入库的巨型块: {oversized}"

    def test_file_path_is_relative_in_persisted_nodes(self, app, db, captured_index):
        """核心回归：入库 metadata 的 file_path 必须是相对路径。

        旧实现全量模式经 SimpleDirectoryReader 写入绝对路径，
        与增量删除/检索所用的相对路径不匹配。
        """
        captured, repo_id, temp_dir = captured_index

        os.makedirs(os.path.join(temp_dir, "pkg"), exist_ok=True)
        for rel in ("main.py", "pkg/mod.py"):
            with open(os.path.join(temp_dir, rel), "w", encoding="utf-8") as f:
                f.write(_long_python())

        result = code_index_builder.build_index(
            repo_id=repo_id, repo_name="itest_repo", repo_path=temp_dir, mode="full",
        )
        assert result["status"] == "success", result.get("error")

        all_nodes = captured["chunk_nodes"] + captured["summary_nodes"]
        assert all_nodes
        for n in all_nodes:
            fp = n.metadata.get("file_path", "")
            assert fp, "node 缺少 file_path"
            assert not os.path.isabs(fp), f"file_path 仍是绝对路径: {fp}"
            assert not fp.startswith("/"), f"file_path 以 / 开头: {fp}"

    def test_full_index_registers_indexed_files(self, app, db, captured_index):
        """核心回归：全量索引后必须登记 IndexedFile。

        旧实现只有增量分支写这张表，导致：
          1. 全量后首次增量把所有文件误判为新增（旧向量未删又写新的）
          2. /stats 的 total_files 恒为 0
        """
        from app.models import IndexedFile

        captured, repo_id, temp_dir = captured_index

        for rel in ("a.py", "b.md"):
            with open(os.path.join(temp_dir, rel), "w", encoding="utf-8") as f:
                f.write(_long_python())

        result = code_index_builder.build_index(
            repo_id=repo_id, repo_name="itest_repo", repo_path=temp_dir, mode="full",
        )
        assert result["status"] == "success", result.get("error")

        with app.app_context():
            records = IndexedFile.query.filter_by(repo_id=repo_id).all()
            paths = {r.file_path for r in records}
            assert paths == {"a.py", "b.md"}, f"登记的相对路径不对: {paths}"
            for r in records:
                assert len(r.content_hash) == 64
                assert r.chunk_count > 0, "chunk_count 未写入（此前恒为 0）"

    def test_full_then_incremental_skips_unchanged(self, app, db, captured_index):
        """端到端闭环：全量登记后，增量扫描应把未改动文件判为 skip。

        这直接验证缺陷③的修复效果 —— 旧实现全量不登记，
        首次增量会把全部文件当新增、重复写入向量。
        """
        from app.models import IndexedFile

        captured, repo_id, temp_dir = captured_index

        for rel in ("a.py", "b.py"):
            with open(os.path.join(temp_dir, rel), "w", encoding="utf-8") as f:
                f.write(_long_python())

        code_index_builder.build_index(
            repo_id=repo_id, repo_name="itest_repo", repo_path=temp_dir, mode="full",
        )

        with app.app_context():
            to_index, to_delete, skipped = code_index_builder.scan_files_for_incremental(
                repo_id, temp_dir, [".py", ".md"], [".git", "__pycache__"]
            )
            assert to_index == [], "未改动的文件被判为需要重新索引（全量未正确登记）"
            assert to_delete == []
            assert sorted(skipped) == ["a.py", "b.py"]


class TestSanitizeStillApplied:
    """路径归一化改动不得影响脱敏（脱敏必须在写入向量库之前）"""

    def test_password_redacted(self):
        assert "[REDACTED]" in sanitize_sensitive_content('password = "hunter22secret"')

    def test_jwt_redacted(self):
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abcdefghijklmnop"
        assert "eyJhbGciOiJIUzI1NiJ9" not in sanitize_sensitive_content(f"token = {jwt}")

    def test_connection_string_redacted(self):
        dsn = "postgresql+psycopg://marin:secretpw@localhost:5432/db"
        assert "secretpw" not in sanitize_sensitive_content(dsn)
