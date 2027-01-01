FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
# Docker 无桌面环境，跳过 playwright 浏览器安装，通过 WEIBO_COOKIE 或 config.yaml 提供 Cookie
RUN --mount=type=secret,id=ca,target=/etc/ssl/certs/ca-certificates.crt grep -v '^playwright' requirements.txt > requirements.headless.txt \
    && pip install --no-cache-dir -r requirements.headless.txt

COPY . .

RUN mkdir -p /app/recordings /app/data /app/logs

CMD ["python", "main.py", "-c", "/app/config.yaml"]
