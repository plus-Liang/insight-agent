"""FastAPI 入口：``/health``、``/version`` 与 P6-Agent 页的 sessions 编排接口。

sessions 接口（``app/api/sessions.py``）只接受服务间 ``X-Agent-Token`` + ``X-User-Id``，
不开放 CORS/docs/OpenAPI，也不对浏览器直连暴露——浏览器统一走 A 的代理。
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from app import __version__
from app.api.sessions import build_default_service, install_error_handlers, router as sessions_router
from app.config import get_settings
from app.log import configure_logging, get_logger


def build_commit() -> str:
    """镜像构建时注入的短 sha；本地/测试没有则回退 ``dev``。"""
    return os.environ.get("GIT_SHA", "").strip() or "dev"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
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
    # P6-Agent 页：会话受理 + 后台执行（单线程、全局并发 1）；构造不触网。
    app.state.session_service = build_default_service()
    try:
        yield
    finally:
        app.state.session_service.shutdown()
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

install_error_handlers(app)
app.include_router(sessions_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@app.get("/version")
def version() -> dict[str, str]:
    return {"version": __version__, "commit": build_commit()}