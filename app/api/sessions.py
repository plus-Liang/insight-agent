"""B 的公共编排 HTTP 接口（P6-Agent 页，契约：``docs/项目/录音纪要平台/方案-Agent页接真实数据.md``）。

三个服务间端点（**只给 A 调用，不暴露浏览器**）：

- ``POST /api/v1/sessions``：受理一次会话（幂等；新的 → 202，已存在 → 200/202 + ``reused``）；
- ``GET  /api/v1/sessions/{session_id}``：轮询/读取（按 ``user_id`` 隔离，跨用户 404）；
- ``POST /api/v1/sessions/{session_id}/retry``：仅 ``failed`` 可重试（``attempt+1``，旧行保留）。

本文件只做 HTTP：鉴权、路由、统一错误体 ``{code,message}``、``Cache-Control: no-store``。
状态/幂等/后台执行/响应白名单在 ``app.orchestrator.session_service``（便于复用与单测）。
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from app.config import get_settings
from app.orchestrator.session_contract import (
    ACTION_ITEM_KEYS,  # noqa: F401 - 契约常量，测试/调用方从这里取
    ARTIFACT_KEYS,  # noqa: F401
    CODE_DISABLED,
    CODE_FORBIDDEN,
    CODE_INVALID_PARAM,
    CODE_SESSION_NOT_FOUND,
    CODE_TOKEN_REQUIRED,
    CODE_UNAVAILABLE,
    GOAL_ASK,
    MESSAGE_DISABLED,
    MESSAGE_FORBIDDEN,
    MESSAGE_INVALID_PARAM,
    MESSAGE_SESSION_NOT_FOUND,
    MESSAGE_TOKEN_REQUIRED,
    MESSAGE_UNAVAILABLE,
    PAYLOAD_KEYS,  # noqa: F401
    SESSION_ID_LENGTH,
    SessionApiError,
    build_payload,  # noqa: F401 - 供调用方/测试复用
)
from app.orchestrator.session_service import SessionService, build_default_service

NO_STORE = {"Cache-Control": "no-store"}

router = APIRouter(prefix="/api/v1", tags=["sessions"])


class SessionRequest(BaseModel):
    """B 内网请求体；``user_id`` 必须与 ``X-User-Id`` 一致。

    两种互斥形态（P0 多选是**新增**形态，单材料三键形态逐字节不变）：

    - 单材料：``task_id`` + ``goal``（白名单 action_items/weekly/study_plan）；
    - 多选：``material_ids``（1..5，去重）+ ``question`` + ``goal=ask``（可省略，默认 ask）。
    """

    model_config = ConfigDict(extra="ignore")

    user_id: int
    task_id: int | None = None
    goal: str | None = None
    material_ids: list[int] | None = None
    question: str | None = None
    #: D-376 会话 id：同一 id 下的多次提问共享短记忆（可选，≤64 字符）
    conversation_id: str | None = None
    #: D-382：material_ids 只作检索提示（先在这几条里找，无命中再全库）
    hint_mode: bool = False


class MergeRequest(BaseModel):
    """P1a 合并请求体；``session_ids`` 必须恰好两条、互不相同。"""

    model_config = ConfigDict(extra="ignore")

    user_id: int
    session_ids: list[str]
    question: str | None = None


def _problem(exc: SessionApiError) -> JSONResponse:
    headers = dict(NO_STORE)
    if exc.retry_after is not None:
        headers["Retry-After"] = str(exc.retry_after)
    return JSONResponse({"code": exc.code, "message": exc.message}, status_code=exc.status, headers=headers)


def install_error_handlers(app: FastAPI) -> None:
    """统一错误体 ``{code,message}``；请求体校验失败也归 400 ``INVALID_PARAM``（不回显细节）。"""

    @app.exception_handler(SessionApiError)
    async def _session_api_error(_: Request, exc: SessionApiError) -> JSONResponse:
        return _problem(exc)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, __: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            {"code": CODE_INVALID_PARAM, "message": MESSAGE_INVALID_PARAM},
            status_code=400,
            headers=dict(NO_STORE),
        )


def require_service_token(
    x_agent_token: str | None = Header(default=None, alias="X-Agent-Token"),
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
) -> int:
    """服务间鉴权：token（常量时间比较）+ X-User-Id；失败一律固定 ``{code,message}``。"""
    configured = get_settings().agent_internal_token.get_secret_value().strip()
    if not configured:
        raise SessionApiError(503, CODE_DISABLED, MESSAGE_DISABLED)
    provided = (x_agent_token or "").strip()
    if not provided:
        raise SessionApiError(401, CODE_TOKEN_REQUIRED, MESSAGE_TOKEN_REQUIRED)
    if not hmac.compare_digest(configured.encode("utf-8"), provided.encode("utf-8")):
        raise SessionApiError(403, CODE_FORBIDDEN, MESSAGE_FORBIDDEN)
    raw = (x_user_id or "").strip()
    if not raw.isdigit() or len(raw) > 19 or int(raw) <= 0:
        raise SessionApiError(400, CODE_INVALID_PARAM, "X-User-Id 必须是正整数")
    return int(raw)


def _service(request: Request) -> SessionService:
    service = getattr(request.app.state, "session_service", None)
    if not isinstance(service, SessionService):
        raise SessionApiError(503, CODE_UNAVAILABLE, MESSAGE_UNAVAILABLE)
    return service


def _is_session_id(value: str) -> bool:
    return (
        isinstance(value, str)
        and len(value) == SESSION_ID_LENGTH
        and all(ch in "0123456789abcdef" for ch in value)
    )


@router.post("/sessions", status_code=202)
def create_session(
    body: SessionRequest,
    request: Request,
    user_id: int = Depends(require_service_token),
) -> JSONResponse:
    if body.user_id != user_id:
        raise SessionApiError(400, CODE_INVALID_PARAM, "user_id 必须与 X-User-Id 一致")
    if body.material_ids is not None:
        # 多选形态：不接受 task_id；goal 只认 ask（省略 = ask）；question 必填（service 再校验长度）
        if body.task_id is not None or (body.goal is not None and body.goal != GOAL_ASK):
            raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
        if body.hint_mode:
            # D-382：用户选的材料作为"检索提示"（先在这几条里找，无命中再全库）
            payload, status = _service(request).start_auto(
                user_id=user_id, question=body.question or "",
                conversation_id=body.conversation_id, material_ids=body.material_ids,
            )
        else:
            payload, status = _service(request).start_multi(
                user_id=user_id, material_ids=body.material_ids, question=body.question,
                conversation_id=body.conversation_id,
            )
        return JSONResponse(payload, status_code=status, headers=dict(NO_STORE))
    if body.question is not None and body.task_id is None:
        # D-381：不选材料的自由提问 → 自动检索材料后再答
        if body.goal is not None and body.goal != GOAL_ASK:
            raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
        payload, status = _service(request).start_auto(
            user_id=user_id, question=body.question, conversation_id=body.conversation_id
        )
        return JSONResponse(payload, status_code=status, headers=dict(NO_STORE))
    # 单材料形态（与 P6 原有行为逐字节一致）
    if body.task_id is None or body.goal is None or body.question is not None:
        raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
    payload, status = _service(request).start(
        user_id=user_id, task_id=body.task_id, goal=body.goal,
        conversation_id=body.conversation_id,
    )
    return JSONResponse(payload, status_code=status, headers=dict(NO_STORE))


@router.get("/sessions")
def list_sessions(
    request: Request,
    limit: int = 20,
    user_id: int = Depends(require_service_token),
) -> JSONResponse:
    """P1a 回答历史：只回白名单字段（summary <= 120 字、has_action_items）。"""
    return JSONResponse(
        _service(request).list_sessions(user_id=user_id, limit=limit),
        headers=dict(NO_STORE),
    )


@router.post("/sessions/merge")
def merge_sessions(
    body: MergeRequest,
    request: Request,
    user_id: int = Depends(require_service_token),
) -> JSONResponse:
    """P1a 合并两条回答；校验/合并都在服务层，HTTP 只做鉴权与统一错误体。"""
    if body.user_id != user_id:
        raise SessionApiError(400, CODE_INVALID_PARAM, "user_id 必须与 X-User-Id 一致")
    payload = _service(request).merge(
        user_id=user_id,
        session_ids=body.session_ids,
        question=body.question,
    )
    return JSONResponse(payload, headers=dict(NO_STORE))


@router.get("/sessions/{session_id}")
def read_session(
    session_id: str,
    request: Request,
    user_id: int = Depends(require_service_token),
) -> JSONResponse:
    if not _is_session_id(session_id):
        raise SessionApiError(404, CODE_SESSION_NOT_FOUND, MESSAGE_SESSION_NOT_FOUND)
    return JSONResponse(
        _service(request).get(user_id=user_id, session_id=session_id),
        headers=dict(NO_STORE),
    )


@router.post("/sessions/{session_id}/retry", status_code=202)
def retry_session(
    session_id: str,
    request: Request,
    user_id: int = Depends(require_service_token),
) -> JSONResponse:
    if not _is_session_id(session_id):
        raise SessionApiError(404, CODE_SESSION_NOT_FOUND, MESSAGE_SESSION_NOT_FOUND)
    payload, status = _service(request).retry(user_id=user_id, session_id=session_id)
    return JSONResponse(payload, status_code=status, headers=dict(NO_STORE))


__all__ = [
    "SessionApiError",
    "SessionService",
    "build_default_service",
    "build_payload",
    "install_error_handlers",
    "router",
]
