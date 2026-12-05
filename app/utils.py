"""
通用工具函数：被多个模块共享的辅助逻辑
"""
import re

# 仓库名白名单：字母/数字/下划线/连字符，长度 1-64。
# 仓库名会被直接拼进向量表名（data_code_summaries_{name} / data_code_chunks_{name}），
# 表名位置无法参数化绑定，因此必须靠字符集白名单挡住 SQL 注入。
# 现有仓库名（code_index / ai_research / rag_skill）均符合此规则。
_REPO_NAME_PATTERN = re.compile(r'^[A-Za-z0-9_-]{1,64}$')


def is_valid_repo_name(name) -> bool:
    """校验仓库名是否可安全用于拼接 SQL 表名。"""
    return bool(name) and isinstance(name, str) and bool(_REPO_NAME_PATTERN.match(name))


def assert_valid_repo_name(name) -> str:
    """校验仓库名，非法则抛 ValueError。

    所有把 repo_name 拼进 SQL 表名的代码路径都必须先过这一关。
    """
    if not is_valid_repo_name(name):
        raise ValueError(
            f"非法仓库名 {name!r}：只允许字母、数字、下划线、连字符，长度 1-64"
        )
    return name


def estimate_tokens(text):
    """粗略估算 token 数（中文约 1.5 token/字，英文约 0.25 token/字）"""
    if not text:
        return 0
    chinese_chars = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    other_chars = len(text) - chinese_chars
    return int(chinese_chars * 1.5 + other_chars * 0.25)
