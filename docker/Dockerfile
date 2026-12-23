# 前端产物与 CPU 架构无关，在构建机的原生平台上只构建一次
FROM --platform=$BUILDPLATFORM node:lts-slim AS web

WORKDIR /web

COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY web/index.html web/tsconfig.json web/vite.config.ts ./
COPY web/src ./src
RUN npm run build


FROM python:slim-trixie AS builder

ARG DB_EXTRA=all

COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

WORKDIR /app

COPY pyproject.toml uv.lock ./

RUN if [ "$DB_EXTRA" = "all" ]; then \
        uv sync --frozen --no-dev --no-install-project --compile-bytecode --all-extras; \
    else \
        uv sync --frozen --no-dev --no-install-project --compile-bytecode --extra "$DB_EXTRA"; \
    fi



FROM python:slim-trixie

# 设置环境变量
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    TELLYMETA_SYSTEM_DIRS=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    mkvtoolnix \
    curl \
    ca-certificates \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /app/.venv /app/.venv

COPY . .
COPY --from=web /web/dist ./web/dist

RUN mkdir -p /var/lib/tellymeta /var/log/tellymeta \
    && install -m 755 docker/entrypoint.sh /usr/local/bin/tellymeta-entrypoint

VOLUME ["/var/lib/tellymeta", "/var/log/tellymeta"]

EXPOSE 5080

# 数据库、Telegram 连接或定时任务停止工作时标记为 unhealthy；首次启动需要执行数据库迁移，预留 2 分钟
HEALTHCHECK --interval=30s --timeout=10s --start-period=2m --start-interval=5s --retries=3 \
    CMD curl -fsS --noproxy '*' --max-time 8 "http://127.0.0.1:${port:-${PORT:-5080}}/healthz"

# 按 PUID / PGID 切换为普通用户后再启动
ENTRYPOINT ["tellymeta-entrypoint"]
CMD ["python", "main.py"]
