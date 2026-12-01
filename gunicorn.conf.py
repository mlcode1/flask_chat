"""Gunicorn 配置（容器 / 生产部署用）。

⚠️ 为什么必须有这个文件，而不是继续用 `gunicorn ... "app:create_app()"`：

  1. **原 CMD 没有 `-k eventlet`，用的是 gunicorn 默认的 sync worker。**
     而本项目 `socketio.init_app(async_mode='eventlet')`（app/__init__.py:217），
     sync worker 不会调 eventlet.monkey_patch，WebSocket 长连接会直接失效。

     ✅ 不需要在这里手写 monkey_patch：`EventletWorker.init_process` 的实现是
        `self.patch()` 然后 `super().init_process()`，而后者才 `load_wsgi()`
        —— 即 gunicorn 自己保证 monkey_patch **早于**加载应用（已读 gunicorn
        源码确认顺序）。在配置文件里再 patch 一次反而会先 patch 掉 arbiter
        进程，属多余动作。所以这里只声明 worker_class 即可。

  2. **单 worker**：`socketio.init_app` 未配置 `message_queue`。多 worker 下，
     一个 worker 的 `socketio.emit` 无法送达连在另一个 worker 上的客户端 ——
     没有 Redis 做跨 worker 广播。要横向扩展必须先配
     `message_queue='redis://...'`。
     （注：进程内的 _active_generations / _webhook_configs 等只在 websocket
      handler 内访问，而 Socket.IO 连接粘在单个 worker 上，所以它们本身不是
      多 worker 的障碍；真正的障碍是上面的跨 worker emit。）
"""

# eventlet worker 才能承载 socketio 的长连接，且由它负责 monkey_patch（见上）
worker_class = "eventlet"
# 见上：socketio 无 message_queue，多 worker 会导致跨 worker emit 失效
workers = 1
threads = 1

bind = "0.0.0.0:5000"
timeout = 120
graceful_timeout = 30
keepalive = 5

# 日志输出到 stdout/stderr，交给容器日志驱动收集
accesslog = "-"
errorlog = "-"
loglevel = "info"

proc_name = "flask_chat"
