import os
import json
from dotenv import load_dotenv

# ssrf_guard 只依赖标准库（ipaddress/logging/socket/urlparse），
# 且 app/services/__init__.py 为空，故此导入不会造成循环依赖。
from app.services.ssrf_guard import parse_allowed_hosts

load_dotenv()


class Config:
    SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "dev-secret")
    SQLALCHEMY_DATABASE_URI = os.getenv("DATABASE_URL")
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # OpenAI / Ollama LLM
    OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
    OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o")
    AVAILABLE_MODELS = [m.strip() for m in os.getenv("AVAILABLE_MODELS", "Qwen3.7-Max").split(",")]
    MAX_CONTEXT_TOKENS = int(os.getenv("MAX_CONTEXT_TOKENS", "4000"))

    # Ollama / Embedding
    OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    EMBEDDING_BASE_URL = os.getenv("EMBEDDING_BASE_URL", os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1"))
    EMBEDDING_API_KEY = os.getenv("EMBEDDING_API_KEY", "ollama")
    EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "qwen3-embedding:8b")
    EMBEDDING_DIM = int(os.getenv("EMBEDDING_DIM", "4096"))

    # RAG
    CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "500"))
    CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", "50"))
    RAG_TOP_K = int(os.getenv("RAG_TOP_K", "5"))
    RAG_HYBRID_ENABLED = os.getenv("RAG_HYBRID_ENABLED", "true").lower() == "true"
    RAG_BM25_WEIGHT = float(os.getenv("RAG_BM25_WEIGHT", "0.3"))
    RAG_VECTOR_WEIGHT = float(os.getenv("RAG_VECTOR_WEIGHT", "0.7"))
    # RRF（Reciprocal Rank Fusion）平滑常数，经典取值 60。
    # 越大则头部名次优势越弱、两路分歧时越"民主"；越小越接近赢者通吃。
    RAG_RRF_K = int(os.getenv("RAG_RRF_K", "60"))
    # BM25 全量倒排索引的语料上限（chunk 数）。超过则本次跳过词法召回、
    # 退化为纯向量：建索引是纯 CPU 密集，eventlet greenlet 没有让出点，
    # 语料过大时会把 hub 饿死、拖住整个进程的 WebSocket。0 = 不限制。
    RAG_BM25_MAX_CHUNKS = int(os.getenv("RAG_BM25_MAX_CHUNKS", "20000"))
    RAG_QUERY_REWRITE_ENABLED = os.getenv("RAG_QUERY_REWRITE_ENABLED", "false").lower() == "true"
    RAG_RERANK_ENABLED = os.getenv("RAG_RERANK_ENABLED", "false").lower() == "true"

    # Files
    UPLOAD_FOLDER = os.getenv("UPLOAD_FOLDER", "uploads")
    IMAGE_UPLOAD_FOLDER = os.getenv("IMAGE_UPLOAD_FOLDER", "uploads/images")
    MAX_CONTENT_LENGTH = int(os.getenv("MAX_CONTENT_LENGTH", str(50 * 1024 * 1024)))

    # Tools
    WEB_SEARCH_ENABLED = os.getenv("WEB_SEARCH_ENABLED", "false").lower() == "true"
    WEB_SEARCH_PROVIDER = os.getenv("WEB_SEARCH_PROVIDER", "duckduckgo")
    CODE_EXEC_ENABLED = os.getenv("CODE_EXEC_ENABLED", "true").lower() == "true"
    CODE_EXEC_TIMEOUT = int(os.getenv("CODE_EXEC_TIMEOUT", "10"))

    # ===== 沙箱（execute_code / run_shell 的进程内降权隔离）=====
    # 详见 app/services/sandbox.py 的模块 docstring，含每项手段的原理与平台限制。
    #
    # 为什么必须有：若子进程继承完整 os.environ，`import os; os.environ[...]`
    # 就能直接读出 OPENAI_API_KEY / DATABASE_URL / FLASK_SECRET_KEY 等密钥，
    # 而 "os.environ" 根本不在旧的 forbidden 子串黑名单里，黑名单挡不住。
    SANDBOX_ENABLED = os.getenv("SANDBOX_ENABLED", "true").lower() == "true"
    # CPU 时间上限（秒）。由内核按 CPU 时间记账并发 SIGXCPU，
    # 这是 subprocess 墙钟 timeout 之外唯一能治 CPU 密集的手段 —— timeout 只是
    # "不再等"，线程/进程仍在跑（见 _execute_with_timeout 的 shutdown(wait=False)）。
    SANDBOX_CPU_SECONDS = int(os.getenv("SANDBOX_CPU_SECONDS", "10"))
    # 单文件写入上限（KB），默认 20MB，防写爆磁盘。
    SANDBOX_FSIZE_KB = int(os.getenv("SANDBOX_FSIZE_KB", str(20 * 1024)))
    # 可同时打开的 fd 数，防句柄耗尽。
    SANDBOX_NOFILE = int(os.getenv("SANDBOX_NOFILE", "256"))
    # 墙钟超时（秒）。与 CPU 上限互补：CPU 限不住网络等待这类阻塞。
    SANDBOX_TIMEOUT = float(os.getenv("SANDBOX_TIMEOUT", "30"))
    # 输出截断长度，防止大输出撑爆 LLM 上下文与日志。
    SANDBOX_OUTPUT_LIMIT = int(os.getenv("SANDBOX_OUTPUT_LIMIT", "4000"))
    # run_shell 允许的命令（逗号分隔）。留空则用 sandbox.DEFAULT_SHELL_ALLOWLIST。
    # ⚠️ 绝不要把 sh/bash/zsh/curl/wget/ssh/sudo/eval 加进来 ——
    #    前几个能绕回任意命令执行，后几个能外传数据或提权；
    #    sandbox.SHELL_DENYLIST 也会二次拦截，但白名单本就不该放。
    SANDBOX_SHELL_ALLOWLIST = {
        c.strip()
        for c in os.getenv("SANDBOX_SHELL_ALLOWLIST", "").split(",")
        if c.strip()
    }
    SEARCH_MAX_RESULTS = int(os.getenv("SEARCH_MAX_RESULTS", "5"))
    TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "")

    # API Key (安全认证)
    API_KEY = os.getenv("API_KEY", "")
    INPUT_FILTER_ENABLED = os.getenv("INPUT_FILTER_ENABLED", "true").lower() == "true"

    # Cache (响应优化)
    CACHE_ENABLED = os.getenv("CACHE_ENABLED", "true").lower() == "true"
    CACHE_TTL_HOURS = int(os.getenv("CACHE_TTL_HOURS", "1"))
    CACHE_MAX_SIZE = int(os.getenv("CACHE_MAX_SIZE", "1000"))
    
    # Redis 配置
    REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    REDIS_ENABLED = os.getenv("REDIS_ENABLED", "false").lower() == "true"

    # Retry (错误恢复)
    MAX_RETRIES = int(os.getenv("MAX_RETRIES", "3"))
    RETRY_DELAY_SECONDS = int(os.getenv("RETRY_DELAY_SECONDS", "2"))
    FALLBACK_MODEL = os.getenv("FALLBACK_MODEL", "")

    # 生成任务的断连宽限期（秒）。用户关掉浏览器 / 断网后，等这么久仍未重连，
    # 就停掉他名下还在跑的生成任务 —— 没人看的回复继续烧 token 毫无意义。
    #
    # ⚠️ 不能设成 0 来「断连立刻停」：前端 reconnectionAttempts=5 /
    #    reconnectionDelay=1000，刷新页面和网络抖动都会短暂断开，立刻停会误杀。
    #    <= 0 表示**完全关闭**该机制（断连后生成照常跑到底），不是「立即停」。
    GENERATION_DISCONNECT_GRACE_SECONDS = float(
        os.getenv("GENERATION_DISCONNECT_GRACE_SECONDS", "30")
    )

    # LangSmith
    LANGCHAIN_TRACING_V2 = os.getenv("LANGCHAIN_TRACING_V2", "false")
    LANGCHAIN_PROJECT = os.getenv("LANGCHAIN_PROJECT", "flask_chat")
    LANGCHAIN_API_KEY = os.getenv("LANGCHAIN_API_KEY", "")
    LANGCHAIN_ENDPOINT = os.getenv("LANGCHAIN_ENDPOINT", "https://api.smith.langchain.com")

    # Answer Verification
    VERIFY_ENABLED = os.getenv("VERIFY_ENABLED", "false").lower() == "true"
    VERIFY_MODEL = os.getenv("VERIFY_MODEL", "")

    # AI 免责声明：拼在每条 AI 回复末尾（见 app/middleware.py）
    #
    # ⚠️ 必须在这里定义。此前 middleware 读 os.getenv 而管理界面读写
    # current_app.config，两边不是同一份数据 —— 管理员在界面改了免责声明，
    # 接口返回成功、刷新也显示新值，但实际拼进回复的文案纹丝不动。
    # 现在 config 是唯一数据源：启动时从 env 取初值，运行时可被
    # POST /api/config/disclaimer 覆盖，middleware 每次都读 config。
    AI_DISCLAIMER_TEXT = os.getenv("AI_DISCLAIMER_TEXT", "").strip()

    # Knowledge Search (知识库检索工具)
    KNOWLEDGE_SEARCH_ENABLED = os.getenv("KNOWLEDGE_SEARCH_ENABLED", "false").lower() == "true"

    # Code Index (代码索引集成)
    CODE_INDEX_ENABLED = os.getenv("CODE_INDEX_ENABLED", "false").lower() == "true"

    # Code Editor (代码编辑工具 - AI 可直接读写代码文件)
    CODE_EDIT_SHELL_TIMEOUT = int(os.getenv("CODE_EDIT_SHELL_TIMEOUT", "30"))
    CODE_INDEX_DB_HOST = os.getenv("CODE_INDEX_DB_HOST", "localhost")
    CODE_INDEX_DB_PORT = int(os.getenv("CODE_INDEX_DB_PORT", "5432"))
    CODE_INDEX_DB_USER = os.getenv("CODE_INDEX_DB_USER", "postgres")
    CODE_INDEX_DB_PASSWORD = os.getenv("CODE_INDEX_DB_PASSWORD", "postgres")
    CODE_INDEX_DB_NAME = os.getenv("CODE_INDEX_DB_NAME", "postgres")
    CODE_INDEX_TOP_K = int(os.getenv("CODE_INDEX_TOP_K", "5"))

    # Code Index Builder (索引构建配置)
    CODE_INDEX_CHUNK_LINES = int(os.getenv("CODE_INDEX_CHUNK_LINES", "100"))
    CODE_INDEX_CHUNK_LINES_OVERLAP = int(os.getenv("CODE_INDEX_CHUNK_LINES_OVERLAP", "10"))
    CODE_INDEX_MAX_CHARS = int(os.getenv("CODE_INDEX_MAX_CHARS", "1500"))
    CODE_INDEX_SUPPORTED_EXTS = [ext.strip() for ext in os.getenv("CODE_INDEX_SUPPORTED_EXTS", ".py,.js,.ts,.tsx,.jsx,.java,.go,.rs,.cpp,.c,.h,.md,.txt,.json,.yaml,.yml").split(",")]
    CODE_INDEX_EXCLUDE_PATTERNS = [pattern.strip() for pattern in os.getenv("CODE_INDEX_EXCLUDE_PATTERNS", ".git,__pycache__,node_modules,venv,.venv,dist,build,*.pyc,.DS_Store").split(",")]

    # Skills System (技能系统)
    SKILLS_ENABLED = os.getenv("SKILLS_ENABLED", "true").lower() == "true"
    SKILLS_DIR = os.getenv("SKILLS_DIR", "skills")
    
    # MCP (Model Context Protocol)
    MCP_ENABLED = os.getenv("MCP_ENABLED", "false").lower() == "true"
    # MCP_SERVERS_CONFIG 为 JSON 字符串，结构: {"服务器名": {transport/command/args/env 或 url/headers}}
    MCP_SERVERS_CONFIG = {}
    _raw_mcp_servers = os.getenv("MCP_SERVERS_CONFIG", "").strip()
    if _raw_mcp_servers:
        try:
            MCP_SERVERS_CONFIG = json.loads(_raw_mcp_servers)
        except (json.JSONDecodeError, TypeError) as e:
            print(f"⚠️ MCP_SERVERS_CONFIG JSON 解析失败: {e}")

    # 是否允许非管理员用户自助添加 MCP 服务器（配置持久化到 mcp_servers 表）。
    # ⚠️ 即使开启，用户也只能添加 sse（远程 HTTP）类型；
    #    stdio 会 spawn 任意本地进程（等价 RCE），始终仅管理员可添加。
    MCP_ALLOW_USER_CUSTOM = os.getenv("MCP_ALLOW_USER_CUSTOM", "false").lower() == "true"

    # MCP 连接超时（秒）。三项分别对应 client_manager 里的同名模块级常量，
    # 由 create_app() 调 configure_mcp_timeouts() 注入 —— 连接跑在 MCP 专用
    # 事件循环线程上，那里没有 Flask app context，读不到 current_app。
    #
    # MCP_CONNECT_TIMEOUT: 等待单个服务器连上的总上限。原先硬编码 30s
    #   （range(300) 次 0.1s 轮询），超时后只 return False 而**不取消任务**，
    #   导致 stdio 的 npx/uvx 子进程变孤儿泄漏。现已改为超时即 cancel。
    # MCP_SSE_HTTP_TIMEOUT: sse_client 的 HTTP 操作超时。mcp 默认仅 **5s**，
    #   远端服务冷启动极易超时，且异常被 anyio 包成 ExceptionGroup 看不出原因。
    # MCP_SSE_READ_TIMEOUT: 等待下一个 SSE 事件的超时，即**空闲连接**存活上限，
    #   不是握手超时。调小会把正常空闲连接掐断，故保守沿用 mcp 默认 300s。
    MCP_CONNECT_TIMEOUT = float(os.getenv("MCP_CONNECT_TIMEOUT", "30"))
    MCP_SSE_HTTP_TIMEOUT = float(os.getenv("MCP_SSE_HTTP_TIMEOUT", "30"))
    MCP_SSE_READ_TIMEOUT = float(os.getenv("MCP_SSE_READ_TIMEOUT", "300"))

    # sse URL 的主机白名单（逗号分隔，小写，不含端口）。
    # 命中的主机跳过 SSRF 校验 —— 用于两类场景：
    #   1. 本地开发时允许 127.0.0.1（否则会被 SSRF 校验拦下）
    #   2. 需要连接内网服务，或对抗 DNS rebinding（白名单是唯一可靠手段，
    #      因为 mcp 的 sse_client 无法 pin 住已校验的解析结果）
    # ⚠️ 默认**空**：安全默认，SSRF 校验对全部主机生效。
    #    本地开发请在 .env 里填 MCP_SSE_ALLOWED_HOSTS=127.0.0.1,localhost。
    #    注意白名单是"跳过校验"，填了内网主机就等于允许连内网，请只列可信主机。
    MCP_SSE_ALLOWED_HOSTS = {
        h.strip().lower().strip("[]")
        for h in os.getenv("MCP_SSE_ALLOWED_HOSTS", "").split(",")
        if h.strip()
    }

    # Webhook 回调地址的主机白名单（逗号分隔，小写，不含端口）。
    # 与 MCP_SSE_ALLOWED_HOSTS **刻意分开**：两者是不同的出站通道，
    # 共用一个开关会导致"放开 MCP 本地调试"顺带放开了 webhook 回调内网。
    # 出站 webhook 回调由 webhook_service.send_completion_webhook 发起
    # requests.post，同样构成 SSRF 面（可读云元数据 / 探本机端口），
    # 故 register_webhook 入库前会用 ssrf_guard.validate_url 校验。
    # ⚠️ 默认**空**：安全默认，全部主机都校验。
    WEBHOOK_ALLOWED_HOSTS = parse_allowed_hosts(
        os.getenv("WEBHOOK_ALLOWED_HOSTS", "")
    )

    # Logging (结构化日志)
    LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
    LOG_FORMAT = os.getenv("LOG_FORMAT", "human")  # 'human' or 'json'


def _build_testing_database_uri():
    """构建测试库连接串。

    ⚠️ 必须是 PostgreSQL，不能用 SQLite：
    models.DocumentChunk.embedding 使用 pgvector 的 Vector(4096) 类型，
    SQLite 无法创建该列，会导致 create_all() 失败。

    测试库名由 TEST_DATABASE_URL 指定；未指定时在生产库名后加 `_test` 后缀，
    并强制校验测试库名必须不同于生产库名，避免误删生产数据。
    """
    explicit = os.getenv("TEST_DATABASE_URL", "").strip()
    if explicit:
        return explicit

    prod_uri = os.getenv("DATABASE_URL", "")
    if not prod_uri:
        # 没有任何生产库配置时，退回一个明确的测试库名
        return "postgresql+psycopg://postgres:postgres@localhost:5432/flask_chat_test"

    # 把库名替换成 <原名>_test
    head, sep, dbname = prod_uri.rpartition("/")
    if not sep or not dbname:
        return f"{prod_uri}_test"

    # 剥离查询参数（如 ?sslmode=require）
    dbname_part, qmark, query = dbname.partition("?")
    test_dbname = f"{dbname_part}_test"
    return f"{head}/{test_dbname}" + (f"{qmark}{query}" if qmark else "")


class TestingConfig(Config):
    """测试环境配置。

    继承 Config 以复用全部业务配置，仅覆盖数据库连接与调试开关。
    """

    TESTING = True
    DEBUG = False
    SQLALCHEMY_DATABASE_URI = _build_testing_database_uri()

    # 测试环境禁用会产生外部副作用的功能
    MCP_ENABLED = False          # 避免测试时拉起 uvx/npx 子进程
    SKILLS_ENABLED = False       # 避免加载本地插件
    CACHE_ENABLED = False        # 避免缓存干扰断言

    # 固定为空，不继承 .env —— 否则开发机 .env 里若填了
    # MCP_SSE_ALLOWED_HOSTS=127.0.0.1,localhost，测试就会因白名单命中而
    # 放行本该被 SSRF 校验拦下的地址，断言随本地配置漂移。
    MCP_SSE_ALLOWED_HOSTS = frozenset()

    # 同理固定为空，不继承 .env。否则本地填了 WEBHOOK_ALLOWED_HOSTS=127.0.0.1
    # 会让 webhook 的 SSRF 测试因白名单命中而放行内网地址，断言随开发机配置漂移。
    WEBHOOK_ALLOWED_HOSTS = frozenset()

    # 沙箱：保持开启（测试就是要验证防护生效），但把时限调小以加速用例。
    # 生产默认 CPU 10s / 墙钟 30s，那样一个"死循环被杀"的用例就要跑满 10s，
    # 几个用例下来测试套件变得很慢。这里压到 2s / 4s，行为一致但快得多。
    # ⚠️ SANDBOX_TIMEOUT 仍会被 _get_sandbox_limits() clamp 到
    #    min(值, TOOL_TIMEOUT_SECONDS-5)，测试用的 4s 小于该上限，不受影响。
    SANDBOX_ENABLED = True
    SANDBOX_CPU_SECONDS = 2
    SANDBOX_TIMEOUT = 4.0
    # 固定白名单，不继承 .env —— 避免本地自定义白名单让"命令被拦"的断言漂移。
    SANDBOX_SHELL_ALLOWLIST = frozenset()

    # 生产库名，供 conftest 做最后一道保险校验
    PRODUCTION_DATABASE_NAME = (
        os.getenv("DATABASE_URL", "").rpartition("/")[2].partition("?")[0]
    )
