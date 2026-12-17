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

import json
import threading
import uuid
from concurrent.futures import Executor, ThreadPoolExecutor
from pathlib import Path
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
from app.orchestrator.errors import TIMEOUT, TOOL_FAILED
from app.orchestrator.prompts import is_supported_goal
from app.orchestrator.runner import Orchestrator
from app.orchestrator.merge import (
    artifact_of,
    build_history_item,
    merge_sessions,
    validate_merge_ids,
)
from app.orchestrator.session_contract import (
    BUSY_RETRY_AFTER_SECONDS,
    CODE_BUSY,
    CODE_BYOK_UNAVAILABLE,
    CODE_DISABLED,
    CODE_INVALID_PARAM,
    CODE_MODEL_UNAVAILABLE,
    CODE_QUOTA,
    CODE_SESSION_NOT_FOUND,
    CODE_SESSION_NOT_RETRYABLE,
    CODE_SESSION_NOT_SUCCEEDED,
    CODE_TASK_NOT_DONE,
    CODE_TASK_NOT_FOUND,
    CODE_UNAVAILABLE,
    CODE_UNSUPPORTED_GOAL,
    GOAL_ASK,
    auto_key,
    MAX_HISTORY_LIMIT,
    MAX_MATERIALS,
    MAX_QUESTION_CHARS,
    MESSAGE_BUSY,
    MESSAGE_BYOK_UNAVAILABLE,
    MESSAGE_DISABLED,
    MESSAGE_INVALID_PARAM,
    MESSAGE_MODEL_UNAVAILABLE,
    MESSAGE_QUOTA,
    MESSAGE_SESSION_NOT_FOUND,
    MESSAGE_SESSION_NOT_RETRYABLE,
    MESSAGE_SESSION_NOT_SUCCEEDED,
    MESSAGE_TASK_NOT_DONE,
    MESSAGE_TASK_NOT_FOUND,
    MESSAGE_UNAVAILABLE,
    MESSAGE_UNSUPPORTED_GOAL,
    SessionApiError,
    build_payload,
    material_key,
    parse_material_ids,
)
from app.orchestrator.store import ACTIVE_STATUSES, TERMINAL_STATUSES, Store
from app.retrieval import MaterialsClient

logger = get_logger("sessions")

#: t9/R1：进程重启/取消后遗留的 active 会话统一回收成这个码。
#: 用 ``TIMEOUT`` 是因为它在 §5.2 白名单内（A 有固定文案、且 failed 可 retry）；
#: 语义更准的 ``INTERRUPTED`` 需要同步契约 §5.2 与 A 的白名单，v1 不复用（详见 t9 报告）。
ORPHAN_ERROR_CODE = TIMEOUT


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

    def start(
        self, *, user_id: int, task_id: int, goal: str, conversation_id: str | None = None
    ) -> tuple[dict[str, Any], int]:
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
            if conversation_id:
                # D-376：必须在 _submit 之前落库（后台线程一启动就会读历史）
                self.store.set_meta(session_id, "conversation_id", str(conversation_id))
            payload = build_payload(self.store, session, reused=False)

        self._submit(session_id)
        logger.info(
            "session_accepted",
            extra={"session_id": session_id, "user_id": user_id, "task_id": task_id, "goal": goal},
        )
        return payload, 202

    def start_multi(
        self, *, user_id: int, material_ids: list[int], question: str,
        conversation_id: str | None = None,
    ) -> tuple[dict[str, Any], int]:
        """P0 多选：1..5 条材料 + 自由问题 → goal=ask 会话；返回 ``(payload, http_status)``。

        幂等键包含**问题指纹**（见 :func:`material_key`）：同一批材料问两个不同问题，是两个会话。
        预检顺序与单材料一致：入参 → 材料归属/未删 → 全部 DONE → 并发闸；额度由 A 代理预检。
        """
        ids = self._normalize_material_ids(material_ids)
        text = self._normalize_question(question)
        self.store.init()
        self._preflight_many(ids, user_id)
        key = material_key(ids, text)

        with self._lock:
            existing = self.store.latest_by_key(str(user_id), key, GOAL_ASK)
            if existing is not None:
                status = 200 if existing["status"] in TERMINAL_STATUSES else 202
                return build_payload(self.store, existing, reused=True), status
            self._require_idle()
            session_id = uuid.uuid4().hex
            session, created = self.store.create_session(session_id, str(user_id), key, GOAL_ASK)
            if not created:  # pragma: no cover - 上面已查过 latest_by_key
                latest = self.store.latest_by_key(str(user_id), key, GOAL_ASK)
                return build_payload(self.store, latest or session, reused=True), 202
            # 必须先落 question/material_ids 再 submit：后台线程（测试里是同步执行器）
            # 一启动就会读这两项，晚一步写就会让会话失败成 TOOL_FAILED。
            self.store.set_meta(session_id, "question", text)
            self.store.set_meta(
                session_id, "material_ids", json.dumps([str(value) for value in ids])
            )
            if conversation_id:
                self.store.set_meta(session_id, "conversation_id", str(conversation_id))
            payload = build_payload(self.store, session, reused=False)

        self._submit(session_id)
        logger.info(
            "session_accepted_multi",
            extra={
                "session_id": session_id,
                "user_id": user_id,
                "materials": len(ids),
                "goal": GOAL_ASK,
            },
        )
        return payload, 202

    def start_auto(
        self, *, user_id: int, question: str, conversation_id: str | None = None,
        material_ids: list[int] | None = None,
    ) -> tuple[dict[str, Any], int]:
        """D-381：用户不选材料 → 建 goal=ask 会话，执行时自动检索候选材料。"""
        text = self._normalize_question(question)
        hints = self._normalize_material_ids(material_ids) if material_ids else []
        self.store.init()
        key = auto_key(text, hints)
        with self._lock:
            existing = self.store.latest_by_key(str(user_id), key, GOAL_ASK)
            if existing is not None:
                status = 200 if existing["status"] in TERMINAL_STATUSES else 202
                return build_payload(self.store, existing, reused=True), status
            self._require_idle()
            session_id = uuid.uuid4().hex
            session, created = self.store.create_session(session_id, str(user_id), key, GOAL_ASK)
            if not created:  # pragma: no cover
                latest = self.store.latest_by_key(str(user_id), key, GOAL_ASK)
                return build_payload(self.store, latest or session, reused=True), 202
            self.store.set_meta(session_id, "question", text)
            if hints:
                self.store.set_meta(
                    session_id, "hint_material_ids", json.dumps([str(v) for v in hints])
                )
            if conversation_id:
                self.store.set_meta(session_id, "conversation_id", str(conversation_id))
            payload = build_payload(self.store, session, reused=False)
        self._submit(session_id)
        logger.info("session_accepted_auto", extra={"session_id": session_id, "user_id": user_id})
        return payload, 202

    def get(self, *, user_id: int, session_id: str) -> dict[str, Any]:
        # 新/被清空的 DB 上 GET 可能先于任何 POST：先幂等建表，避免 sqlite "no such table" 500
        self.store.init()
        session = self.store.get_session(session_id)
        if session is None or str(session["user_id"]) != str(user_id):
            raise SessionApiError(404, CODE_SESSION_NOT_FOUND, MESSAGE_SESSION_NOT_FOUND)
        return build_payload(self.store, session, reused=False)

    def list_sessions(self, *, user_id: int, limit: int = MAX_HISTORY_LIMIT) -> dict[str, Any]:
        """P1a 回答历史：当前用户最近 ``limit`` 条终态回答（只读）。"""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > MAX_HISTORY_LIMIT:
            raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
        self.store.init()
        rows = self.store.list_sessions(str(user_id), limit=limit)
        return {"items": [build_history_item(self.store, row) for row in rows]}

    def merge(
        self,
        *,
        user_id: int,
        session_ids: Any,
        question: Any = None,
    ) -> dict[str, Any]:
        """P1a 合并两条回答：同用户 + 两条都 succeeded + 不同 + 恰好两条。

        只读：不建会话、不调模型、不写回待办；产物合并严格限定在两条会话的 artifact 上。
        """
        ids = validate_merge_ids(session_ids)
        self._normalize_merge_question(question)
        self.store.init()
        records: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
        for session_id in ids:
            session = self.store.get_session(session_id)
            if session is None or str(session["user_id"]) != str(user_id):
                raise SessionApiError(404, CODE_SESSION_NOT_FOUND, MESSAGE_SESSION_NOT_FOUND)
            if str(session.get("status")) != "succeeded":
                raise SessionApiError(
                    409, CODE_SESSION_NOT_SUCCEEDED, MESSAGE_SESSION_NOT_SUCCEEDED
                )
            records.append((session, artifact_of(self.store, session)))
        payload = merge_sessions(records)
        logger.info(
            "sessions_merged",
            extra={
                "user_id": user_id,
                "sessions": len(ids),
                "action_items": payload["stats"]["action_items"],
                "conflicts": payload["stats"]["conflicts"],
            },
        )
        return payload

    @staticmethod
    def _normalize_merge_question(question: Any) -> str:
        """可选的合并问题：只做长度校验，不参与确定性合并（契约未要求改写）。"""
        if question is None:
            return ""
        if not isinstance(question, str):
            raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
        text = question.strip()
        if len(text) > MAX_QUESTION_CHARS:
            raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
        return text

    def retry(self, *, user_id: int, session_id: str) -> tuple[dict[str, Any], int]:
        self.store.init()
        session = self.store.get_session(session_id)
        if session is None or str(session["user_id"]) != str(user_id):
            raise SessionApiError(404, CODE_SESSION_NOT_FOUND, MESSAGE_SESSION_NOT_FOUND)
        if session["status"] != "failed":
            raise SessionApiError(409, CODE_SESSION_NOT_RETRYABLE, MESSAGE_SESSION_NOT_RETRYABLE)
        goal = str(session["goal"])
        if goal == GOAL_ASK:
            return self._retry_multi(session, user_id, session_id)
        task_id = int(session["task_id"])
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

    def _retry_multi(
        self, session: dict[str, Any], user_id: int, session_id: str
    ) -> tuple[dict[str, Any], int]:
        """多选会话重试：材料列表取自会话行，问题取自 ``run_meta.question``（不重新问用户）。"""
        key = str(session["task_id"])
        ids = parse_material_ids(key)
        question = self.store.get_meta(session_id, "question") or ""
        if not ids or not question:
            # 会话行缺失必要上下文（历史脏数据）：不可重试，避免用空问题再花一次额度
            raise SessionApiError(409, CODE_SESSION_NOT_RETRYABLE, MESSAGE_SESSION_NOT_RETRYABLE)
        self._preflight_many(ids, user_id)
        with self._lock:
            self._require_idle()
            attempt = self.store.next_attempt(str(user_id), key, GOAL_ASK)
            new_id = uuid.uuid4().hex
            new_session, created = self.store.create_session(
                new_id, str(user_id), key, GOAL_ASK, attempt=attempt
            )
            if not created:  # pragma: no cover - attempt 递增后不应撞键
                raise SessionApiError(409, CODE_SESSION_NOT_RETRYABLE, MESSAGE_SESSION_NOT_RETRYABLE)
            self.store.set_meta(new_id, "question", question)
            self.store.set_meta(
                new_id, "material_ids", json.dumps([str(value) for value in ids])
            )
            payload = build_payload(self.store, new_session, reused=False)

        self._submit(new_id)
        logger.info(
            "session_retried_multi",
            extra={
                "session_id": new_id,
                "parent_session_id": session_id,
                "attempt": attempt,
                "materials": len(ids),
            },
        )
        return payload, 202

    def shutdown(self) -> None:
        """优雅停机（t9/R1）：先等在跑的会话收尾（compose ``stop_grace_period`` 兜住 120s 预算），
        再把被取消/未落终态的 active 行回收成 failed——绝不能留下一行让下次启动永久 429。

        注入的 executor（测试替身）不归本服务关闭，但仍做同一套回收，保证 SIGTERM 语义一致。
        若收尾时间超过 compose 的 ``stop_grace_period``，Docker 会 SIGKILL；那种情况由
        ``reclaim_orphans_at_startup()`` 在下次启动兜底。
        """
        if self._owns_executor:
            self._executor.shutdown(wait=True, cancel_futures=True)
        self._reclaim_active("shutdown")

    def reclaim_orphans_at_startup(self) -> int:
        """启动时幂等回收上次进程遗留的 ``queued/running`` 行（t9/R1）。

        - DB 文件不存在 → 直接返回 0（不创建空库文件，``/health`` 不受影响）；
        - 只动 active 行，返回回收条数；同一进程重复调用必为 0。
        """
        return self._reclaim_active("startup")

    # ---------------- internals ----------------

    def _db_exists(self) -> bool:
        return self.store.path != ":memory:" and Path(self.store.path).exists()

    def _reclaim_active(self, reason: str) -> int:
        if not self._db_exists():
            return 0
        try:
            self.store.init()  # 幂等；确保老库表存在再 UPDATE
            count = self.store.reclaim_active(ORPHAN_ERROR_CODE)
        except Exception as exc:  # noqa: BLE001 - 回收失败不能掩盖进程生死；只记类型
            logger.error(
                "orphan_reclaim_failed",
                extra={"reason": reason, "error_type": type(exc).__name__},
            )
            return 0
        if count:
            logger.warning(
                "orphan_sessions_reclaimed",
                extra={"reason": reason, "count": count, "error_code": ORPHAN_ERROR_CODE},
            )
        return count

    def _preflight(self, task_id: int, user_id: int) -> None:
        """读 A 的任务元数据：task 必须存在且 DONE（B 自己也查一次，不依赖 A 代理）。"""
        status = self._load_task_status(task_id, user_id)
        if status != "DONE":
            raise SessionApiError(409, CODE_TASK_NOT_DONE, MESSAGE_TASK_NOT_DONE)

    def _preflight_many(self, material_ids: list[int], user_id: int) -> None:
        """多选预检：1..5 条**全部**属于当前用户、未软删、DONE；任一不满足即按单材料同码拒绝。"""
        for task_id in material_ids:
            status = self._load_task_status(task_id, user_id)
            if status != "DONE":
                raise SessionApiError(409, CODE_TASK_NOT_DONE, MESSAGE_TASK_NOT_DONE)

    def _load_task_status(self, task_id: int, user_id: int) -> Any:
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
        return task.get("status") if isinstance(task, dict) else None

    # ---------------- 多选入参归一化 ----------------

    @staticmethod
    def _normalize_material_ids(material_ids: Any) -> list[int]:
        """1..5 个正整数、不允许重复、不允许缺省；不合法 → 400 INVALID_PARAM。"""
        if not isinstance(material_ids, (list, tuple)):
            raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
        if len(material_ids) < 1 or len(material_ids) > MAX_MATERIALS:
            raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
        ids: list[int] = []
        for value in material_ids:
            if isinstance(value, bool):
                raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
            try:
                parsed = int(str(value).strip())
            except (TypeError, ValueError):
                raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM) from None
            if parsed <= 0:
                raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
            ids.append(parsed)
        if len(set(ids)) != len(ids):
            raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
        return ids

    @staticmethod
    def _normalize_question(question: Any) -> str:
        text = question.strip() if isinstance(question, str) else ""
        if not text or len(text) > MAX_QUESTION_CHARS:
            raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
        return text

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
    """生产装配：SQLite + 每次执行现建 A 客户端（执行后关闭），不做跨请求缓存。

    启动即回收上次进程遗留的 active 会话（t9/R1）；DB 不存在时是 no-op，不创建空库。
    """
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

    service = SessionService(store=store, runner=runner, task_loader=task_loader)
    service.reclaim_orphans_at_startup()
    return service


__all__ = ["SessionService", "build_default_service"]
