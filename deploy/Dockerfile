# xsgent 可选 HTTP 服务镜像（L0 示例：FastAPI + SSE + Redis 幂等 + MySQL 用量台账）
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir ".[service]"

ENV XSGENT_SERVICE_HOST=0.0.0.0 \
    XSGENT_SERVICE_PORT=8000
EXPOSE 8000

CMD ["xsgent-service"]
