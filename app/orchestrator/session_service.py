"""P6-Agent 页的会话服务层：受理 / 读取 / 重试 + 后台执行。

分层：``app/api/sessions.py`` 只做 HTTP（鉴权/路由/错误体）；``session_contract.py`` 放
错误码/固定文案/响应白名单；本模块只做状态与编排装配，便于复用与单测。

契约（``docs/项目/录音纪要平台/方案-Agent页接真实数据.md`` §3.4/§5.2/§6.5/§7）：
- 幂等键 ``(user_id, task_id, goal, attempt)``；POST 同键返回**最新 attempt**；
  失败后重试 ``attempt+1``，旧行保留；
- 全局并发 1、同用户并发 1（不同键 + 已有 active → ``AGENT_BUSY``；同键不算 busy）；
- **异步**：HTTP 只等到会话落库为 queued；后台单线程执行 ``Orchestrator.execute_session``，
  任何异常都必须把会话推到终态（绝不停在 queued/running）；
- **不写回**：执行链不调用 A 的候选/待办端点（静态守卫见 ``tests/test_sessions_api.py``）。
"""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import Executor, ThreadPoolExecutor
from typing import Any, Callable

from app.a_client import (
    AAuthError,
    AByokUnavailableError,
    AClientError,
    AModelUnavailableError,
    AQuotaError,
    ATaskNotFoundError,
    AInternalClient,
)
from app.config import ConfigError, get_settings, require_a_base_url, require_internal_token
from app.log import get_logger
from app.orchestrator.errors import TOOL_FAILED
from app.orchestrator.prompts import is_supported_goal
from app.orchestrator.runner import Orchestrator
from app.orchestrator.session_contract import (
    BUSY_RETRY_AFTER_SECONDS,
    CODE_BUSY,
    CODE_BYOK_UNAVAILABLE,
    CODE_DISABLED,
    CODE_MODEL_UNAVAILABLE,
    CODE_QUOTA,
    CODE_SESSION_NOT_FOUND,
    CODE_SESSION_NOT_RETRYABLE,
    CODE_TASK_NOT_DONE,
    CODE_TASK_NOT_FOUND,
    CODE_UNAVAILABLE,
    CODE_UNSUPPORTED_GOAL,
    MESSAGE_BUSY,
    MESSAGE_BYOK_UNAVAILABLE,
    MESSAGE_DISABLED,
    MESSAGE_MODEL_UNAVAILABLE,
    MESSAGE_QUOTA,
    MESSAGE_SESSION_NOT_FOUND,
    MESSAGE_SESSION_NOT_RETRYABLE,
    MESSAGE_TASK_NOT_DONE,
    MESSAGE_TASK_NOT_FOUND,
    MESSAGE_UNAVAILABLE,
    MESSAGE_UNSUPPORTED_GOAL,
    SessionApiError,
    build_payload,
)
from app.orchestrator.store import ACTIVE_STATUSES, TERMINAL_STATUSES, Store
from app.retrieval import MaterialsClient

logger = get_logger("sessions")


class SessionService:
    """会话受理/读取/重试 + 后台执行。``runner``/``task_loader`` 可注入（测试用）。"""

    def __init__(
        self,
        *,
        store: Store,
        runner: Callable[[str], None],
        task_loader: Callable[[int, int], dict[str, Any]],
        executor: Executor | None = None,
    ) -> None:
        self.store = store
        self._runner = runner
        self._task_loader = task_loader
        self._owns_executor = executor is None
        self._executor: Executor = executor or ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="agent-session"
        )
        self._lock = threading.Lock()

    # ---------------- public ----------------

    def start(self, *, user_id: int, task_id: int, goal: str) -> tuple[dict[str, Any], int]:
        """受理一次会话；返回 ``(payload, http_status)``（新会话恒为 queued 快照）。"""
        if not is_supported_goal(goal):
            raise SessionApiError(400, CODE_UNSUPPORTED_GOAL, MESSAGE_UNSUPPORTED_GOAL)
        self.store.init()
        self._preflight(task_id, user_id)

        with self._lock:
            existing = self.store.latest_by_key(str(user_id), str(task_id), goal)
            if existing is not None:
                status = 200 if existing["status"] in TERMINAL_STATUSES else 202
                return build_payload(self.store, existing, reused=True), status
            self._require_idle()
            session_id = uuid.uuid4().hex
            session, created = self.store.create_session(
                session_id, str(user_id), str(task_id), goal
            )
            if not created:  # pragma: no cover - 上面已查过 latest_by_key
                latest = self.store.latest_by_key(str(user_id), str(task_id), goal)
                return build_payload(self.store, latest or session, reused=True), 202
            payload = build_payload(self.store, session, reused=False)

        self._submit(session_id)
        logger.info(
            "session_accepted",
            extra={"session_id": session_id, "user_id": user_id, "task_id": task_id, "goal": goal},
        )
        return payload, 202

    def get(self, *, user_id: int, session_id: str) -> dict[str, Any]:
        # 新/被清空的 DB 上 GET 可能先于任何 POST：先幂等建表，避免 sqlite "no such table" 500
        self.store.init()
        session = self.store.get_session(session_id)
        if session is None or str(session["user_id"]) != str(user_id):
            raise SessionApiError(404, CODE_SESSION_NOT_FOUND, MESSAGE_SESSION_NOT_FOUND)
        return build_payload(self.store, session, reused=False)

    def retry(self, *, user_id: int, session_id: str) -> tuple[dict[str, Any], int]:
        self.store.init()
        session = self.store.get_session(session_id)
        if session is None or str(session["user_id"]) != str(user_id):
            raise SessionApiError(404, CODE_SESSION_NOT_FOUND, MESSAGE_SESSION_NOT_FOUND)
        if session["status"] != "failed":
            raise SessionApiError(409, CODE_SESSION_NOT_RETRYABLE, MESSAGE_SESSION_NOT_RETRYABLE)
        task_id, goal = int(session["task_id"]), str(session["goal"])
        if not is_supported_goal(goal):
            raise SessionApiError(400, CODE_UNSUPPORTED_GOAL, MESSAGE_UNSUPPORTED_GOAL)

        self.store.init()
        self._preflight(task_id, user_id)
        with self._lock:
            self._require_idle()
            attempt = self.store.next_attempt(str(user_id), str(task_id), goal)
            new_id = uuid.uuid4().hex
            new_session, created = self.store.create_session(
                new_id, str(user_id), str(task_id), goal, attempt=attempt
            )
            if not created:  # pragma: no cover - attempt 递增后不应撞键
                raise SessionApiError(409, CODE_SESSION_NOT_RETRYABLE, MESSAGE_SESSION_NOT_RETRYABLE)
            payload = build_payload(self.store, new_session, reused=False)

        self._submit(new_id)
        logger.info(
            "session_retried",
            extra={"session_id": new_id, "parent_session_id": session_id, "attempt": attempt},
        )
        return payload, 202

    def shutdown(self) -> None:
        if self._owns_executor:
            self._executor.shutdown(wait=False, cancel_futures=True)

    # ---------------- internals ----------------

    def _preflight(self, task_id: int, user_id: int) -> None:
        """读 A 的任务元数据：task 必须存在且 DONE（B 自己也查一次，不依赖 A 代理）。"""
        try:
            task = self._task_loader(task_id, user_id)
        except ConfigError:
            raise SessionApiError(503, CODE_DISABLED, MESSAGE_DISABLED) from None
        except ATaskNotFoundError:
            raise SessionApiError(404, CODE_TASK_NOT_FOUND, MESSAGE_TASK_NOT_FOUND) from None
        except AQuotaError:
            raise SessionApiError(429, CODE_QUOTA, MESSAGE_QUOTA) from None
        except AByokUnavailableError:
            raise SessionApiError(503, CODE_BYOK_UNAVAILABLE, MESSAGE_BYOK_UNAVAILABLE) from None
        except AModelUnavailableError:
            raise SessionApiError(503, CODE_MODEL_UNAVAILABLE, MESSAGE_MODEL_UNAVAILABLE) from None
        except AAuthError:
            raise SessionApiError(503, CODE_UNAVAILABLE, MESSAGE_UNAVAILABLE) from None
        except AClientError:
            raise SessionApiError(503, CODE_UNAVAILABLE, MESSAGE_UNAVAILABLE) from None
        status = task.get("status") if isinstance(task, dict) else None
        if status != "DONE":
            raise SessionApiError(409, CODE_TASK_NOT_DONE, MESSAGE_TASK_NOT_DONE)

    def _require_idle(self) -> None:
        if self.store.first_active_session() is not None:
            raise SessionApiError(
                429, CODE_BUSY, MESSAGE_BUSY, retry_after=BUSY_RETRY_AFTER_SECONDS
            )

    def _submit(self, session_id: str) -> None:
        try:
            self._executor.submit(self._run_guarded, session_id)
        except Exception:  # pragma: no cover - executor 已关闭/不可用
            logger.error("session_submit_failed", extra={"session_id": session_id})
            self._mark_failed(session_id)
            raise SessionApiError(503, CODE_UNAVAILABLE, MESSAGE_UNAVAILABLE) from None

    def _run_guarded(self, session_id: str) -> None:
        """后台执行：任何异常都要把会话推到终态（绝不停在 queued/running）。"""
        try:
            self._runner(session_id)
        except Exception as exc:  # noqa: BLE001 - 兜底；日志只留类型，不留正文
            logger.error(
                "session_runner_failed",
                extra={"session_id": session_id, "error_type": type(exc).__name__},
            )
            self._mark_failed(session_id)
            return
        self._ensure_terminal(session_id)

    def _ensure_terminal(self, session_id: str) -> None:
        session = self.store.get_session(session_id)
        if session is not None and session["status"] in ACTIVE_STATUSES:
            logger.warning("session_left_active", extra={"session_id": session_id})
            self._mark_failed(session_id)

    def _mark_failed(self, session_id: str) -> None:
        session = self.store.get_session(session_id)
        if session is None or session["status"] in TERMINAL_STATUSES:
            return
        try:
            self.store.finish(session_id, "failed", TOOL_FAILED)
        except RuntimeError:  # pragma: no cover - 并发终态竞争
            return


# ---------------------------------------------------------------- 默认装配


def build_default_service() -> SessionService:
    """生产装配：SQLite + 每次执行现建 A 客户端（执行后关闭），不做跨请求缓存。"""
    settings = get_settings()
    store = Store(settings.agent_db_path)

    def task_loader(task_id: int, user_id: int) -> dict[str, Any]:
        client = AInternalClient(require_a_base_url(settings), require_internal_token(settings))
        try:
            return client.get_task(task_id, user_id)
        finally:
            client.close()

    def runner(session_id: str) -> None:
        base, token = require_a_base_url(settings), require_internal_token(settings)
        client = AInternalClient(base, token)
        materials = MaterialsClient(base, token) if settings.agent_retrieval_enabled else None
        try:
            Orchestrator(
                store,
                client,
                materials_client=materials,
                retrieval_enabled=settings.agent_retrieval_enabled,
            ).execute_session(session_id)
        finally:
            client.close()
            if materials is not None:
                materials.close()

    return SessionService(store=store, runner=runner, task_loader=task_loader)


__all__ = ["SessionService", "build_default_service"]