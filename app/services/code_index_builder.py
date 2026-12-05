"""
Code Index Builder Service - 两层索引构建服务
第一层：文件摘要索引（粗粒度定位）
第二层：代码块索引（精确搜索）
"""
import os
import re
import hashlib
import logging
from pathlib import Path
from typing import Optional, Dict, List, Tuple
from datetime import datetime, timezone

from llama_index.core import (
    VectorStoreIndex,
    SimpleDirectoryReader,
    StorageContext,
    Settings,
    Document,
)
from llama_index.embeddings.ollama import OllamaEmbedding
from llama_index.vector_stores.postgres import PGVectorStore
from openai import OpenAI

from flask import current_app

from app.utils import is_valid_repo_name

logger = logging.getLogger(__name__)


def sanitize_sensitive_content(text: str) -> str:
    """
    清理敏感内容，防止密码、API Key、Token等被索引到向量数据库
    
    过滤规则：
    1. API Key / Secret Key 格式
    2. 密码字段赋值
    3. Token / Bearer 令牌
    4. 数据库连接字符串中的密码
    5. 私钥块
    """
    patterns = [
        # API Key / Secret
        (r'(?i)(api[_-]?key|secret[_-]?key|access[_-]?token|private[_-]?key)\s*[=:]\s*["\']?[A-Za-z0-9+/=\-_\.]{20,}["\']?',
         r'\1 = "[REDACTED]"'),

        # 密码字段
        (r'(?i)(password|passwd|pwd)\s*[=:]\s*["\']?[^"\'\n]{6,}["\']?',
         r'\1 = "[REDACTED]"'),

        # Bearer Token
        (r'(Bearer\s+)[A-Za-z0-9\-_\.]+',
         r'\1[REDACTED]'),

        # 数据库连接字符串
        (r'(postgresql\+psycopg://[^:]+:)[^@]+(@)',
         r'\1[REDACTED]\2'),

        # 私钥块
        (r'-----BEGIN[A-Z ]+PRIVATE KEY-----[\s\S]*?-----END[A-Z ]+PRIVATE KEY-----',
         '[REDACTED PRIVATE KEY]'),

        # JWT Token
        (r'eyJ[A-Za-z0-9-_]+\.eyJ[A-Za-z0-9-_]+\.[A-Za-z0-9-_.+/=]+',
         '[REDACTED_JWT]'),
    ]

    for pattern, replacement in patterns:
        text = re.sub(pattern, replacement, text)

    return text


def calculate_file_hash(file_path: str) -> str:
    """计算文件的 SHA256 哈希值"""
    sha256_hash = hashlib.sha256()
    with open(file_path, "rb") as f:
        for byte_block in iter(lambda: f.read(4096), b""):
            sha256_hash.update(byte_block)
    return sha256_hash.hexdigest()


def get_file_info(file_path: str, base_path: str) -> Dict:
    """获取文件的元数据信息"""
    path = Path(file_path)
    stat = path.stat()
    
    return {
        'file_path': str(path.relative_to(base_path)),
        'content_hash': calculate_file_hash(file_path),
        'file_size': stat.st_size,
        'last_modified_time': datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
    }


def _relative_file_path(repo_path: str, file_path: str) -> str:
    """把文件路径统一归一化为「相对于仓库根目录」的形式。

    两种索引模式产出的路径格式本来不一致：
      - 全量：SimpleDirectoryReader 写入 metadata['file_path'] 的是**绝对路径**
      - 增量：scan_files_for_incremental 用 relative_to 产出**相对路径**

    而检索（search_code）靠 `metadata_->>'file_path'` 把两层结果关联，
    增量删除（delete_indexed_files）也靠它定位旧向量。
    两种格式混用会导致：增量删除的 WHERE 条件匹配 0 行（旧向量删不掉、重复堆积），
    且首次增量把所有文件误判为新增。

    IndexedFile.file_path 列的语义本就是「相对于仓库根目录」，
    故统一以相对路径为准。幂等：已是相对路径时原样返回。
    """
    if not file_path:
        return file_path
    try:
        return str(Path(file_path).relative_to(repo_path))
    except ValueError:
        # file_path 不在 repo_path 下（理论上不该发生），保留原值而非抛错，
        # 避免单个异常路径中断整批索引。
        return file_path


def _scan_repo_files(repo_path: str, supported_exts: List[str],
                     exclude_patterns: List[str]) -> Dict[str, Dict]:
    """扫描仓库文件，返回 {相对路径: file_info} 字典。

    全量与增量两种模式共用本函数，确保 file_path 的格式**只有一种**（相对仓库根目录）。
    此前全量走 SimpleDirectoryReader（绝对路径）、增量走本扫描（相对路径），
    同一张向量表里混用两种格式，导致增量删除匹配 0 行、首次增量全量误判为新增。

    file_info 结构见 get_file_info：file_path / content_hash / file_size / last_modified_time。
    """
    base_path = Path(repo_path)
    current_files = {}

    for ext in supported_exts:
        for file_path in base_path.rglob(f"*{ext}"):
            # 检查是否在排除列表中
            try:
                rel_path = file_path.relative_to(base_path)
            except ValueError:
                continue
            if any(pattern in str(rel_path) for pattern in exclude_patterns):
                continue

            try:
                file_info = get_file_info(str(file_path), repo_path)
                current_files[file_info['file_path']] = file_info
            except Exception as e:
                logger.warning(f"无法读取文件 {file_path}: {e}")

    return current_files


def scan_files_for_incremental(repo_id: int, repo_path: str, supported_exts: List[str], 
                                exclude_patterns: List[str]) -> Tuple[List[Dict], List[str], List[str]]:
    """
    扫描文件并确定增量索引需要的操作
    
    Returns:
        - files_to_index: 需要索引的文件列表
        - files_to_delete: 需要删除的文件路径列表
        - files_skipped: 跳过的文件路径列表
    """
    from app.models import IndexedFile, db

    # 1. 扫描文件系统（与全量模式共用，路径格式一致）
    current_files = _scan_repo_files(repo_path, supported_exts, exclude_patterns)
    
    # 2. 查询数据库中的索引记录
    indexed_records = IndexedFile.query.filter_by(repo_id=repo_id).all()
    indexed_map = {record.file_path: record for record in indexed_records}
    
    # 3. 比较确定操作
    files_to_index = []
    files_skipped = []
    files_to_delete = []
    
    for file_path, file_info in current_files.items():
        if file_path not in indexed_map:
            # 新文件，需要索引
            files_to_index.append(file_info)
        else:
            # 已存在的文件，检查是否有变化
            indexed_record = indexed_map[file_path]
            if indexed_record.content_hash != file_info['content_hash']:
                # 内容已变化，需要重新索引
                files_to_index.append(file_info)
            else:
                # 内容未变化，跳过
                files_skipped.append(file_path)
    
    # 4. 检查已删除的文件
    for file_path in indexed_map.keys():
        if file_path not in current_files:
            files_to_delete.append(file_path)
    
    return files_to_index, files_to_delete, files_skipped


def _upsert_indexed_files(repo_id: int, file_infos: List[Dict],
                          chunk_count_by_file: Optional[Dict[str, int]] = None) -> int:
    """登记/更新 IndexedFile 记录，返回写入条数。

    全量与增量两种模式都必须调用本函数：
      - 增量模式靠这张表判断"文件是否变化"（比对 content_hash），
        全量之后若不登记，首次增量会把所有文件误判为新增，
        旧向量未删又写新的 → 向量重复堆积。
      - /api/code-repos/<id>/stats 的 total_files 取自 IndexedFile.count()，
        全量后不登记会恒为 0。

    file_path 必须是相对仓库根目录的路径（与向量表 metadata 保持一致），
    否则增量删除的 WHERE 条件匹配不到任何行。
    """
    from app.models import IndexedFile, db

    if not file_infos:
        return 0

    chunk_count_by_file = chunk_count_by_file or {}
    now = datetime.utcnow()

    for file_info in file_infos:
        rel_path = file_info['file_path']
        existing = IndexedFile.query.filter_by(
            repo_id=repo_id,
            file_path=rel_path
        ).first()

        if existing:
            existing.content_hash = file_info['content_hash']
            existing.file_size = file_info['file_size']
            existing.last_modified_time = file_info['last_modified_time']
            existing.last_indexed_time = now
            existing.chunk_count = chunk_count_by_file.get(rel_path, existing.chunk_count or 0)
        else:
            db.session.add(IndexedFile(
                repo_id=repo_id,
                file_path=rel_path,
                content_hash=file_info['content_hash'],
                file_size=file_info['file_size'],
                last_modified_time=file_info['last_modified_time'],
                last_indexed_time=now,
                chunk_count=chunk_count_by_file.get(rel_path, 0),
            ))

    db.session.commit()
    return len(file_infos)


def delete_indexed_files(repo_id: int, repo_name: str, file_paths: List[str]):
    """从向量存储中删除指定文件的索引（包括摘要和代码块）

    repo_name 会被拼进 DELETE 的表名，非法名直接抛 ValueError（fail-closed）。
    不能只跳过 SQL 部分：那样向量没删掉、IndexedFile 记录却删了，
    下次增量索引会认为该文件从未索引过，重复写入新向量。
    """
    from app.models import IndexedFile, db

    if not file_paths:
        return

    if not is_valid_repo_name(repo_name):
        raise ValueError(f"非法仓库名 {repo_name!r}：拒绝执行删除")

    # 1. 删除 PGVectorStore 中的向量数据
    if file_paths:
        try:
            import psycopg2
            db_host = current_app.config.get('CODE_INDEX_DB_HOST', 'localhost')
            db_port = current_app.config.get('CODE_INDEX_DB_PORT', 5432)
            db_user = current_app.config.get('CODE_INDEX_DB_USER', 'postgres')
            db_password = current_app.config.get('CODE_INDEX_DB_PASSWORD', 'postgres')
            db_name = current_app.config.get('CODE_INDEX_DB_NAME', 'flask_chat')
            
            conn = psycopg2.connect(
                host=db_host, port=db_port, user=db_user,
                password=db_password, database=db_name
            )
            cursor = conn.cursor()
            
            # 删除第一层摘要表中的记录
            summaries_table = f"data_code_summaries_{repo_name}"
            placeholders = ','.join(['%s'] * len(file_paths))
            cursor.execute(
                f"DELETE FROM {summaries_table} WHERE metadata_->>'file_path' IN ({placeholders})",
                file_paths
            )
            
            # 删除第二层代码块表中的记录
            chunks_table = f"data_code_chunks_{repo_name}"
            cursor.execute(
                f"DELETE FROM {chunks_table} WHERE metadata_->>'file_path' IN ({placeholders})",
                file_paths
            )
            
            conn.commit()
            cursor.close()
            conn.close()
            logger.info(f"已从向量表删除 {len(file_paths)} 个文件的旧数据")
        except Exception as e:
            logger.warning(f"删除向量数据失败: {e}")
    
    # 2. 删除 indexed_files 表记录
    for file_path in file_paths:
        record = IndexedFile.query.filter_by(repo_id=repo_id, file_path=file_path).first()
        if record:
            db.session.delete(record)
    
    db.session.commit()
    logger.info(f"已删除 {len(file_paths)} 个文件的索引记录")


# 代码文件扩展名（使用结构化提取，零 token）
_CODE_EXTS = {'.py', '.js', '.ts', '.tsx', '.jsx', '.java', '.go', '.rs', '.c', '.cpp', '.h', '.hpp', '.cs', '.rb', '.php', '.swift', '.kt'}
# 非代码文件扩展名（使用 LLM 生成摘要）
_DOC_EXTS = {'.md', '.rst', '.txt', '.yml', '.yaml', '.toml', '.ini', '.cfg', '.conf', '.sh', '.bash', '.zsh', '.sql', '.html', '.css', '.scss'}


# 扩展名 → (CodeSplitter 的 language 参数, tree-sitter 语言包的导入方式)
# 只有同时满足「CodeSplitter 支持该 language」且「本机装了对应语法包」才用 CodeSplitter。
# tree-sitter-typescript 导出的是 language_typescript / language_tsx，不是统一的 language()，
# 故这里用 (模块名, 属性名) 二元组描述，避免按统一模式拼错。
_TS_LANG_MAP = {
    '.py':   ('python',     'tree_sitter_python',      'language'),
    '.js':   ('javascript', 'tree_sitter_javascript',  'language'),
    '.jsx':  ('javascript', 'tree_sitter_javascript',  'language'),
    '.mjs':  ('javascript', 'tree_sitter_javascript',  'language'),
    '.cjs':  ('javascript', 'tree_sitter_javascript',  'language'),
    '.ts':   ('typescript', 'tree_sitter_typescript',  'language_typescript'),
    '.tsx':  ('tsx',        'tree_sitter_typescript',  'language_tsx'),
    '.java': ('java',       'tree_sitter_java',        'language'),
    '.go':   ('go',         'tree_sitter_go',          'language'),
}


def _load_tree_sitter_parser(ext: str):
    """按扩展名加载 tree-sitter Parser；语法包缺失或加载失败返回 None。

    语法包属于可选依赖（requirements.txt 只声明了 tree-sitter-python），
    其余语言包在本机装了才用得上，缺失时必须静默降级而不是让整个索引失败。
    """
    entry = _TS_LANG_MAP.get(ext)
    if not entry:
        return None
    language_name, module_name, attr = entry
    try:
        import importlib
        from tree_sitter import Language, Parser

        module = importlib.import_module(module_name)
        lang_func = getattr(module, attr)
        return language_name, Parser(Language(lang_func()))
    except Exception as e:
        logger.debug(f"tree-sitter 语法包 {module_name} 不可用（{e}），降级到文本切分")
        return None


def _make_splitter(ext: str, chunk_lines: int, chunk_lines_overlap: int,
                   max_chars: int, chunk_size: int, chunk_overlap: int):
    """按文件类型返回合适的 node parser。

    代码文件优先用 CodeSplitter（tree-sitter 语法感知，切分点落在函数/类边界，
    不会把函数签名从中间截断）；语法包缺失时降级到 SentenceSplitter。
    非代码文件（.md/.txt/.json/.yaml 等）没有可靠语法结构，直接用 SentenceSplitter。

    ⚠️ 降级路径也必须返回一个**能切分**的 parser。此前第二层对超过首批的文件
    直接把整篇文档当单个 node 写入，一个 20000 字符的 markdown 会变成一条向量，
    相似度被整篇内容稀释，检索质量显著下降。
    """
    from llama_index.core.node_parser import CodeSplitter, SentenceSplitter

    loaded = _load_tree_sitter_parser(ext)
    if loaded is not None:
        language_name, parser = loaded
        try:
            return CodeSplitter(
                language=language_name,
                chunk_lines=chunk_lines,
                chunk_lines_overlap=chunk_lines_overlap,
                max_chars=max_chars,
                parser=parser,
            )
        except Exception as e:
            logger.warning(f"CodeSplitter 初始化失败（{e}），降级到文本切分")

    return SentenceSplitter(chunk_size=chunk_size, chunk_overlap=chunk_overlap)


def _split_documents(documents: List[Document], chunk_lines: int, chunk_lines_overlap: int,
                     max_chars: int, chunk_size: int = 512, chunk_overlap: int = 50) -> List:
    """把 Document 列表切成 node 列表。

    按扩展名分组，让同类文件共用一个 parser，避免每个文件重复构造 tree-sitter Parser
    （构造 Parser 要加载语法库，逐文件新建在大仓库上是明显的浪费）。

    必须显式切分而不能交给 VectorStoreIndex.from_documents：
    from_documents 走的是 Settings.transformations，而该属性在首次访问时就把
    _transformations 固化成当时的 node_parser，之后再改 Settings.text_splitter
    只更新 node_parser、不会重算 _transformations —— 全局状态在这里不可靠。
    """
    parser_cache = {}
    nodes = []

    for doc in documents:
        ext = Path(doc.metadata.get('file_path', '')).suffix.lower()
        parser = parser_cache.get(ext)
        if parser is None:
            parser = _make_splitter(ext, chunk_lines, chunk_lines_overlap,
                                    max_chars, chunk_size, chunk_overlap)
            parser_cache[ext] = parser
        nodes.extend(parser.get_nodes_from_documents([doc]))

    return nodes


def _extract_python_metadata(content: str) -> str:
    """从 Python 文件中提取结构化元数据：imports、模块 docstring、类/函数签名"""
    parts = []

    # 1. 提取 import 语句（技术栈信息）
    imports = re.findall(r'^(?:from\s+[\w.]+\s+)?import\s+.+', content, re.MULTILINE)
    if imports:
        # 去重并限制数量
        seen = set()
        clean_imports = []
        for imp in imports:
            imp = imp.strip()
            if imp not in seen and len(seen) < 15:
                seen.add(imp)
                clean_imports.append(imp)
        if clean_imports:
            parts.append(f"依赖: {', '.join(clean_imports[:10])}")

    # 2. 提取模块级 docstring
    doc_match = re.match(r'^(?:""\"(.*?)\"""|\'\'\'(.*?)\'\'\')', content, re.DOTALL)
    if doc_match:
        docstring = (doc_match.group(1) or doc_match.group(2) or '').strip()
        if docstring:
            parts.append(f"模块说明: {docstring[:300]}")

    # 3. 提取类定义（包括顶层和有缩进的）
    classes = re.findall(r'^\s*class\s+(\w+)(?:\(([^)]*)\))?', content, re.MULTILINE)
    if classes:
        class_info = []
        for name, bases in classes[:15]:
            base_str = f"({bases})" if bases.strip() else ""
            class_info.append(f"{name}{base_str}")
        parts.append(f"类: {', '.join(class_info)}")

    # 4. 提取函数/方法签名（包括类方法，匹配有缩进的 def）
    func_pattern = r'^\s*def\s+(\w+)\s*\(([^)]*)\)(?:\s*->\s*(\S+))?'
    funcs = re.findall(func_pattern, content, re.MULTILINE)
    if funcs:
        sigs = []
        for name, params, ret_type in funcs[:20]:
            # 清理参数：只保留参数名和类型注解，去掉 self/cls
            params_clean = params.strip()
            if params_clean.startswith('self'):
                params_clean = params_clean[4:].lstrip(',').strip()
            elif params_clean.startswith('cls'):
                params_clean = params_clean[3:].lstrip(',').strip()
            # 如果参数太长，截断
            if len(params_clean) > 80:
                params_clean = params_clean[:80] + '...'
            sig = f"{name}({params_clean})"
            if ret_type:
                sig += f" -> {ret_type}"
            sigs.append(sig)
        parts.append(f"方法: {'; '.join(sigs)}")

    # 5. 提取类级 docstring（第一个类的方法）
    class_docs = re.findall(r'class\s+\w+[^:]*:\s*(?:"""(.*?)"""|\'\'\'(.*?)\'\'\')', content, re.DOTALL)
    for cd in class_docs[:3]:
        doc = (cd[0] or cd[1] or '').strip()
        if doc:
            parts.append(f"类说明: {doc[:200]}")

    # 6. 提取常量/配置定义（大写变量）
    constants = re.findall(r'^([A-Z_][A-Z_0-9]+)\s*=\s*(.+?)(?:\s*#.*)?$', content, re.MULTILINE)
    if constants:
        const_names = [name for name, _ in constants[:10]]
        parts.append(f"常量: {', '.join(const_names)}")

    return '\n'.join(parts)


def _extract_js_ts_metadata(content: str) -> str:
    """从 JS/TS 文件中提取结构化元数据"""
    parts = []

    # 1. 提取 import/require 语句
    imports = re.findall(r'^(?:import\s+.+|const\s+\{?\s*\w+.*\}?\s*=\s*require\s*\(.+\))', content, re.MULTILINE)
    if imports:
        seen = set()
        clean = []
        for imp in imports:
            imp = imp.strip()[:100]
            if imp not in seen and len(seen) < 15:
                seen.add(imp)
                clean.append(imp)
        if clean:
            parts.append(f"依赖: {', '.join(clean[:10])}")

    # 2. 提取文件头注释
    head_comment = re.match(r'^(?:/\*\*(.*?)\*/|//\s*(.+))', content, re.DOTALL)
    if head_comment:
        comment = (head_comment.group(1) or head_comment.group(2) or '').strip()
        # 清理 JSDoc 的 * 前缀
        comment = re.sub(r'^\s*\*\s?', '', comment, flags=re.MULTILINE).strip()
        if comment:
            parts.append(f"模块说明: {comment[:300]}")

    # 3. 提取类定义
    classes = re.findall(r'(?:export\s+)?(?:default\s+)?class\s+(\w+)(?:\s+extends\s+(\w+))?', content)
    if classes:
        class_info = [f"{name}" + (f" extends {base}" if base else "") for name, base in classes[:10]]
        parts.append(f"类: {', '.join(class_info)}")

    # 4. 提取函数定义（多种语法形式）
    funcs = []
    # function name()
    funcs += re.findall(r'(?:export\s+)?(?:async\s+)?function\s+(\w+)\s*\(([^)]*)\)', content)
    # const name = () => 或 const name = function()
    funcs += re.findall(r'(?:export\s+)?const\s+(\w+)\s*=\s*(?:async\s+)?(?:\([^)]*\)|\w+)\s*=>', content)
    # method() {} 形式
    funcs += re.findall(r'(?:async\s+)?(\w+)\s*\([^)]*\)\s*\{', content)

    if funcs:
        seen = set()
        sigs = []
        for item in funcs[:20]:
            name = item[0] if isinstance(item, tuple) else item
            if name not in seen and not name.startswith('_'):
                seen.add(name)
                sigs.append(name)
        if sigs:
            parts.append(f"方法: {', '.join(sigs[:15])}")

    # 5. 提取 interface/type 定义（TS）
    interfaces = re.findall(r'(?:export\s+)?(?:interface|type)\s+(\w+)', content)
    if interfaces:
        parts.append(f"类型: {', '.join(interfaces[:10])}")

    return '\n'.join(parts)


def _extract_java_metadata(content: str) -> str:
    """从 Java 文件中提取结构化元数据"""
    parts = []

    # 1. package 和 import
    pkg = re.search(r'^package\s+([\w.]+)', content, re.MULTILINE)
    if pkg:
        parts.append(f"包: {pkg.group(1)}")

    imports = re.findall(r'^import\s+([\w.]+(?:\.\*)?)', content, re.MULTILINE)
    if imports:
        parts.append(f"依赖: {', '.join(imports[:10])}")

    # 2. 类定义
    classes = re.findall(r'(?:public|private|protected)?\s*(?:abstract\s+)?class\s+(\w+)(?:\s+extends\s+(\w+))?(?:\s+implements\s+([\w,\s]+))?', content)
    if classes:
        for name, ext, impl in classes[:5]:
            info = name
            if ext:
                info += f" extends {ext}"
            if impl:
                info += f" implements {impl.strip()}"
            parts.append(f"类: {info}")

    # 3. 方法签名
    methods = re.findall(r'(?:public|private|protected)\s+(?:static\s+)?(\w+(?:<[^>]+>)?)\s+(\w+)\s*\(([^)]*)\)', content)
    if methods:
        sigs = [f"{ret} {name}({params.strip()[:60]})" for ret, name, params in methods[:15]]
        parts.append(f"方法: {'; '.join(sigs)}")

    return '\n'.join(parts)


def _extract_go_metadata(content: str) -> str:
    """从 Go 文件中提取结构化元数据"""
    parts = []

    # package
    pkg = re.search(r'^package\s+(\w+)', content, re.MULTILINE)
    if pkg:
        parts.append(f"包: {pkg.group(1)}")

    # imports
    imports = re.findall(r'"([^"]+)"', content[:1000])  # 只扫描前 1000 字符
    if imports:
        parts.append(f"依赖: {', '.join(imports[:10])}")

    # 函数
    funcs = re.findall(r'func\s+(?:\(\w+\s+\*?\w+\)\s+)?(\w+)\s*\(([^)]*)\)', content)
    if funcs:
        sigs = [f"{name}({params.strip()[:60]})" for name, params in funcs[:15]]
        parts.append(f"方法: {', '.join(sigs)}")

    # struct/interface
    types = re.findall(r'type\s+(\w+)\s+(?:struct|interface)', content)
    if types:
        parts.append(f"类型: {', '.join(types[:10])}")

    return '\n'.join(parts)


def _extract_generic_metadata(content: str, ext: str) -> str:
    """通用的非代码文件元数据提取（YAML/TOML/SQL/Shell 等）"""
    parts = []

    # 提取文件头注释（# 开头）
    comments = re.findall(r'^#\s*(.+)', content, re.MULTILINE)
    if comments:
        header = ' '.join(comments[:5])
        parts.append(f"说明: {header[:300]}")

    # YAML/TOML：提取顶级 key
    if ext in ('.yml', '.yaml', '.toml', '.ini', '.cfg', '.conf'):
        keys = re.findall(r'^(\w[\w.-]*)\s*[:=]', content, re.MULTILINE)
        if keys:
            parts.append(f"配置项: {', '.join(keys[:15])}")

    # SQL：提取表名和操作
    if ext == '.sql':
        tables = re.findall(r'(?:FROM|INTO|UPDATE|JOIN|TABLE)\s+(\w+)', content, re.IGNORECASE)
        if tables:
            parts.append(f"涉及表: {', '.join(set(tables)[:10])}")

    # Shell：提取命令
    if ext in ('.sh', '.bash', '.zsh'):
        cmds = re.findall(r'^(\w+(?:\s+-\w+)*)', content, re.MULTILINE)
        if cmds:
            parts.append(f"主要命令: {', '.join(cmds[:10])}")

    return '\n'.join(parts)


def _is_code_file(ext: str) -> bool:
    """判断是否为代码文件"""
    return ext in _CODE_EXTS


def generate_file_summary(file_path: str, content: str, client: OpenAI, model: str) -> str:
    """
    为文件生成摘要，用于第一层索引
    
    混合策略（方案3）：
    - 代码文件：提取结构化元数据（imports/docstring/签名），零 token 消耗
    - 非代码文件：用 LLM 生成语义摘要
    - 降级：结构化提取结果太短时，降级到 LLM
    """
    ext = Path(file_path).suffix.lower()
    file_name = Path(file_path).name
    summary_text = ''
    is_code = _is_code_file(ext)

    if is_code:
        # ===== 代码文件：结构化提取（零 token） =====
        if ext == '.py':
            summary_text = _extract_python_metadata(content)
        elif ext in ('.js', '.ts', '.tsx', '.jsx'):
            summary_text = _extract_js_ts_metadata(content)
        elif ext == '.java':
            summary_text = _extract_java_metadata(content)
        elif ext == '.go':
            summary_text = _extract_go_metadata(content)
        else:
            summary_text = _extract_generic_metadata(content, ext)

        # 添加文件路径前缀
        if summary_text:
            summary_text = f"文件: {file_path}\n{summary_text}"

        # 如果提取结果太短（< 50 字符），说明文件结构不清晰，降级到 LLM
        if len(summary_text.strip()) < 50:
            logger.info(f"代码文件 {file_path} 结构化提取结果太短({len(summary_text)}字符)，降级到 LLM")
            summary_text = ''  # 清空，走下面的 LLM 降级
    else:
        # ===== 非代码文件：直接用 LLM =====
        logger.info(f"非代码文件，将使用 LLM 生成摘要: {file_path} (ext={ext}, content_len={len(content)})")

    # 如果结构化提取已完成，直接返回（零 token）
    if summary_text:
        logger.debug(f"结构化摘要（零 token）: {file_path}")
        return summary_text

    # ===== LLM 降级：非代码文件 或 结构化提取失败 =====
    content_preview = content[:800]
    prompt = f"""为以下文件生成简短摘要（不超过100字）：
文件路径: {file_path}
内容预览:
{content_preview}

请用一句话描述这个文件的主要功能和用途。"""

    try:
        logger.info(f"调用 LLM 生成摘要: {file_path} (model={model}, content_preview_len={len(content_preview)})")
        response = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=1000,
        )
        result = response.choices[0].message.content
        if not result:
            raise ValueError("LLM 返回空内容")

        summary = result.strip()
        summary = re.sub(r'\s+', ' ', summary)

        if not summary:
            raise ValueError("LLM 返回空白内容")

        logger.info(f"LLM 摘要成功: {file_path} -> {summary[:80]}")
        return f"文件: {file_path}\n{summary}"
    except Exception as e:
        logger.warning(f"LLM 摘要生成失败 {file_path}: {e}")
        # 最终降级：使用文件名 + 内容前 200 字符
        fallback = f"文件: {file_path}\n{file_name} - {ext}文件\n{content[:200]}"
        logger.info(f"使用 fallback 摘要: {file_path} (len={len(fallback)})")
        return fallback


def build_index(repo_id: int, repo_name: str, repo_path: str, reindex: bool = True, mode: str = 'full', progress_callback=None):
    """
    构建两层代码库索引
    
    第一层：文件摘要索引（用于粗粒度定位）
    第二层：代码块索引（用于精确搜索）
    
    Args:
        repo_id: 仓库ID
        repo_name: 仓库名称（用于表名）
        repo_path: 仓库路径
        reindex: 是否重新索引（默认清空已有索引）
        mode: 索引模式 - 'full' 全量索引，'incremental' 增量索引
        progress_callback: 进度回调函数 callback(progress: int, message: str)
    
    Returns:
        dict: 包含文件数、分块数、状态等信息
    """
    def _report_progress(progress, message):
        if progress_callback:
            progress_callback(progress, message)
    
    try:
        # repo_name 会被拼进向量表名（data_code_summaries_{name} 等），
        # 建表/清空表都走 f-string，必须先过白名单。
        # 放在路径校验之前：非法名不产生任何文件系统访问。
        if not is_valid_repo_name(repo_name):
            raise ValueError(
                f"非法仓库名 {repo_name!r}：只允许字母、数字、下划线、连字符，长度 1-64"
            )

        _report_progress(2, '验证仓库路径...')
        logger.info(f"开始构建两层索引: {repo_name} ({repo_path}), 模式: {mode}")

        # 验证路径存在
        path = Path(repo_path)
        if not path.exists():
            raise ValueError(f"仓库路径不存在: {repo_path}")
        if not path.is_dir():
            raise ValueError(f"路径不是目录: {repo_path}")

        _report_progress(4, '读取配置参数...')

        # 从配置获取参数
        chunk_lines = current_app.config.get('CODE_INDEX_CHUNK_LINES', 100)
        chunk_lines_overlap = current_app.config.get('CODE_INDEX_CHUNK_LINES_OVERLAP', 10)
        max_chars = current_app.config.get('CODE_INDEX_MAX_CHARS', 1500)
        supported_exts = current_app.config.get('CODE_INDEX_SUPPORTED_EXTS', ['.py', '.js', '.ts', '.md'])
        exclude_patterns = current_app.config.get('CODE_INDEX_EXCLUDE_PATTERNS', ['.git', '__pycache__', 'node_modules'])

        _report_progress(6, '初始化 Embedding 模型和 LLM...')
        # 初始化 Embedding 模型（统一使用 EMBEDDING_* 配置）
        embed_api_base = current_app.config.get('EMBEDDING_BASE_URL', 'http://localhost:11434/v1')
        embed_api_key = current_app.config.get('EMBEDDING_API_KEY', 'ollama')
        embed_model = current_app.config.get('EMBEDDING_MODEL', 'qwen3-embedding:8b')

        # 移除 /v1 后缀（OllamaEmbedding 不需要）
        embed_base_url = embed_api_base.rstrip('/').replace('/v1', '')

        embed_model_instance = OllamaEmbedding(
            model_name=embed_model,
            base_url=embed_base_url,
            api_key=embed_api_key,
        )
        Settings.embed_model = embed_model_instance

        # 初始化 OpenAI 客户端（用于生成文件摘要，复用主 LLM 配置）
        summary_client = OpenAI(
            api_key=current_app.config.get('OPENAI_API_KEY'),
            base_url=current_app.config.get('OPENAI_BASE_URL'),
        )
        summary_model = current_app.config.get('OPENAI_MODEL')

        _report_progress(8, '准备代码分割器...')
        # 代码分割器不再挂到全局 Settings.text_splitter，而是在 _split_documents 里
        # 按文件扩展名逐个构造并缓存。原因见 _split_documents 的 docstring：
        # Settings.transformations 首次访问即固化，全局切换 node_parser 不生效。

        # 增量索引模式
        if mode == 'incremental' and not reindex:
            _report_progress(10, '扫描文件变化...')
            files_to_index, files_to_delete, files_skipped = scan_files_for_incremental(
                repo_id, repo_path, supported_exts, exclude_patterns
            )
            
            _report_progress(12, f'发现 {len(files_to_index)} 个新增/修改文件, {len(files_to_delete)} 个删除文件')
            
            # 删除已移除文件的向量
            if files_to_delete:
                delete_indexed_files(repo_id, repo_name, files_to_delete)
            
            # 删除要重新索引的文件的旧向量（避免重复）
            files_to_reindex_paths = [f['file_path'] for f in files_to_index]
            if files_to_reindex_paths:
                delete_indexed_files(repo_id, repo_name, files_to_reindex_paths)
            
            # 如果没有需要索引的文件
            if not files_to_index:
                _report_progress(100, '没有文件需要索引')
                return {
                    'status': 'success',
                    'repo_name': repo_name,
                    'file_count': 0,
                    'chunk_count': 0,
                    'sanitized_count': 0,
                    'mode': 'incremental',
                    'files_added': 0,
                    'files_modified': len(files_to_index),
                    'files_deleted': len(files_to_delete),
                    'files_skipped': len(files_skipped)
                }
            
            # 读取需要索引的文件
            _report_progress(14, '读取需要索引的文件...')
            documents = []
            for file_info in files_to_index:
                full_path = os.path.join(repo_path, file_info['file_path'])
                try:
                    with open(full_path, 'r', encoding='utf-8', errors='ignore') as f:
                        content = f.read()
                    
                    doc = Document(
                        text=content,
                        metadata={
                            'repo': repo_name,
                            'file_path': file_info['file_path'],
                            'file_name': os.path.basename(file_info['file_path'])
                        }
                    )
                    documents.append(doc)
                except Exception as e:
                    logger.warning(f"无法读取文件 {full_path}: {e}")
            
            if not documents:
                _report_progress(100, '没有有效的文件内容')
                return {
                    'status': 'success',
                    'repo_name': repo_name,
                    'file_count': 0,
                    'chunk_count': 0,
                    'sanitized_count': 0,
                    'mode': 'incremental',
                    'files_added': 0,
                    'files_modified': len(files_to_index),
                    'files_deleted': len(files_to_delete),
                    'files_skipped': len(files_skipped)
                }
        else:
            # 全量索引模式
            _report_progress(10, '读取代码文件...')
            # 读取代码文件
            reader = SimpleDirectoryReader(
                input_dir=repo_path,
                recursive=True,
                required_exts=supported_exts,
                exclude_hidden=True,
                exclude=exclude_patterns,
            )
            documents = reader.load_data()

            # 全量模式同样要登记 IndexedFile（相对路径 + SHA256）。
            # 此前只有增量分支写这张表，导致两个后果：
            #   1. 全量之后首次增量时表是空的，所有文件被判为"新增"，
            #      旧向量未删又写一遍新的 —— 向量重复堆积；
            #   2. /stats 接口的 total_files 取自 IndexedFile.count()，恒为 0。
            # 扫描结果只用于取 hash/size/mtime，实际登记范围以读到内容的文件为准。
            scanned_files = _scan_repo_files(repo_path, supported_exts, exclude_patterns)

            files_to_index = []
            files_to_delete = []
            files_skipped = []

        if not documents:
            raise ValueError("未找到符合条件的代码文件")

        logger.info(f"读取到 {len(documents)} 个文件")
        _report_progress(15, f'读取到 {len(documents)} 个文件，正在清理敏感内容...')

        # 清理敏感内容
        sanitized_documents = []
        sanitized_count = 0

        for doc in documents:
            original_text = doc.text
            cleaned_text = sanitize_sensitive_content(original_text)

            # 统一 file_path 为相对仓库根目录的形式（全量模式产出的是绝对路径）。
            # 必须在这里、写入向量表之前完成：检索与增量删除都靠 metadata 里的
            # file_path 关联两层与定位旧向量，绝对/相对混用会让它们全部失效。
            # file_name 同步用相对路径的 basename，避免绝对路径残留。
            rel_path = _relative_file_path(repo_path, doc.metadata.get('file_path', ''))

            if cleaned_text != original_text:
                sanitized_count += 1
                # 创建新的 Document 对象
                new_doc = Document(
                    text=cleaned_text,
                    metadata={
                        **doc.metadata,
                        'repo': repo_name,
                        'file_path': rel_path,
                        'file_name': os.path.basename(rel_path) if rel_path else doc.metadata.get('file_name', ''),
                    }
                )
                sanitized_documents.append(new_doc)
            else:
                # 添加 repo 元数据
                doc.metadata['repo'] = repo_name
                doc.metadata['file_path'] = rel_path
                doc.metadata['file_name'] = os.path.basename(rel_path) if rel_path else doc.metadata.get('file_name', '')
                sanitized_documents.append(doc)

        logger.info(f"清理了 {sanitized_count} 个文件中的敏感信息")
        _report_progress(18, f'清理了 {sanitized_count} 个文件中的敏感信息，正在连接数据库...')

        # 获取数据库连接配置
        db_host = current_app.config.get('CODE_INDEX_DB_HOST', 'localhost')
        db_port = current_app.config.get('CODE_INDEX_DB_PORT', 5432)
        db_user = current_app.config.get('CODE_INDEX_DB_USER', 'postgres')
        db_password = current_app.config.get('CODE_INDEX_DB_PASSWORD', 'postgres')
        db_name = current_app.config.get('CODE_INDEX_DB_NAME', 'flask_chat')

        _report_progress(19, '创建两层向量存储...')
        
        # 第一层：文件摘要表
        summaries_table_name = f"code_summaries_{repo_name}"
        summaries_vector_store = PGVectorStore.from_params(
            database=db_name,
            host=db_host,
            port=str(db_port),
            user=db_user,
            password=db_password,
            table_name=summaries_table_name,
            embed_dim=4096,
        )
        
        # 第二层：代码块表
        chunks_table_name = f"code_chunks_{repo_name}"
        chunks_vector_store = PGVectorStore.from_params(
            database=db_name,
            host=db_host,
            port=str(db_port),
            user=db_user,
            password=db_password,
            table_name=chunks_table_name,
            embed_dim=4096,
        )

        # 如果重新索引，先清空表
        if reindex:
            logger.info(f"重新索引模式，将清空表: data_{summaries_table_name}, data_{chunks_table_name}")
            try:
                import psycopg2
                conn = psycopg2.connect(
                    host=db_host, port=db_port, user=db_user,
                    password=db_password, database=db_name
                )
                cursor = conn.cursor()
                
                # 清空摘要表
                actual_summaries_table = f"data_{summaries_table_name}"
                cursor.execute(f"TRUNCATE TABLE {actual_summaries_table}")
                
                # 清空代码块表
                actual_chunks_table = f"data_{chunks_table_name}"
                cursor.execute(f"TRUNCATE TABLE {actual_chunks_table}")
                
                conn.commit()
                cursor.close()
                conn.close()
                logger.info("已清空旧索引数据")
            except Exception as e:
                logger.warning(f"清空旧数据失败: {e}")

        summaries_storage_context = StorageContext.from_defaults(vector_store=summaries_vector_store)
        chunks_storage_context = StorageContext.from_defaults(vector_store=chunks_vector_store)

        # ========== 第一层：生成文件摘要索引 ==========
        _report_progress(20, '生成文件摘要...')
        logger.info("开始生成文件摘要（第一层索引）...")
        
        summary_documents = []
        for i, doc in enumerate(sanitized_documents):
            file_path = doc.metadata.get('file_path', 'unknown')
            
            # 生成摘要
            summary_text = generate_file_summary(file_path, doc.text, summary_client, summary_model)
            
            # 创建摘要文档
            summary_doc = Document(
                text=summary_text,
                metadata={
                    'repo': repo_name,
                    'file_path': file_path,
                    'file_name': doc.metadata.get('file_name', ''),
                    'layer': 'summary',
                }
            )
            summary_documents.append(summary_doc)
            
            # 更新进度 (20% - 35%)
            if (i + 1) % 5 == 0 or i == len(sanitized_documents) - 1:
                progress = 20 + int((i + 1) / len(sanitized_documents) * 15)
                _report_progress(progress, f'已生成 {i + 1}/{len(sanitized_documents)} 个文件摘要')
        
        # 构建第一层索引
        _report_progress(35, '构建文件摘要索引...')

        # 摘要是短文本而非代码，用 SentenceSplitter 显式切分。
        # 不走 VectorStoreIndex.from_documents —— 那依赖全局 Settings.transformations，
        # 该属性首次访问即固化，无法在两层之间可靠切换（见 _split_documents docstring）。
        from llama_index.core.node_parser import SentenceSplitter
        summary_splitter = SentenceSplitter(chunk_size=512, chunk_overlap=50)
        summary_nodes = summary_splitter.get_nodes_from_documents(summary_documents)

        summaries_index = VectorStoreIndex(
            nodes=summary_nodes,
            storage_context=summaries_storage_context,
            show_progress=False,
        )

        logger.info(
            f"第一层索引完成: {len(summary_documents)} 个文件摘要 → {len(summary_nodes)} 个 node"
        )

        # ========== 第二层：生成代码块索引 ==========
        _report_progress(40, '开始构建代码块索引...')
        logger.info("开始构建代码块索引（第二层索引）...")

        # 为每个文档打上 layer 标记（检索期区分两层，增量删除按 file_path 定位）
        chunk_documents = [
            Document(text=doc.text, metadata={**doc.metadata, 'layer': 'chunk'})
            for doc in sanitized_documents
        ]

        # 先建空索引，随后所有批次统一用 insert_nodes 写入**已切分好的 node**。
        # ⚠️ 必须传 node 而非 Document：insert_nodes 不做任何切分，
        #    传 Document 会让整篇文档原样入库。此前的缺陷正是如此 ——
        #    文件数超过首批（batch_size）的仓库，第 11 个文件起整文件变成单条向量，
        #    一个 20000 字符的 markdown 只产生 1 个 node，相似度被整篇稀释。
        chunks_index = VectorStoreIndex(
            nodes=[],
            storage_context=chunks_storage_context,
            show_progress=False,
        )

        # 按文件分批：每批用 _split_documents 切成 node 再 insert_nodes，保留进度回调。
        # _split_documents 按扩展名选 CodeSplitter（tree-sitter 语法感知）或 SentenceSplitter，
        # 保证每个文件都被真正切分，不会因批次位置不同而漏切。
        batch_size = max(10, len(chunk_documents) // 10)
        total_batches = (len(chunk_documents) + batch_size - 1) // batch_size
        processed = 0
        total_chunk_nodes = 0
        # 每个文件产生的代码块数，用于登记 IndexedFile.chunk_count
        # （此前该字段建了却从未写入，恒为 0）
        chunk_count_by_file: Dict[str, int] = {}

        for i in range(total_batches):
            start_idx = i * batch_size
            end_idx = min(start_idx + batch_size, len(chunk_documents))
            batch = chunk_documents[start_idx:end_idx]

            batch_nodes = _split_documents(
                batch, chunk_lines, chunk_lines_overlap, max_chars
            )
            for node in batch_nodes:
                fp = node.metadata.get('file_path', '')
                chunk_count_by_file[fp] = chunk_count_by_file.get(fp, 0) + 1

            chunks_index.insert_nodes(batch_nodes)
            total_chunk_nodes += len(batch_nodes)
            processed += len(batch)

            # 更新进度 (40% - 95%)
            progress = 40 + int((processed / len(chunk_documents)) * 55)
            _report_progress(progress, f'已处理 {processed}/{len(chunk_documents)} 个文件的代码块')

        logger.info(
            f"第二层索引完成: {len(chunk_documents)} 个文件 → {total_chunk_nodes} 个代码块 node"
        )

        _report_progress(98, '两层索引构建完成，正在保存...')

        # 获取索引统计
        actual_summaries_table = f"data_{summaries_table_name}"
        actual_chunks_table = f"data_{chunks_table_name}"
        
        try:
            import psycopg2
            conn = psycopg2.connect(
                host=db_host,
                port=db_port,
                user=db_user,
                password=db_password,
                database=db_name
            )
            cursor = conn.cursor()
            
            # 统计文件摘要数
            cursor.execute(f"SELECT COUNT(*) FROM {actual_summaries_table}")
            num_summaries = cursor.fetchone()[0]
            
            # 统计代码块数
            cursor.execute(f"SELECT COUNT(*) FROM {actual_chunks_table}")
            num_chunks = cursor.fetchone()[0]
            
            cursor.close()
            conn.close()
            logger.info(f"两层索引完成: {num_summaries} 个文件摘要, {num_chunks} 个代码块")
        except Exception as e:
            logger.warning(f"无法获取索引统计: {e}")
            num_summaries = len(sanitized_documents)
            num_chunks = len(sanitized_documents) * 5  # 估算

        logger.info(f"两层索引构建完成: {len(sanitized_documents)} 个文件, {num_summaries} 个摘要, {num_chunks} 个代码块")

        # 登记 IndexedFile（两种模式都要做，理由见 _upsert_indexed_files docstring）
        #
        # 两种模式共用同一条过滤规则：只登记**真正入库**的文件。
        # 读取失败的文件不会进 sanitized_documents，若照候选列表全量登记，
        # 下次增量会因 hash 命中而跳过它 —— 该文件就永远进不了索引。
        indexed_rel_paths = {
            doc.metadata.get('file_path', '') for doc in sanitized_documents
        }

        if mode == 'incremental' and not reindex:
            # 增量模式：files_to_index 已是含 hash 的 file_info 列表（相对路径）
            candidates = files_to_index
        else:
            # 全量模式：扫描结果含 hash/size/mtime，按相对路径索引
            candidates = list(scanned_files.values())

        files_to_register = [
            info for info in candidates
            if info['file_path'] in indexed_rel_paths
        ]

        registered = _upsert_indexed_files(repo_id, files_to_register, chunk_count_by_file)
        logger.info(f"已登记/更新 {registered} 条 IndexedFile 记录 (mode={mode})")

        return {
            'status': 'success',
            'repo_name': repo_name,
            'file_count': len(sanitized_documents),
            'summary_count': num_summaries,
            'chunk_count': num_chunks,
            'sanitized_count': sanitized_count,
            'mode': mode,
            'files_added': len([f for f in files_to_index if f not in [skip for skip in files_skipped]]),
            'files_modified': len(files_to_index),
            'files_deleted': len(files_to_delete),
            'files_skipped': len(files_skipped)
        }

    except Exception as e:
        if str(e) == '用户取消了索引任务':
            logger.info("索引构建被用户取消")
        else:
            logger.error(f"两层索引构建失败: {e}", exc_info=True)
        return {
            'status': 'error',
            'repo_name': repo_name,
            'error': str(e),
        }


def delete_index(repo_name: str) -> dict:
    """
    删除代码库的两层索引
    
    Args:
        repo_name: 仓库名称
    
    Returns:
        dict: 删除结果
    """
    try:
        from sqlalchemy import create_engine, text

        # repo_name 直接拼进 DROP TABLE 的表名，注入后果最严重，必须先过白名单。
        # 放在建 engine 之前，非法输入不产生任何数据库连接。
        if not is_valid_repo_name(repo_name):
            raise ValueError(
                f"非法仓库名 {repo_name!r}：只允许字母、数字、下划线、连字符"
            )

        # 获取数据库连接配置
        db_host = current_app.config.get('CODE_INDEX_DB_HOST', 'localhost')
        db_port = current_app.config.get('CODE_INDEX_DB_PORT', 5432)
        db_user = current_app.config.get('CODE_INDEX_DB_USER', 'postgres')
        db_password = current_app.config.get('CODE_INDEX_DB_PASSWORD', 'postgres')
        db_name = current_app.config.get('CODE_INDEX_DB_NAME', 'flask_chat')

        # 构建数据库 URL
        db_url = f"postgresql+psycopg2://{db_user}:{db_password}@{db_host}:{db_port}/{db_name}"

        engine = create_engine(db_url)

        # 删除两个表
        summaries_table = f"data_code_summaries_{repo_name}"
        chunks_table = f"data_code_chunks_{repo_name}"

        with engine.connect() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {summaries_table}"))
            conn.execute(text(f"DROP TABLE IF EXISTS {chunks_table}"))
            conn.commit()

        logger.info(f"已删除两层索引表: {summaries_table}, {chunks_table}")

        return {
            'status': 'success',
            'repo_name': repo_name,
        }

    except Exception as e:
        logger.error(f"删除索引失败: {e}", exc_info=True)
        return {
            'status': 'error',
            'repo_name': repo_name,
            'error': str(e),
        }
