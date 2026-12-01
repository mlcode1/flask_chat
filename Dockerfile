# Python Flask Chat Application Dockerfile
FROM python:3.11-slim

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y \
    gcc \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
# ⚠️ .env 不会进镜像 —— 见 .dockerignore。密钥必须通过运行时注入
#    （docker run -e / --env-file / k8s secret），config.py 的 load_dotenv()
#    在找不到 .env 时会静默跳过、直接读环境变量。
COPY . .

# Create necessary directories
RUN mkdir -p uploads uploads/images

# Set environment variables
ENV FLASK_APP=app/__init__.py
ENV FLASK_ENV=production
ENV PYTHONUNBUFFERED=1

# 以非 root 用户运行。
# ⚠️ 必须放在 chown 之后、CMD 之前：uploads/ 是运行时写入目录，
#    不 chown 给 appuser 的话，上传图片会因权限被拒。
RUN groupadd --system appuser \
    && useradd --system --gid appuser --home-dir /app --no-create-home appuser \
    && chown -R appuser:appuser /app

# Expose port
EXPOSE 5000

# Health check
# ⚠️ 原来的写法是 `requests.get(...)` 后跟 `|| exit 1` —— 但 requests.get
#    对 4xx/5xx **不抛异常**，所以那个 `|| exit 1` 只在连接彻底失败时才生效，
#    服务返回 500 也会被判定为健康。改用 /api/health（无认证、且真正探测
#    数据库连通性），并显式 raise_for_status() + 校验返回的 status 字段。
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD python -c "import sys,requests; r=requests.get('http://localhost:5000/api/health',timeout=8); r.raise_for_status(); sys.exit(0 if r.json().get('status')=='healthy' else 1)"

USER appuser

# Run the application
# ⚠️ 配置全部来自 gunicorn.conf.py，不要在 CMD 里重复写参数（两处会不一致）。
#    原 CMD 的两个问题：
#      1. 缺 -k eventlet → 用 gunicorn 默认 sync worker，而 socketio 配的是
#         async_mode='eventlet'，WebSocket 长连接会直接失效。
#      2. --workers 4 → socketio 未配 message_queue，跨 worker 的 emit
#         无法送达连在别的 worker 上的客户端。详见 gunicorn.conf.py 顶部说明。
CMD ["gunicorn", "-c", "gunicorn.conf.py", "app:create_app()"]
