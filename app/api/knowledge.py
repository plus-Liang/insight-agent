"""P3b 知识库问答 HTTP 接口（``POST /api/v1/knowledge/ask``）。

只给 A 调用（服务间 ``X-Agent-Token`` + ``X-User-Id``），不暴露浏览器：A 的
``POST /api/v1/agent/knowledge/ask`` 是唯一公开入口。

本文件只做 HTTP：鉴权、请求体形状、统一错误体 ``{code,message}``、``Cache-Control: no-store``；
检索/作答/缓存在 ``app.knowledge.service``（便于复用与单测）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from app.api.sessions import NO_STORE, require_service_token
from app.knowledge.service import KnowledgeService
from app.orchestrator.session_contract import (
    CODE_INVALID_PARAM,
    MESSAGE_INVALID_PARAM,
    SessionApiError,
)

router = APIRouter(prefix="/api/v1", tags=["knowledge"])


class KnowledgeAskRequest(BaseModel):
    """B 内网请求体；``user_id`` 必须与 ``X-User-Id`` 一致。question 长度由服务层校验。"""

    model_config = ConfigDict(extra="ignore")

    user_id: int
    question: str | None = None


def _service(request: Request) -> KnowledgeService:
    service = getattr(request.app.state, "knowledge_service", None)
    if not isinstance(service, KnowledgeService):
        raise SessionApiError(503, "AGENT_UNAVAILABLE", "Agent 服务未就绪或暂时不可用")
    return service


@router.post("/knowledge/ask")
def ask(
    body: KnowledgeAskRequest,
    request: Request,
    user_id: int = Depends(require_service_token),
) -> JSONResponse:
    if body.user_id != user_id:
        raise SessionApiError(400, CODE_INVALID_PARAM, "user_id 必须与 X-User-Id 一致")
    payload = _service(request).ask(user_id=user_id, question=body.question)
    return JSONResponse(payload, headers=dict(NO_STORE))


__all__ = ["router"]