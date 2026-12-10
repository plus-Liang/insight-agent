"""FastAPI 入口：只提供 ``/health`` 与 ``/version``（编排在 P5-C4）。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from app import __version__
from app.config import get_settings
from app.log import configure_logging, get_logger


def build_commit() -> str:
    """镜像构建时注入的短 sha；本地/测试没有则回退 ``dev``。"""
    return os.environ.get("GIT_SHA", "").strip() or "dev"


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    configure_logging(os.environ.get("AGENT_LOG_LEVEL", "INFO"))
    log = get_logger("main")
    settings = get_settings()
    token_configured = bool(settings.agent_internal_token.get_secret_value().strip())
    # 只记录“是否配置”，绝不记录 token 本身
    log.info(
        "agent_startup",
        extra={
            "version": __version__,
            "commit": build_commit(),
            "a_base_url": settings.a_base_url,
            "db_path": settings.agent_db_path,
            "token_configured": token_configured,
        },
    )
    yield
    log.info("agent_shutdown")


# 只绑 127.0.0.1（compose）；不开放 docs/openapi，减少无关暴露面
app = FastAPI(
    title="insight-agent",
    version=__version__,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@app.get("/version")
def version() -> dict[str, str]:
    return {"version": __version__, "commit": build_commit()}