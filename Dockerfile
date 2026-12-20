FROM python:3.12-slim-bookworm

ARG TARGETARCH
LABEL org.opencontainers.image.title="LuminaLive NAS"
LABEL org.opencontainers.image.description="Self-hosted live TV playlist validator for Docker-capable NAS devices"
LABEL org.opencontainers.image.source="https://github.com/TomShen-simple/LuminaLive-NAS"
LABEL org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# 只安装运行时真正用到的工具：curl 用于健康检查，autossh/openssh-client 用于
# 可选的 VPS 反向隧道。不再安装 ffmpeg（项目未使用），镜像体积明显减小，
# 极空间等国内 NAS 拉取镜像时更不容易卡在“创建中”。
RUN apt-get update \
    && apt-get install -y --no-install-recommends autossh ca-certificates curl openssh-client tini tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/lumina-live
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY config ./config-default
COPY docker-entrypoint.sh /usr/local/bin/lumina-entrypoint
COPY vps-tunnel-entrypoint.sh /usr/local/bin/lumina-vps-tunnel
RUN chmod 0755 /usr/local/bin/lumina-entrypoint /usr/local/bin/lumina-vps-tunnel \
    && mkdir -p /config /data/backups

EXPOSE 8780
VOLUME ["/config", "/data"]
# 健康检查只确认 Web 服务存活。首次扫描可能需要数分钟，若用 /healthz
# （列表生成前返回 503）会让容器在部分 NAS 界面长时间显示“异常/创建中”。
# 列表是否就绪请访问 /healthz 或 /status.json。
HEALTHCHECK --interval=30s --timeout=8s --start-period=30s --retries=3 \
    CMD curl -fsS -o /dev/null http://127.0.0.1:8780/api/info || exit 1

# -g：停止容器时把信号发给整个进程组，docker stop / 删除可在数秒内完成。
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/usr/local/bin/lumina-entrypoint"]
