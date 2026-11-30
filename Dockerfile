# workingAgent 服务器镜像（无桌面端）
# 仅运行 server_start.py：Web 管理台 / 网页聊天 / 手机摄像头 / 机器人通道
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    HF_HOME=/root/.cache/huggingface

WORKDIR /app

# 运行期系统依赖：ffmpeg（语音/媒体）、curl（健康检查）、基础库
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        curl \
        ca-certificates \
        libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# 依赖层单独缓存
COPY requirements_server.txt /app/requirements_server.txt
RUN pip install --upgrade pip && \
    pip install -r /app/requirements_server.txt

# 项目代码
COPY . /app
RUN mkdir -p /app/downloads /app/workspace

EXPOSE 18765 18766 18767

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD curl -fsS http://127.0.0.1:18765/ >/dev/null || exit 1

CMD ["python", "server_start.py"]
