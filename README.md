# Flask Chat

---

## 中文

### 项目简介

Flask Chat 是一个基于 Flask 构建的 AI 智能对话应用，支持多用户认证、多模型切换、WebSocket 流式输出、三层工具调用体系（内置工具 / Skill 插件 / MCP 协议）、上下文压缩与长期记忆、RAG（检索增强生成）知识库系统、代码库索引管理、对话模板、Agent 工作流、语音输入、多模态图片理解、Webhook 集成、LangSmith 全链路监控、AI 回答结果验证。数据存储在 PostgreSQL（含 pgvector 向量扩展）中，Embedding 使用 Ollama 本地模型，前端采用原生 JavaScript 单页应用。

### 功能特性

- **多用户支持** — JWT 认证（注册/登录/登出），用户数据隔离（对话、知识库、代码库按用户隔离），管理员权限分级
- **对话模板** — 预设模板（代码审查、知识库问答、技术架构师、SQL 分析师、学习导师），新建对话时选择模板自动应用 system_prompt
- **Agent 工作流** — 多步骤推理与工具链调用，支持任务分解、自动规划、执行步骤可视化展示
- **语音输入** — 基于浏览器 Web Speech API 的语音识别，支持中文，录音状态实时反馈
- **Webhook 集成** — 出站回调（对话完成后触发通知）和入站 API（外部系统触发对话）
- **多模型切换** — 支持配置多个大语言模型，用户可在对话中自由切换；兼容 OpenAI API 协议的任意服务（包括 Ollama 本地模型）
- **WebSocket 流式输出** — 基于 Flask-SocketIO + eventlet 实现实时双向通信，逐字流式响应
- **流式打断** — 支持在 AI 回复过程中随时打断生成
- **工具调用** — 支持 Function Calling，三层统一分发（内置工具 / Skill 插件 / MCP），工具名按 `{命名空间}__{工具名}` 拼接，执行时反解路由并做执行期权限校验
  - **内置工具**：`get_current_time`、`read_file` 始终可用；`knowledge_search`（需 `KNOWLEDGE_SEARCH_ENABLED`）、`search_code`（需 `CODE_INDEX_ENABLED`）、`web_search`（需 `WEB_SEARCH_ENABLED`）、`execute_code`（需 `CODE_EXEC_ENABLED`）、`query_database` 按开关加载；`list_dir` / `read_code_file` / `write_file` / `edit_file` / `run_shell` 在用户拥有已索引代码库时自动启用（路径限制在这些代码库内）
  - **Skill 插件**：本地 Python 插件，热加载，命名空间隔离（目录见 `SKILLS_DIR`，内置 `calculate` / `weather` 示例）
  - **MCP**：通过 stdio / SSE 连接外部工具服务器，自动发现工具并注册
- **工具可靠性保障** — 单次执行 30 秒超时控制（`ThreadPoolExecutor`），连续失败 5 次自动熔断 60 秒，工具调用轮次上限 10 轮（达上限后撤掉工具强制模型总结作答），防止异常工具拖垮系统或陷入死循环
- **MCP 服务器管理 UI** — 侧边栏可视化查看连接状态与工具列表，支持运行时添加、更新、启用/禁用、重连、移除；配置持久化到数据库（重启自动恢复），支持管理员配置全局服务器或用户定制专属服务器（按用户隔离，仅归属者可见可用）
- **MCP 权限与校验** — `stdio` 仅管理员可配置，`sse` 可按开关开放给普通用户；`sse` URL 会做安全校验，并支持主机白名单；服务器连接在后台进行，不阻塞服务启动
- **消息排队** — AI 回复过程中用户可继续输入消息，消息排队等待，队列中的消息可编辑（恢复到输入框）和取消；AI 回复完成后自动发送队列中的下一条消息
- **消息编辑与删除** — 支持 hover 编辑用户消息（编辑后重新生成 AI 回复）和删除消息（删除该消息及之后的所有消息）
- **工具调用中断** — 工具执行过程中检测中断信号，执行完当前工具后跳过后续工具调用，避免长时间阻塞
- **多模态图片理解** — 支持按钮上传、Ctrl+V 粘贴、拖拽三种方式添加图片，随消息发送给模型；聊天气泡内渲染缩略图，点击查看大图
- **工具开关控制** — 知识库查询和代码库查询工具可通过页面顶部开关实时启用/禁用，无需重启服务
- **RAG 知识检索** — 上传文档后，AI 可通过工具调用自动检索知识库回答问题；向量召回（pgvector 余弦相似度）与 BM25 词法召回双路独立检索，再用 RRF（Reciprocal Rank Fusion）按名次融合、多查询重写、结果重排序
- **代码库索引管理** — 通过 Web UI 管理代码仓库配置（名称 + 本地路径），支持全量构建与增量构建（基于 SHA256 内容哈希比对，识别新增/修改/删除文件），构建过程 WebSocket 实时进度推送，支持取消任务；AI 在对话中通过 `search_code` 工具自动检索相关代码片段
- **本地模型支持** — 通过 Ollama 可直接使用本地部署的大语言模型和 Embedding 模型，无需任何云服务；Embedding 也可接入第三方服务
- **多轮记忆与上下文压缩** — 三层记忆（短期消息 / 结构化摘要 / 长期记忆 JSON），跨轮次保留关键信息；对话过长时自动压缩历史消息；摘要自身超长时触发二次压缩，防止无限膨胀
- **用量分析仪表盘** — Token 用量统计面板，支持今天/本周/本月/全部四档切换，展示输入输出 Token、缓存命中率（可视化进度条）、预估费用、消息数、7 天用量趋势图
- **结果验证（Result Verification）** — 可选开关，开启后由另一个 Agent 对 AI 回答进行事实、逻辑、完整性与清晰度的多维度验证
- **协作与分享** — 一键生成分享链接（`/share/<token>` 公开查看页）、对话导出（Markdown / JSON / TXT）
- **消息分页** — 支持游标分页加载历史消息，避免长对话一次性加载所有消息
- **响应缓存** — 支持内存缓存和 Redis 缓存双模式，相同问题 + 相同上下文命中缓存时直接返回
- **错误恢复** — 自动重试（指数退避）、主模型失败降级到备用模型、健康检查接口
- **交互体验** — Markdown 渲染（含代码高亮、一键复制）、消息点赞/点踩反馈、中文输入法兼容（IME composing 检测）
- **LangSmith 监控** — 通过 LangSmith 实现 LLM 调用、RAG 检索、上下文构建等关键流程的全链路可观测
- **结构化日志** — 支持 JSON 格式和人类可读格式，请求级追踪（request_id）
- **安全防护** — 可选 API Key 鉴权、JWT 认证、Prompt Injection 输入过滤、审计日志、用户级数据隔离
- **Docker 容器化** — 提供 Dockerfile 和 docker-compose.yml，支持一键容器化部署

### 技术栈

| 组件 | 技术 |
|------|------|
| 后端框架 | Flask 3.1（应用工厂 + Blueprint） |
| 实时通信 | Flask-SocketIO + eventlet（WebSocket） |
| ORM | Flask-SQLAlchemy（手写 SQL 迁移脚本） |
| 数据库 | PostgreSQL + pgvector |
| 认证 | PyJWT（JWT Token，WebSocket 亦走 JWT） |
| 缓存 | 内存缓存 / Redis（双模式，可切换） |
| LLM 接口 | OpenAI SDK（兼容任意 OpenAI 协议服务，实际接火山引擎网关） |
| Embedding 模型 | Ollama（qwen3-embedding:8b，4096 维）或第三方 Embedding 服务 |
| 向量检索 | pgvector 余弦召回 + BM25 词法召回，RRF 融合 |
| RAG / 代码索引构建 | LlamaIndex + CodeSplitter（tree-sitter）+ PGVectorStore |
| 文件解析 | pypdf、python-docx |
| 工具扩展 | MCP SDK 2.x（stdio/SSE）+ 自研 Skill 插件（importlib 热加载） |
| 可观测性 | LangSmith（`@traceable` 装饰器 + 环境变量）、自建监控（`/api/metrics`） |
| 安全 | JWT 认证、API Key 认证、Prompt Injection 过滤、代码库路径白名单（realpath 归一化比对）、MCP SSE URL 的 SSRF 校验、敏感信息脱敏、用户级数据隔离、MCP 传输分级授权 |
| 可靠性 | 工具超时（ThreadPoolExecutor）+ 熔断器、模型重试与降级、启动状态自愈、MCP 后台异步初始化 |
| 容器化 | Docker + docker-compose |
| 前端 | 原生 HTML / CSS / JavaScript（IIFE + marked.js 渲染 Markdown，无构建工具） |

### 项目结构

```
flask_chat/
├── run.py                             # 启动入口（eventlet.monkey_patch + create_app + socketio.run）
├── requirements.txt                   # Python 依赖
├── .env.example                       # 环境变量模板（70 个有效键，与 .env 保持双向一致）
├── Dockerfile                         # Docker 镜像构建
├── docker-compose.yml                 # Docker Compose 编排
├── migrations/                        # 手写 SQL 迁移脚本（按日期命名）
├── skills/                            # Skill 插件目录（由 SKILLS_DIR 指定）
│   ├── calculate/                     # 数学计算技能：__init__.py（继承 BaseSkill）+ skill.json
│   └── weather/                       # 天气查询技能（示例）
├── tests/                             # 单元 & 集成测试
│   ├── conftest.py                    # pytest 配置与 fixtures
│   ├── test_utils.py                  # 工具函数测试
│   ├── test_models.py                 # 数据模型测试
│   ├── test_chat_api.py              # API 集成测试
│   └── test_mcp_persistence.py       # MCP 配置持久化与权限隔离测试
├── scripts/
│   ├── diagnose_index.py             # 索引诊断脚本
│   └── sse_test_server.py            # 最小 SSE MCP 测试服务器（本地调试用）
└── app/
    ├── __init__.py                    # 应用工厂（create_app + 蓝图注册 + 扩展初始化）
    ├── config.py                      # 配置类（Config / TestingConfig）
    ├── errors.py                      # 统一错误处理（APIError 基类 + 全局处理器）
    ├── extensions.py                  # Flask 扩展（SQLAlchemy）
    ├── logging_config.py              # 结构化日志配置
    ├── middleware.py                  # 中间件（免责声明等）
    ├── models.py                      # 数据模型（User, Conversation, Message, MCPServer 等 11 个）
    ├── monitoring.py                  # 性能监控（请求耗时、指标收集）
    ├── utils.py                       # 共享工具函数（token 估算等）
    ├── websocket.py                   # WebSocket 事件处理器（实时通信核心 + 用户追踪）
    ├── routes/
    │   ├── auth.py                    # /api/auth —— 注册/登录/登出/me/verify
    │   ├── chat.py                    # 对话、配置开关、验证、分享、导出、反馈、统计、页面路由
    │   ├── rag.py                     # /api/documents —— RAG 知识库路由
    │   ├── code_index.py             # /api/code-repos —— 代码库索引管理 API
    │   ├── template.py               # /api/templates —— 对话模板管理 API
    │   ├── agent.py                   # /api/agent —— Agent 工作流 API
    │   ├── webhook.py                 # /api/webhooks —— Webhook 管理 API
    │   ├── speech.py                  # /api/speech —— 语音 I/O API
    │   └── skills.py                  # /api/skills —— Skill 管理 + MCP 服务器管理（含归属与传输分级授权）
    ├── services/                      # 18 个服务模块
    │   ├── ai_service.py             # AI 服务（流式输出 + 工具调用循环 + 模型降级 + 中断检查）
    │   ├── auth_service.py           # JWT 认证服务（Token 生成/验证/登录/注册）
    │   ├── context_service.py        # 上下文管理（窗口裁剪 + 压缩 + 长期记忆 + system_prompt + MCP 工具注入）
    │   ├── rag_service.py            # RAG 服务（解析/分块/嵌入/存储/双路召回 + RRF 融合/BM25缓存）
    │   ├── verifier_service.py       # 结果验证服务（独立 Agent 验证）
    │   ├── tool_service.py           # 工具定义与执行（内置 + Skill + MCP 统一分发，超时/熔断/权限校验）
    │   ├── cache_service.py          # 响应缓存（内存/Redis 双模式）
    │   ├── retry_service.py          # 重试与降级（指数退避 + fallback）
    │   ├── security_service.py       # 安全（API Key 认证 / 注入过滤 / 审计日志）
    │   ├── ssrf_guard.py             # SSE URL 的 SSRF 校验（协议白名单 + 内网/元数据拦截 + 域名全记录解析）
    │   ├── code_index_service.py     # 代码索引查询服务（pgvector 向量搜索 + 用户隔离）
    │   ├── code_index_builder.py     # 代码索引构建服务（LlamaIndex + 全量/增量 + 混合摘要）
    │   ├── template_service.py       # 对话模板 CRUD + 默认模板初始化
    │   ├── agent_service.py          # Agent 工作流（多步骤推理 + 工具链调用）
    │   ├── webhook_service.py        # Webhook 服务（出站回调 + 入站触发）
    │   ├── mcp_service.py            # MCP 配置持久化、归属校验、可见性过滤、用户级懒连接
    │   └── speech_service.py         # 语音服务（STT/TTS，OpenAI Whisper + Edge TTS）
    ├── skills/                        # Skill 框架代码（插件目录在项目根的 skills/）
    │   ├── base.py                    # BaseSkill 基类（工具注册、get_tools 加命名空间前缀）
    │   └── loader.py                  # SkillLoader（发现/加载/卸载/热重载/工具路由）
    ├── mcp/                           # MCP 客户端模块
    │   ├── __init__.py                # 导出 MCPClientManager, MCPServerConnection
    │   └── client_manager.py          # MCP 客户端管理器（持久后台事件循环 + stdio/SSE + 工具发现）
    ├── static/
    │   ├── css/style.css
    │   └── js/
    │       ├── chat.js               # 主对话页交互逻辑（IIFE，含 Agent/语音/模板/MCP 管理面板）
    │       ├── knowledge.js          # 知识库管理页独立逻辑
    │       ├── code_repos.js         # 代码库管理页独立逻辑
    │       ├── marked.min.js         # Markdown 渲染（本地）
    │       └── socket.io.min.js      # Socket.IO 客户端（本地）
    └── templates/
        ├── login.html                # 登录/注册页
        ├── index.html                # 主对话页
        ├── knowledge.html            # 知识库管理页
        ├── code_repos.html           # 代码库管理页
        └── shared.html               # 分享对话查看页
```

> 新增 Skill 插件请放到**项目根的 `skills/`** 下（`app/skills/` 是框架代码）。

### 数据模型

| 模型 | 表名 | 说明 |
|------|------|------|
| `User` | `users` | 用户（用户名、邮箱、密码哈希、is_admin、last_login） |
| `Conversation` | `conversations` | 对话（含 `user_id`、`summary` 摘要、`memory` 长期记忆、`system_prompt` 模板提示词） |
| `Message` | `messages` | 消息（含 `tool_calls`、`verification`、`token_count`、`feedback`、`image_urls`、`status` 等） |
| `Document` | `documents` | 知识库文档（含 `user_id` 用户隔离） |
| `DocumentChunk` | `document_chunks` | 文档分块（含向量 `embedding`） |
| `SharedConversation` | `shared_conversations` | 分享链接 |
| `ConversationTemplate` | `conversation_templates` | 对话模板（名称、描述、system_prompt、分类） |
| `AuditLog` | `audit_logs` | 审计日志 |
| `CodeRepository` | `code_repositories` | 代码仓库配置（含 `user_id` 用户隔离，名称、路径、索引状态、进度等） |
| `MCPServer` | `mcp_servers` | MCP 服务器配置（`name` 唯一且作工具名前缀、`transport` stdio/sse、`config` JSON、`user_id` 为 NULL 表全局、`source` user/env、`status` 运行时状态、`tools_count`）。`env`/`headers` 可能含密钥，序列化时默认脱敏 |
| `IndexedFile` | `indexed_files` | 文件索引记录（路径、SHA256 哈希、修改时间，用于增量索引） |

### 环境要求

- Python 3.10+（Docker 镜像用 3.11，本地开发实测于 3.14）
- PostgreSQL 15+（需安装 pgvector 扩展）
- Ollama（用于本地 Embedding 模型，也可选用于本地大语言模型）
- Redis（可选，生产环境缓存加速）
- Docker & Docker Compose（可选，容器化部署）
- Node.js（`npx`）或 `uv`（`uvx`）—— 仅当启用 MCP 的 `stdio` 传输时需要，用于拉起外部 MCP 服务器子进程

### 快速开始

**1. 克隆项目并安装依赖**

```bash
git clone <repo-url>
cd flask_chat
pip install -r requirements.txt
```

**2. 安装 pgvector 扩展**

确保 PostgreSQL 安装了 pgvector 扩展，然后执行：

```bash
psql -U <username> -d flask_chat -c "CREATE EXTENSION IF NOT EXISTS vector;"
```

> 应用启动时也会自动执行 `CREATE EXTENSION IF NOT EXISTS vector`。

**3. 安装并启动 Ollama**

Ollama 用于本地 Embedding 模型，也可作为大语言模型使用（无需任何云服务）：

```bash
# 拉取 Embedding 模型（必选）
ollama pull qwen3-embedding:8b

# （可选）拉取本地大语言模型，用于对话
ollama pull qwen2.5:7b

ollama serve
```

> **提示：** 如果只想用 Ollama 做 Embedding，主 LLM 仍用云端 API（如 OpenAI、火山引擎等），可跳过拉取对话模型这一步。

**4. 配置环境变量**

复制 `.env.example` 为 `.env`，并根据实际情况修改：

```bash
cp .env.example .env
```

关键配置项说明：

| 配置项 | 说明 | 默认值 |
|--------|------|--------|
| `DATABASE_URL` | PostgreSQL 连接字符串 | - |
| `FLASK_SECRET_KEY` | Flask 密钥（JWT 签名也使用此密钥） | `dev-secret` |
| `OPENAI_API_KEY` | LLM API 密钥 | - |
| `OPENAI_BASE_URL` | LLM API 地址 | `https://api.openai.com/v1` |
| `OPENAI_MODEL` | 默认模型 | `gpt-4o` |
| `AVAILABLE_MODELS` | 可用模型列表（逗号分隔） | `Qwen3.7-Max` |
| `MAX_CONTEXT_TOKENS` | 上下文窗口大小 | `4000` |
| `OLLAMA_BASE_URL` | Ollama API 地址 | `http://localhost:11434/v1` |
| `EMBEDDING_BASE_URL` | Embedding 服务 API 地址（默认同 `OLLAMA_BASE_URL`） | `http://localhost:11434/v1` |
| `EMBEDDING_API_KEY` | Embedding 服务 API Key（Ollama 填 `ollama`，第三方填真实 Key） | `ollama` |
| `EMBEDDING_MODEL` | Embedding 模型名称 | `qwen3-embedding:8b` |
| `EMBEDDING_DIM` | 向量维度 | `4096` |
| `CHUNK_SIZE` | 文档分块大小（字符数） | `500` |
| `CHUNK_OVERLAP` | 分块重叠大小 | `50` |
| `RAG_TOP_K` | 检索返回的文档块数量 | `5` |
| `RAG_HYBRID_ENABLED` | 是否启用向量 + BM25 双路混合检索（关闭则仅用向量） | `true` |
| `RAG_BM25_WEIGHT` | RRF 融合中 BM25 一路的权重 | `0.3` |
| `RAG_VECTOR_WEIGHT` | RRF 融合中向量一路的权重 | `0.7` |
| `RAG_RRF_K` | RRF 平滑常数（越大头部名次优势越弱） | `60` |
| `RAG_BM25_MAX_CHUNKS` | BM25 全量索引的语料上限，超过则跳过词法召回退化为纯向量（`0` = 不限制） | `20000` |
| `RAG_QUERY_REWRITE_ENABLED` | 是否启用多查询重写 | `false` |
| `RAG_RERANK_ENABLED` | 是否启用结果重排序 | `false` |
| `CODE_EXEC_ENABLED` | 是否启用代码执行工具 | `true` |
| `CODE_EXEC_TIMEOUT` | `execute_code` 工具的执行超时（秒） | `10` |
| `CODE_EDIT_SHELL_TIMEOUT` | `run_shell` 工具的超时（秒） | `30` |
| `SEARCH_MAX_RESULTS` | `web_search` 返回的结果条数上限 | `5` |
| `KNOWLEDGE_SEARCH_ENABLED` | 是否启用知识库检索工具（可在页面切换） | `false` |
| **联网搜索配置** | | |
| `WEB_SEARCH_ENABLED` | 是否启用 `web_search` 工具 | `false` |
| `WEB_SEARCH_PROVIDER` | 搜索提供方（`duckduckgo` 免密钥 / `tavily` 需 API Key） | `duckduckgo` |
| `TAVILY_API_KEY` | Tavily API Key（`WEB_SEARCH_PROVIDER=tavily` 时必填） | 空 |
| **文件上传** | | |
| `UPLOAD_FOLDER` | 文件上传目录 | `uploads` |
| `IMAGE_UPLOAD_FOLDER` | 图片上传目录 | `uploads/images` |
| `MAX_CONTENT_LENGTH` | 单次请求体大小上限（字节） | `52428800`（50 MB） |
| `API_KEY` | API 鉴权密钥（留空则跳过鉴权） | 空 |
| `INPUT_FILTER_ENABLED` | 是否启用 Prompt Injection 输入过滤 | `true` |
| **缓存配置** | | |
| `CACHE_ENABLED` | 是否启用响应缓存 | `true` |
| `CACHE_TTL_HOURS` | 缓存有效期（小时） | `1` |
| `CACHE_MAX_SIZE` | 内存缓存最大条目数 | `1000` |
| `REDIS_ENABLED` | 是否启用 Redis 缓存（`false` 时使用内存缓存） | `false` |
| `REDIS_URL` | Redis 连接地址 | `redis://localhost:6379/0` |
| **日志配置** | | |
| `LOG_LEVEL` | 日志级别 | `INFO` |
| `LOG_FORMAT` | 日志格式（`human` 人类可读 / `json` 结构化） | `human` |
| **重试与降级** | | |
| `MAX_RETRIES` | 最大重试次数 | `3` |
| `RETRY_DELAY_SECONDS` | 重试间隔（秒） | `2` |
| `FALLBACK_MODEL` | 备用模型（主模型失败时降级） | 空 |
| `VERIFY_ENABLED` | 是否启用结果验证 | `false` |
| `VERIFY_MODEL` | 验证 Agent 使用的模型（留空则与主模型一致） | 空 |
| `AI_DISCLAIMER_TEXT` | AI 免责声明文字（留空则不追加） | 空 |
| `LANGCHAIN_TRACING_V2` | 是否启用 LangSmith 追踪 | `false` |
| `LANGCHAIN_PROJECT` | LangSmith 项目名 | `flask_chat` |
| `LANGCHAIN_API_KEY` | LangSmith API Key | - |
| `LANGCHAIN_ENDPOINT` | LangSmith 服务端点 | `https://api.smith.langchain.com` |
| **代码索引配置** | | |
| `CODE_INDEX_ENABLED` | 是否启用代码索引功能 | `false` |
| `CODE_INDEX_DB_HOST` | 代码索引数据库主机 | `localhost` |
| `CODE_INDEX_DB_PORT` | 代码索引数据库端口 | `5432` |
| `CODE_INDEX_DB_USER` | 代码索引数据库用户 | `postgres` |
| `CODE_INDEX_DB_PASSWORD` | 代码索引数据库密码 | - |
| `CODE_INDEX_DB_NAME` | 代码索引数据库名称 | `flask_chat` |
| `CODE_INDEX_TOP_K` | 代码搜索返回结果数量 | `5` |
| **索引构建配置** | | |
| `CODE_INDEX_CHUNK_LINES` | 代码分块行数 | `100` |
| `CODE_INDEX_CHUNK_LINES_OVERLAP` | 代码分块重叠行数 | `10` |
| `CODE_INDEX_MAX_CHARS` | 代码分块最大字符数 | `1500` |
| `CODE_INDEX_SUPPORTED_EXTS` | 支持索引的文件扩展名 | `.py,.js,.ts,.tsx,...` |
| `CODE_INDEX_EXCLUDE_PATTERNS` | 排除的目录/文件名模式 | `.git,__pycache__,...` |
| **Skill 配置** | | |
| `SKILLS_ENABLED` | 是否启用 Skill 插件系统 | `true` |
| `SKILLS_DIR` | Skill 插件目录 | `skills` |
| **MCP 配置** | | |
| `MCP_ENABLED` | 是否启用 MCP 协议集成 | `false` |
| `MCP_SERVERS_CONFIG` | MCP 服务器配置（JSON 字符串，如 `{"fetch":{"transport":"stdio","command":"uvx","args":["mcp-server-fetch"]}}`）。启动时同步一份到 `mcp_servers` 表；若在界面上改过（`source` 变为 `user`），则不再被 `.env` 覆盖 | 空 |
| `MCP_ALLOW_USER_CUSTOM` | 是否允许非管理员用户自助添加 MCP 服务器（仅 `sse`；`stdio` 始终仅管理员） | `false` |
| `MCP_SSE_ALLOWED_HOSTS` | sse URL 的主机白名单（逗号分隔、小写、不含端口），命中的主机跳过 URL 校验。留空表示全部主机都校验；本地调试可填 `127.0.0.1,localhost` | 空 |
| **测试** | | |
| `TEST_DATABASE_URL` | 测试库连接串，必须是 PostgreSQL 且库名以 `_test` 结尾。留空则自动取 `DATABASE_URL` 的库名加 `_test` 后缀 | 空 |

**5. 数据库初始化**

首次启动时 `db.create_all()` 会自动创建所有表，无需手动建表。

**6. 数据库迁移**

当 `models.py` 中的模型发生变化（新增字段、新表等），已有数据库不会自动更新，需要手动执行迁移脚本。本项目采用**手写 SQL 脚本**的方式进行迁移（脚本统一放在 `migrations/` 目录，按日期命名）。

**执行迁移脚本：**

```bash
psql -U <username> -d flask_chat -f migrations/<迁移脚本>.sql
```

**新增迁移脚本的约定：**

1. 修改 `app/models.py`，添加新字段或新表
2. 在 `migrations/` 目录新建脚本，命名格式 `YYYY-MM-DD_描述.sql`
3. 脚本内容使用 `IF NOT EXISTS`，保证可重复执行
4. 按日期顺序依次执行新脚本

**7. 启动应用**

```bash
python run.py
```

> `run.py` 在入口处自动执行 `eventlet.monkey_patch()`，确保 WebSocket 正常工作。

访问 `http://localhost:8080` 即可使用。首次访问会跳转到登录页面，注册账户后即可使用。

### Docker 部署

```bash
# 构建并启动所有服务
docker-compose up -d

# 查看日志
docker-compose logs -f app

# 停止
docker-compose down
```

> Docker 下由 gunicorn 监听 **5000**（`http://localhost:5000`），
> 本地 `python run.py` 则是 **8080**（`http://localhost:8080`）。

### 缓存配置

系统支持两种缓存后端，通过 `REDIS_ENABLED` 环境变量切换：

| 模式 | 配置 | 适用场景 |
|------|------|----------|
| 内存缓存 | `REDIS_ENABLED=false` | 开发/测试环境，单进程部署 |
| Redis 缓存 | `REDIS_ENABLED=true` | 生产环境，多进程/多实例部署 |

Redis 模式下，缓存在多个 worker 进程间共享，重启不丢失。

### 使用 Ollama 本地大语言模型

本项目基于 OpenAI SDK 调用 LLM，而 Ollama 原生提供 OpenAI 兼容 API，因此**无需改动代码**，只需调整 `.env` 配置即可切换到本地模型。

**步骤：**

1. 在 Ollama 拉取支持工具调用（Function Calling）的模型：

```bash
# 推荐：中文场景首选
ollama pull qwen2.5:7b

# 备选：英文场景
ollama pull llama3.1:8b
ollama pull mistral:7b

# 小显存（8GB）可用
ollama pull qwen2.5:3b
```

> ⚠️ **注意：** 必须拉取支持 tool calling 的模型（如 `qwen2.5`、`llama3.1`、`mistral`、`command-r`）。旧版 `llama2:7b`、`qwen:7b` 等不支持，调用会返回 400 错误。

2. 修改 `.env` 中的 LLM 配置：

```bash
OPENAI_BASE_URL=http://localhost:11434/v1
OPENAI_API_KEY=ollama                # Ollama 不校验 key，但 SDK 要求非空
OPENAI_MODEL=qwen2.5:7b              # 默认模型（必须带 tag 如 :7b）
AVAILABLE_MODELS=qwen2.5:7b,qwen2.5:14b,llama3.1:8b
```

3. （可选）关闭外部服务，实现完全离线：

```bash
LANGCHAIN_TRACING_V2=false
```

4. 重启 Flask 应用即可。

**常见问题：**

- **首次对话卡顿**：Ollama 首次加载模型到显存/内存需 10–30 秒，后续请求正常。可用 `ollama run <model> "hi"` 提前预热。
- **模型 tag 必须精确**：`AVAILABLE_MODELS` 中要写完整 tag（如 `qwen2.5:7b`），不能只写 `qwen2.5`。
- **Embedding 模型切换**：如果更换 Embedding 模型（如从 `qwen3-embedding:8b` 换到 `nomic-embed-text`），需同步更新 `EMBEDDING_DIM`（前者 4096，后者 768），并重建 `document_chunks` 表。
- **混合模式**：可以同时配置云端 LLM（如 OpenAI）和本地 Ollama，通过 `AVAILABLE_MODELS` 列出多个模型，在前端下拉框自由切换。

### 使用第三方 Embedding 服务

Embedding 与大语言模型相互独立，可分别配置。若 Embedding 使用第三方服务（而非 Ollama），只需调整 `.env`：

```bash
EMBEDDING_BASE_URL=https://api.example.com/v1
EMBEDDING_API_KEY=your-real-api-key
EMBEDDING_MODEL=text-embedding-3-large
EMBEDDING_DIM=3072
```

### 多用户与权限隔离

系统支持多用户注册/登录，所有用户数据通过 JWT 认证，数据按用户隔离：

- **对话隔离**：每个用户只能看到和操作自己的对话
- **知识库隔离**：每个用户只能搜索到自己上传的文档
- **代码库隔离**：每个用户只能搜索到自己导入的代码仓库
- **向后兼容**：已有数据（`user_id` 为空）对所有用户可见，可绑定到管理员账户

权限控制贯穿完整调用链：WebSocket 连接 → AI 服务 → 工具执行 → 搜索服务，确保 B 用户无法访问 A 用户的知识库和代码库数据。

### MCP 服务器接入

MCP（Model Context Protocol）用于接入外部工具服务器，支持两种传输方式：

| 传输 | 说明 | 可添加者 |
|------|------|---------|
| `stdio` | 在服务器上拉起子进程运行 MCP 服务器（如 `npx`、`uvx`） | 仅管理员 |
| `sse` | 连接远端 HTTP 服务 | 管理员；开启 `MCP_ALLOW_USER_CUSTOM` 后普通用户也可添加 |

添加后服务器配置持久化到数据库，重启自动恢复；工具会自动发现并以 `{服务器名}__{工具名}`
的形式注册给模型。可在侧边栏「MCP 服务器」面板查看连接状态、工具数量，并做启用/禁用、
重连、移除等操作。

**本地调试 sse**：仓库自带 `scripts/sse_test_server.py`，是一个提供 `echo` / `add` /
`server_info` 三个工具的最小测试服务器：

```bash
python scripts/sse_test_server.py     # 监听 127.0.0.1:9111
```

然后在面板里添加：名称 `sse_test`、类型 `sse`、URL `http://127.0.0.1:9111/sse`。
连接本机地址需在 `.env` 中设置 `MCP_SSE_ALLOWED_HOSTS=127.0.0.1,localhost`。

### 代码库索引管理

代码库索引管理功能允许用户通过 Web UI 配置本地代码仓库，并构建向量索引。AI 在对话中通过 `search_code` 工具自动检索相关代码片段。

**页面入口：**

- **主页面**（`/`）：侧边栏显示知识库和代码库的数量徽章及导航链接
- **代码库管理页**（`/code-repos`）：独立的代码库管理页面
- **知识库管理页**（`/knowledge`）：独立的知识库管理页面

**支持的功能：**

- 添加/删除代码仓库配置（仓库名称 + 本地路径）
- 全量构建索引（清空重建）
- 增量构建索引（混合方案：文件修改时间初筛 + SHA256 哈希验证，只索引新增/修改的文件，自动清理已删除文件的索引）
- 构建过程 WebSocket 实时进度推送（索引状态实时更新，页面切换后返回可查看当前进度）
- 取消正在进行的索引任务
- 搜索测试
- 敏感内容自动过滤（API Key、密码、Token 等）
- **混合摘要方案**：代码文件使用零 token 的结构化元数据提取（函数签名、类定义、导入声明），非代码文件使用 LLM 摘要
- **跨仓库搜索**：支持同时搜索多个已索引仓库，按相关度排序返回结果
- **用户隔离**：工具描述中动态列出当前用户有权限的仓库，搜索时按用户过滤

**索引原理：**

- 使用 LlamaIndex 的 `CodeSplitter`（基于 tree-sitter）进行语法感知的代码分割
- 使用 `OllamaEmbedding`（qwen3-embedding:8b，4096 维）生成代码向量
- 存储到 PostgreSQL 的 `data_code_summaries_{repo_name}`（摘要层）和 `data_code_chunks_{repo_name}`（代码块层）表
- 增量索引时，通过 `indexed_files` 表记录每个文件的路径和哈希值，对比变化后只处理差异文件

**搜索时的仓库选择逻辑：**

- 指定了仓库名：校验用户权限后直接搜索该仓库
- 未指定仓库名：自动搜索当前用户有权限的所有已索引仓库，按相关度排序返回结果
- 工具描述中动态列出当前用户可选的仓库名称，引导 LLM 正确选择目标仓库

### 使用说明

- **登录/注册** — 首次访问自动跳转到登录页面，注册账户后进入主页面
- **对话** — 在输入框输入消息，按 Enter 发送，Shift+Enter 换行
- **新建对话** — 点击左侧「+ 新对话」，选择对话模板（或空白对话），输入标题后创建
- **重命名对话** — 鼠标悬停在左侧某条对话上，点击出现的编辑按钮（✎）即可原地重命名
- **切换模型** — 在顶部下拉框选择不同的大语言模型
- **打断生成** — AI 回复时点击「打断」按钮停止生成
- **消息排队** — AI 回复过程中可继续输入并发送，消息以卡片形式排在输入框上方；卡片上的 ✏️ 可将内容取回输入框编辑，✕ 可直接取消；当前回复结束后自动依次发送
- **编辑消息** — 鼠标悬停在自己发送的消息上，点击 ✏️ 进入编辑，保存后该消息及其之后的所有消息会被删除，并以新内容重新生成 AI 回复
- **删除消息** — 鼠标悬停在自己发送的消息上，点击 🗑️，会删除该消息及其之后的所有消息
- **发送图片** — 三种方式：点击输入框旁的 📷 按钮选择图片、直接 Ctrl+V 粘贴剪贴板图片、或把图片拖拽到输入框；图片以缩略图预览，可单独移除；点击聊天气泡中的图片可查看大图
- **Agent 模式** — 点击「Agent」按钮开启多步骤推理模式，Agent 会自动规划、调用工具、展示执行步骤
- **语音输入** — 点击麦克风按钮开始录音，识别结果自动填入输入框（需浏览器支持 Web Speech API）
- **知识库管理** — 侧边栏点击「知识库管理」进入独立页面，支持上传文档（`.txt`、`.md`、`.pdf`、`.docx`）、删除文档、查看统计信息
- **代码库管理** — 侧边栏点击「代码库管理」进入独立页面，支持添加代码仓库、全量/增量构建索引、查看进度、取消任务、搜索测试、删除仓库
- **MCP 服务器管理** — 侧边栏点击「MCP 服务器」打开管理面板，可查看各服务器连接状态、工具数量、归属范围（全局/我的）与来源（配置文件/界面添加）；支持运行时添加（stdio/sse）、启用禁用、重连、移除。配置持久化在数据库，重启后自动恢复；只有管理员或归属者能看到管理按钮，其他人显示为「只读」
- **用量统计** — 侧边栏点击「用量统计」打开仪表盘，可切换今天/本周/本月/全部，查看 Token 用量、缓存命中率、预估费用与趋势图
- **结果验证** — 顶部打开「结果验证」开关后，AI 回答完成后会自动触发验证
- **分享对话** — 点击顶部「分享」按钮生成公开链接
- **导出对话** — 点击顶部「导出」按钮，选择 Markdown / JSON / TXT 格式下载
- **反馈** — 点击消息下方的 👍 / 👎 对回答进行评价
- **登出** — 点击顶部「退出」按钮清除登录状态

### 测试

```bash
# 运行所有测试
pytest tests/

# 运行特定测试
pytest tests/test_utils.py                  # 工具函数
pytest tests/test_models.py                 # 数据模型
pytest tests/test_chat_api.py               # API 集成
pytest tests/test_mcp_persistence.py        # MCP 配置持久化与权限隔离

# 查看详细输出
pytest tests/ -v -s
```

> 测试需要一个独立的 PostgreSQL 库（库名以 `_test` 结尾），由 `TEST_DATABASE_URL` 指定；
> 未指定时自动取 `DATABASE_URL` 的库名加 `_test` 后缀。涉及 MCP 的用例不会真的拉起子进程
> 或发起网络请求。

### API 接口

#### 认证

| 方法 | 路径 | 说明 |
|------|------|------|
| `POST` | `/api/auth/register` | 注册（`{"username": "...", "email": "...", "password": "..."}` ） |
| `POST` | `/api/auth/login` | 登录（`{"username": "...", "password": "..."}` ），返回 JWT Token |
| `POST` | `/api/auth/logout` | 登出 |
| `GET` | `/api/auth/me` | 获取当前用户信息（需 Bearer Token） |
| `GET` | `/api/auth/verify` | 验证 Token 有效性 |

#### 对话与管理

| 方法 | 路径 | 说明 |
|------|------|------|
| `GET` | `/` | 主页（需登录） |
| `GET` | `/knowledge` | 知识库管理页 |
| `GET` | `/code-repos` | 代码库管理页 |
| `GET` | `/login` | 登录/注册页 |
| `GET` | `/api/models` | 获取可用模型列表 |
| `GET` | `/api/conversations` | 获取当前用户的对话列表 |
| `POST` | `/api/conversations` | 创建新对话（可选 `{"title": "...", "template_id": 1}`） |
| `GET` | `/api/conversations/search` | 搜索对话（`?q=关键词`） |
| `PATCH` | `/api/conversations/<id>` | 重命名对话（请求体：`{"title": "..."}`） |
| `GET` | `/api/conversations/<id>/messages` | 获取对话消息（支持分页 `?limit=50&before=<msg_id>`） |
| `DELETE` | `/api/conversations/<id>` | 删除对话 |
| `GET` | `/api/conversations/<id>/stats` | 获取对话 Token 统计 |
| `GET` | `/api/stats/token-usage` | 全局 Token 用量统计（仪表盘数据源，支持 `?range=today/week/month/all`） |

#### 对话模板

| 方法 | 路径 | 说明 |
|------|------|------|
| `GET` | `/api/templates` | 获取所有对话模板 |
| `GET` | `/api/templates/<id>` | 获取单个模板 |
| `POST` | `/api/templates` | 创建模板 |
| `PUT` | `/api/templates/<id>` | 更新模板 |
| `DELETE` | `/api/templates/<id>` | 删除模板 |

#### Agent 工作流

| 方法 | 路径 | 说明 |
|------|------|------|
| `POST` | `/api/agent/run` | 执行 Agent 任务（`{"task": "...", "conversation_id": 1}`） |
| `POST` | `/api/agent/save-response` | 保存 Agent 回复到数据库 |
| `POST` | `/api/agent/plan` | 任务分解（`{"task": "..."}`) |

#### 语音 I/O

| 方法 | 路径 | 说明 |
|------|------|------|
| `POST` | `/api/speech/stt` | 语音转文字（上传音频文件） |
| `POST` | `/api/speech/tts` | 文字转语音 |
| `GET` | `/api/speech/voices` | 获取可用语音列表 |

#### Webhook

| 方法 | 路径 | 说明 |
|------|------|------|
| `GET` | `/api/webhooks` | 获取所有 Webhook 配置 |
| `POST` | `/api/webhooks` | 注册 Webhook |
| `GET` | `/api/webhooks/<conversation_id>` | 获取指定对话的 Webhook 配置 |
| `DELETE` | `/api/webhooks/<conversation_id>` | 删除指定对话的 Webhook |
| `POST` | `/api/webhooks/trigger` | 入站触发对话 |

#### 结果验证

| 方法 | 路径 | 说明 |
|------|------|------|
| `GET` | `/api/config/verify` | 获取结果验证配置 |
| `POST` | `/api/config/verify` | 更新结果验证开关 |
| `POST` | `/api/conversations/<id>/messages/<mid>/verify` | 手动触发验证 |

#### 工具配置

| 方法 | 路径 | 说明 |
|------|------|------|
| `GET` | `/api/config/tools` | 获取工具开关状态（`knowledge_search` / `code_index`） |
| `POST` | `/api/config/tools` | 更新工具开关（**仅管理员**；改的是进程级全局配置，对所有用户生效） |

#### 分享与导出

| 方法 | 路径 | 说明 |
|------|------|------|
| `POST` | `/api/conversations/<id>/share` | 生成分享链接 |
| `GET` | `/share/<token>` | 查看分享的对话（公开只读页） |
| `GET` | `/api/conversations/<id>/export` | 导出对话（`?format=markdown/json/txt`） |

#### 知识库（RAG）

| 方法 | 路径 | 说明 |
|------|------|------|
| `POST` | `/api/documents/upload` | 上传文档到知识库 |
| `GET` | `/api/documents` | 获取知识库文档列表 |
| `DELETE` | `/api/documents/<id>` | 删除知识库文档 |
| `POST` | `/api/documents/search` | 搜索知识库 |

#### 代码库索引管理

| 方法 | 路径 | 说明 |
|------|------|------|
| `GET` | `/api/code-repos` | 获取当前用户的代码仓库列表 |
| `POST` | `/api/code-repos` | 创建代码仓库配置 |
| `GET` | `/api/code-repos/<id>` | 获取单个仓库配置 |
| `DELETE` | `/api/code-repos/<id>` | 删除仓库配置及其索引 |
| `POST` | `/api/code-repos/<id>/index` | 触发索引构建 |
| `GET` | `/api/code-repos/<id>/progress` | 获取索引构建进度 |
| `POST` | `/api/code-repos/<id>/cancel` | 取消正在进行的索引任务 |
| `GET` | `/api/code-repos/<id>/status` | 获取仓库索引状态 |
| `GET` | `/api/code-repos/<id>/stats` | 获取索引统计信息 |

#### 图片上传与反馈

| 方法 | 路径 | 说明 |
|------|------|------|
| `POST` | `/api/upload/image` | 上传图片（多模态） |
| `POST` | `/api/upload/file` | 上传文件（知识库文档，随对话上传） |
| `POST` | `/api/messages/<msg_id>/feedback` | 提交消息反馈 |

#### 消息编辑与删除

| 方法 | 路径 | 说明 |
|------|------|------|
| `PUT` | `/api/messages/<msg_id>` | 编辑用户消息（删除该消息及之后的所有消息，创建新用户消息） |
| `DELETE` | `/api/messages/<msg_id>` | 删除消息及之后的所有消息 |

#### Skill & MCP 管理

| 方法 | 路径 | 说明 |
|------|------|------|
| `GET` | `/api/skills/list` | 列出所有已加载的 Skills |
| `GET` | `/api/skills/<name>/info` | 获取指定 Skill 的详细信息 |
| `POST` | `/api/skills/reload` | 重新加载所有 Skills |
| `POST` | `/api/skills/<name>/reload` | 重新加载指定 Skill |
| `POST` | `/api/skills/<name>/enable` | 启用指定 Skill |
| `POST` | `/api/skills/<name>/disable` | 禁用指定 Skill |
| `POST` | `/api/skills/<name>/test` | 测试 Skill 中的工具 |
| `GET` | `/api/skills/mcp/servers` | 列出当前用户可见的 MCP 服务器（含归属、启停状态，env/headers 脱敏） |
| `GET` | `/api/skills/mcp/servers/<name>/info` | 获取单个服务器详情（`?include_secrets=true` 且为归属者/管理员时返回原值） |
| `POST` | `/api/skills/mcp/servers/add` | 添加 MCP 服务器并持久化到数据库（stdio 仅管理员，sse 可开放给用户） |
| `PUT`/`PATCH` | `/api/skills/mcp/servers/<name>` | 更新服务器配置并按新配置重连 |
| `POST` | `/api/skills/mcp/servers/<name>/toggle` | 启用/禁用（保留配置，仅停止加载其工具） |
| `POST` | `/api/skills/mcp/servers/<name>/remove` | 移除服务器（断开连接 + 删除数据库配置） |
| `POST` | `/api/skills/mcp/servers/<name>/reconnect` | 按数据库配置重新连接（进程重启后也可用） |

#### 系统与运维

| 方法 | 路径 | 说明 |
|------|------|------|
| `GET` | `/api/health` | 健康检查（数据库/缓存状态） |
| `POST` | `/api/cache/clear` | 清空响应缓存 |
| `GET` | `/api/audit-logs` | 获取审计日志 |
| `GET` | `/api/config/disclaimer` | 获取免责声明配置 |
| `POST` | `/api/config/disclaimer` | 更新免责声明配置 |

#### WebSocket 事件

聊天消息通过 WebSocket（Socket.IO）实时通信：

| 事件 | 方向 | 说明 |
|------|------|------|
| `connect` | → 服务端 | 连接（可传 `auth.token` 进行 JWT 认证） |
| `chat_message` | → 服务端 | 发送消息（`conversation_id`, `content`, `model`, `image_urls`） |
| `join` | → 服务端 | 加入对话房间（同时触发断线生成恢复检测） |
| `leave` | → 服务端 | 离开对话房间 |
| `stop_generation` | → 服务端 | 打断生成 |
| `connected` | ← 客户端 | 连接已建立（返回 `sid`、用户名） |
| `message_created` | ← 客户端 | 消息已创建，返回 `message_id` |
| `token` | ← 客户端 | 接收增量文本片段 |
| `tool_calls` | ← 客户端 | 接收工具调用记录 |
| `content_reset` | ← 客户端 | 工具调用完成、开启下一轮答案前清空引导性正文 |
| `verifying` | ← 客户端 | 结果验证开始 |
| `verified` | ← 客户端 | 结果验证完成 |
| `generation_completed` | ← 客户端 | AI 回复完成 |
| `generation_stopped` | ← 客户端 | 生成被中断 |
| `generation_error` | ← 客户端 | 生成失败 |
| `generation_resume` | ← 客户端 | 断线重连后恢复正在生成的内容 |
| `index_progress` | ← 客户端 | 代码索引构建进度 |
| `error` | ← 客户端 | 错误提示（如缺少必要参数） |

---

## English

### Introduction

Flask Chat is an AI-powered chat application built with Flask. It supports multi-user authentication, multi-model switching, WebSocket streaming responses, a three-tier tool calling system (built-in tools / Skill plugins / MCP protocol), context compression with long-term memory, a RAG (Retrieval-Augmented Generation) knowledge base, code repository index management, conversation templates, Agent workflow, voice input, multimodal image understanding, Webhook integration, LangSmith observability, and AI answer verification. Data is stored in PostgreSQL (with the pgvector extension), embeddings are generated by a local Ollama model, and the frontend is a vanilla JavaScript single-page application.

### Features

- **Multi-User Support** — JWT authentication (register/login/logout), user data isolation (conversations, knowledge base, code repos), admin privileges
- **Conversation Templates** — Preset templates with system_prompt (code review, knowledge Q&A, tech architect, SQL analyst, learning tutor)
- **Agent Workflow** — Multi-step reasoning with tool chaining, task decomposition, execution step visualization
- **Voice Input** — Browser-native Web Speech API for speech recognition, Chinese language support
- **Webhook Integration** — Outbound callbacks (conversation completed) and inbound API (external triggers)
- **Multi-Model Support** — Configure multiple LLMs and switch between them; compatible with any OpenAI-protocol service (including Ollama local models)
- **WebSocket Streaming** — Real-time bidirectional communication via Flask-SocketIO + eventlet, token-by-token streaming
- **Generation Interruption** — Cooperative cancellation via flag checks at three points (per round / per token / per tool call); background tasks survive client disconnect, with resume-on-reconnect
- **Tool Calling** — Three-tier unified dispatch: built-in tools, Skill plugins (hot-reloadable Python modules with namespace isolation), and MCP protocol (stdio/SSE external servers with automatic tool discovery)
- **Tool Reliability** — 30s per-execution timeout (`ThreadPoolExecutor`), circuit breaker after 5 consecutive failures (60s cooldown), and a 10-round cap on tool-call loops (tools are withdrawn at the cap so the model must summarize with what it has)
- **MCP Server Management UI** — Inspect connection status, tool lists, ownership scope (global / mine) and source (config file / UI) in the sidebar; add, update, enable/disable, reconnect and remove servers at runtime. Configs persist in the database and auto-recover after restart; admins can register global servers while users may register their own (isolated per user, visible only to the owner)
- **MCP Authorization & Validation** — `stdio` is admin-only while `sse` can be opened to regular users via a config flag; `sse` URLs are validated, with a host allowlist supported; servers connect in the background without blocking startup
- **Message Queueing** — Keep sending messages while the AI is replying; queued messages appear as cards above the input box with edit (recall into input) and cancel actions, and are dispatched automatically in order
- **Message Edit & Delete** — Hover a user message to edit (regenerates the AI reply) or delete (removes that message and everything after it)
- **Multimodal Image Understanding** — Upload via button, Ctrl+V paste, or drag-and-drop; thumbnails render in chat bubbles with click-to-enlarge
- **RAG Knowledge Base** — Upload documents, AI auto-searches the knowledge base; dual-channel retrieval (pgvector cosine recall + BM25 lexical recall) fused by RRF, optional multi-query rewriting and LLM reranking
- **Code Index Management** — Manage code repositories via Web UI; full and incremental indexing (SHA256 content-hash diffing detects added/modified/deleted files) with WebSocket real-time progress and task cancellation
- **Local Model Support** — Run both LLM and Embedding models locally via Ollama
- **Multi-turn Memory & Context Compression** — Three-tier memory (recent messages / structured summary / long-term memory JSON); automatic compression when the context exceeds 70% of the budget, with secondary compression to keep the summary itself from growing unbounded
- **Usage Analytics Dashboard** — Token usage panel with day/week/month/all range switching, showing input/output tokens, cache hit rate (visualized), estimated cost, message count, and a 7-day trend chart
- **Result Verification** — Optional toggle that runs a second agent to validate AI answers
- **Response Cache** — Dual-mode caching: in-memory (development) or Redis (production)
- **Error Recovery** — Automatic retry with exponential backoff, fallback to a backup model, startup state self-healing, health check endpoint
- **Docker Containerization** — Dockerfile and docker-compose.yml for one-command deployment
- **Security** — JWT auth, API key auth, Prompt Injection filtering, path whitelisting, secret sanitization before indexing, audit logging, user-level data isolation

### Tech Stack

| Component | Technology |
|-----------|------------|
| Backend | Flask 3.1 (application factory + Blueprints) |
| Real-time | Flask-SocketIO + eventlet (WebSocket) |
| ORM | Flask-SQLAlchemy (hand-written SQL migrations) |
| Database | PostgreSQL + pgvector |
| Auth | PyJWT (JWT token; WebSocket is JWT-authenticated too) |
| Cache | In-memory / Redis (dual-mode, switchable) |
| LLM Interface | OpenAI SDK (any OpenAI-protocol service; currently a Volcengine gateway) |
| Embedding Model | Ollama (qwen3-embedding:8b, 4096-dim) or third-party embedding service |
| Vector Search | pgvector (cosine recall + BM25 lexical recall, RRF fusion) |
| RAG / Code Index | LlamaIndex + CodeSplitter (tree-sitter) + PGVectorStore |
| File Parsing | pypdf, python-docx |
| Tool Extension | MCP SDK 2.x (stdio/SSE) + in-house Skill plugins (importlib hot-reload) |
| Observability | LangSmith (`@traceable` decorator + env vars), built-in metrics (`/api/metrics`) |
| Security | JWT auth, API key auth, Prompt Injection filtering, code-repo path whitelisting (realpath normalization), SSRF validation for MCP SSE URLs, secret sanitization, user-level isolation, MCP transport authorization |
| Reliability | Tool timeout (ThreadPoolExecutor) + circuit breaker, model retry & fallback, startup self-healing, async MCP initialization |
| Containerization | Docker + docker-compose |
| Frontend | Vanilla HTML / CSS / JavaScript (IIFE + marked.js, no build step) |

### Quick Start

```bash
git clone <repo-url>
cd flask_chat
pip install -r requirements.txt
cp .env.example .env    # Edit as needed
python run.py           # Visit http://localhost:8080
```

Or with Docker:

```bash
docker-compose up -d    # exposes port 5000 (local run.py uses 8080)
```

See the Chinese section above for full configuration details.

### Testing

```bash
pytest tests/ -v
```

> Tests require a dedicated PostgreSQL database whose name ends in `_test`
> (set via `TEST_DATABASE_URL`, or derived from `DATABASE_URL`). MCP-related
> tests neither spawn subprocesses nor make network requests.

### WebSocket Events

Chat messages use WebSocket (Socket.IO) for real-time communication. See the Chinese section for the full event table.
