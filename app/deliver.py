"""P5-C6：B → A 候选行动项交付（只投候选，不自动写待办）。

边界（与 §0 一致，写死）：
- **只读 C4 已落库的产物**（``run_meta.artifact`` 里的 ``action_items``），不读/不写 A 数据库，
  不把材料正文落盘、不把 transcript 发出去；
- 只 POST A 的 ``/api/v1/internal/agent/candidates``（``X-Agent-Token`` + ``X-User-Id``），
  **不调用** ``/internal/agent/todos``：写待办必须由用户在 A 详情页勾选确认；
- 每个候选带稳定 ``agent_item_id = sha256(task_id|session_id|action_item_id)``，
  同一次会话重复投递在 A 侧按 ``(task_id, session_id)`` 幂等；
- 失败映射明确且**不重试**（超时 → ``ATimeoutError``；401/403 → ``AAuthError``；
  其它 4xx/5xx/坏 JSON → ``AClientError``/``ABadResponseError``），异常文本不含 token/正文；
- 没有 action_items 时**不发请求**。

用法（人工/集成验收；必须在 B 容器或本机配置了 ``AGENT_INTERNAL_TOKEN`` 的环境执行）::

    python -m app.deliver --task 9 --session <session_id> --user 1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass
from typing import Any, Sequence

import httpx

from app.a_client import AAuthError, ABadResponseError, AClientError, ATimeoutError
from app.config import ConfigError, get_settings, require_a_base_url, require_internal_token
from app.log import configure_logging, get_logger
from app.orchestrator.store import Store

CANDIDATES_PATH = "/api/v1/internal/agent/candidates"
DEFAULT_TIMEOUT_S = 20.0
MAX_ITEMS = 50
ITEM_KEYS = (
    "agent_item_id",
    "who",
    "what",
    "when",
    "source_turn",
    "source_task_id",
    "confidence",
)

logger = get_logger("deliver")


@dataclass(frozen=True)
class DeliveryResult:
    """一次交付的结果：``posted`` 本次发送条数，``stored`` A 侧累计候选条数。"""

    posted: int
    stored: int


# ---------------------------------------------------------------- item 组装


def agent_item_id(task_id: str | int, session_id: str, action_item_id: str) -> str:
    """稳定 id：同一 (task, session, action_item) 永远得到同一个值（64 位 hex）。"""
    raw = f"{task_id}|{session_id}|{action_item_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _source_turn(value: Any) -> int | str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and value.strip():
        text = value.strip()
        return int(text) if text.isdigit() else text
    return None


def _source_task_id(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return str(value)
    return _text(value)


def _confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    number = float(value)
    if number != number:  # NaN
        return 0.0
    return min(1.0, max(0.0, number))


def build_candidates(
    *, task_id: str | int, session_id: str, action_items: Any
) -> list[dict[str, Any]]:
    """把已校验的 artifact.action_items 转成 A 的候选 items（只保留契约字段）。

    - 缺 ``what`` / 两个来源都为空 → 丢弃（A 侧也会再丢一次，双保险）；
    - 多余字段一律不传（不把 transcript/备注/模型原话带出 B）；
    - 单次 ≤ 50 条（A 的硬上限）。
    """
    if not isinstance(action_items, list):
        return []
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    dropped = 0
    for index, raw in enumerate(action_items, start=1):
        if not isinstance(raw, dict):
            dropped += 1
            continue
        what = _text(raw.get("what"))
        if what is None:
            dropped += 1
            continue
        source_turn = _source_turn(raw.get("source_turn"))
        source_task_id = _source_task_id(raw.get("source_task_id"))
        if source_turn is None and source_task_id is None:
            dropped += 1
            continue
        raw_id = _text(raw.get("id")) or f"item-{index}"
        item_id = agent_item_id(task_id, session_id, raw_id)
        if item_id in seen:
            dropped += 1
            continue
        seen.add(item_id)
        items.append(
            {
                "agent_item_id": item_id,
                "who": _text(raw.get("who")),
                "what": what,
                "when": _text(raw.get("when")),
                "source_turn": source_turn,
                "source_task_id": source_task_id,
                "confidence": _confidence(raw.get("confidence")),
            }
        )
        if len(items) >= MAX_ITEMS:
            break
    if dropped:
        logger.warning("candidate_items_dropped", extra={"dropped": dropped})
    return items


# ---------------------------------------------------------------- HTTP 交付


def post_candidates(
    *,
    base_url: str,
    token: str,
    user_id: str | int,
    task_id: str | int,
    session_id: str,
    items: list[dict[str, Any]],
    timeout: float = DEFAULT_TIMEOUT_S,
    http_client: httpx.Client | None = None,
) -> DeliveryResult:
    """POST 候选到 A；无 items → 不创建请求、不调用 A。

    ``http_client`` 可注入（测试用 MockTransport）；生产路径按 ``base_url`` 新建 client。
    """
    posted = len(items)
    if posted == 0:
        return DeliveryResult(posted=0, stored=0)
    if not token or not token.strip():
        raise AAuthError("AGENT_INTERNAL_TOKEN is not configured; refusing to call A")
    if not base_url or not base_url.strip():
        raise AClientError("A base_url is required")

    body = {
        "user_id": _int_id(user_id, "user_id"),
        "task_id": _int_id(task_id, "task_id"),
        "session_id": session_id,
        "items": items[:MAX_ITEMS],
    }
    headers = {"X-Agent-Token": token.strip(), "X-User-Id": str(body["user_id"]),
               "Accept": "application/json"}
    owns_client = http_client is None
    client = http_client or httpx.Client(
        base_url=base_url.rstrip("/"),
        timeout=httpx.Timeout(timeout, connect=min(5.0, timeout)),
    )
    try:
        response = client.post(CANDIDATES_PATH, headers=headers, json=body)
    except httpx.TimeoutException:
        raise ATimeoutError("A candidates API timed out") from None
    except httpx.HTTPError:
        raise AClientError("A candidates API is unreachable") from None
    finally:
        if owns_client:
            client.close()

    status = response.status_code
    if status in (401, 403):
        raise AAuthError(f"A candidates API rejected the service credentials (status={status})")
    if status == 429:
        raise AClientError("A candidates API quota exceeded (status=429)")
    if status >= 400:
        raise AClientError(f"A candidates API returned an error (status={status})")
    try:
        payload = response.json()
    except ValueError:
        raise ABadResponseError("A candidates API returned a non-JSON body") from None
    if not isinstance(payload, dict):
        raise ABadResponseError("A candidates API payload must be a JSON object")
    stored = payload.get("stored")
    if isinstance(stored, bool) or not isinstance(stored, int) or stored < 0:
        raise ABadResponseError("A candidates API payload must contain a non-negative integer stored")
    return DeliveryResult(posted=posted, stored=stored)


def _int_id(value: str | int, name: str) -> int:
    if isinstance(value, bool):
        raise AClientError(f"{name} must be a positive integer")
    if isinstance(value, int):
        if value > 0:
            return value
        raise AClientError(f"{name} must be a positive integer")
    text = str(value).strip()
    if text.isdigit() and int(text) > 0:
        return int(text)
    raise AClientError(f"{name} must be a positive integer")


# ---------------------------------------------------------------- 会话交付


def load_action_items(store: Store, session_id: str) -> list[dict[str, Any]]:
    """从 C4 落库的 ``run_meta.artifact`` 读 action_items；无产物/失败会话 → []。"""
    raw = store.get_meta(session_id, "artifact")
    if not raw:
        return []
    try:
        artifact = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(artifact, dict):
        return []
    items = artifact.get("action_items")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def deliver_session(
    store: Store,
    *,
    session_id: str,
    user_id: str | int,
    task_id: str | int,
    base_url: str,
    token: str,
    timeout: float = DEFAULT_TIMEOUT_S,
    http_client: httpx.Client | None = None,
) -> DeliveryResult:
    """读取一次 C4 会话的产物并投递候选；没有 action_items 时不调用 A。"""
    items = build_candidates(
        task_id=task_id,
        session_id=session_id,
        action_items=load_action_items(store, session_id),
    )
    return post_candidates(
        base_url=base_url,
        token=token,
        user_id=user_id,
        task_id=task_id,
        session_id=session_id,
        items=items,
        timeout=timeout,
        http_client=http_client,
    )


# ---------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.deliver",
        description="deliver a session's action_items to A as candidate todos (never writes todos)",
    )
    parser.add_argument("--task", required=True, help="A task id (numeric)")
    parser.add_argument("--session", required=True, help="B session id from app.cli run")
    parser.add_argument("--user", default=os.environ.get("AGENT_USER_ID", "1"))
    parser.add_argument("--base-url", default=None, help="A base URL override (default: A_BASE_URL)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging(os.environ.get("AGENT_LOG_LEVEL", "INFO"), stream=sys.stderr)
    settings = get_settings()
    try:
        base_url = (args.base_url or require_a_base_url(settings)).rstrip("/")
        token = require_internal_token(settings)
    except ConfigError as exc:
        print("failed")
        print(f"reason: {exc}")
        return 1
    store = Store(settings.agent_db_path)
    try:
        result = deliver_session(
            store,
            session_id=args.session,
            user_id=args.user,
            task_id=args.task,
            base_url=base_url,
            token=token,
            timeout=args.timeout,
        )
    except (AClientError, AAuthError, ABadResponseError, ATimeoutError) as exc:
        print("failed")
        print(f"error_code: {getattr(exc, 'code', 'TOOL_FAILED')}")
        print(f"reason: {type(exc).__name__}")
        return 1
    print("succeeded")
    print(f"posted: {result.posted}")
    print(f"stored: {result.stored}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())