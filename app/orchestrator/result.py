"""run 结果对象与“按会话重建结果”的只读逻辑。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from app.orchestrator.errors import reason_for
from app.orchestrator.store import Store


@dataclass
class RunResult:
    """一次 run 的交付物：状态 + 产物（仅成功时）+ 步骤/调用元数据。"""

    session_id: str
    status: str
    error_code: str | None = None
    reason: str | None = None
    artifact: dict[str, Any] | None = None
    reused: bool = False
    steps: list[dict[str, Any]] = field(default_factory=list)
    llm_calls: int = 0
    total_tokens: int = 0


def meta_int(store: Store, session_id: str, key: str) -> int:
    raw = store.get_meta(session_id, key)
    try:
        return max(0, int(raw)) if raw is not None else 0
    except ValueError:
        return 0


def load_result(store: Store, session: dict[str, Any], *, reused: bool) -> RunResult:
    """从既有会话读取结果（幂等复用路径），不触发任何 A 调用。"""
    session_id = session["id"]
    meta = store.list_meta(session_id)
    artifact: dict[str, Any] | None = None
    if session["status"] == "succeeded" and meta.get("artifact"):
        try:
            candidate = json.loads(meta["artifact"])
            artifact = candidate if isinstance(candidate, dict) else None
        except ValueError:
            artifact = None
    error_code = session.get("error_code")
    return RunResult(
        session_id=session_id,
        status=session["status"],
        error_code=error_code,
        reason=reason_for(error_code) if session["status"] == "failed" else None,
        artifact=artifact,
        reused=reused,
        steps=store.list_steps(session_id),
        llm_calls=meta_int(store, session_id, "llm_calls"),
        total_tokens=meta_int(store, session_id, "total_tokens"),
    )