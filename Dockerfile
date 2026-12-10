# insight-agent —— B 服务骨架（Python 3.12 + FastAPI + uvicorn）
# 构建：docker build -t insight-agent:test .
# 运行：docker compose --profile agent up -d（默认 up 不启动本服务）

ARG REGISTRY_PREFIX=
FROM ${REGISTRY_PREFIX}python:3.12-slim

# 国内网络可用默认镜像源；海外环境用 --build-arg PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
# 构建标识短 sha（deploy 侧注入；本地默认 dev），由 /version 返回
ARG GIT_SHA=dev

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    GIT_SHA=${GIT_SHA} \
    AGENT_DB_PATH=./data/agent.db

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -i "${PIP_INDEX_URL}" -r requirements.txt

# 非 root 运行：固定 uid/gid 10001
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin app

# 只复制运行所需代码；不复制 .env / 测试 / 文档（镜像里不含任何密钥）
COPY app ./app
COPY agent ./agent
RUN mkdir -p /app/data && touch /app/data/.gitkeep && chown -R 10001:10001 /app

USER 10001

EXPOSE 8090

# 镜像自带 healthcheck，compose 直接继承（slim 镜像无 curl，用 python 探活）
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=2).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8090"]