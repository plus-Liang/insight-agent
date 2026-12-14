"""P6-Agent 页的**响应契约层**：错误码/固定文案、响应白名单、派生口径。

与 ``session_service.py`` 分开的原因：契约（码/文案/字段）会被 A 代理、测试与页面共同引用，
放在一处便于评审逐条对照 ``方案-Agent页接真实数据.md`` §4/§5；服务层只关心状态与执行。

冻结要点：
- 错误体一律 ``{code,message}``（中文固定文案，不含上游正文/英文 reason）；
- 响应只回白名单字段（§4.1），``artifact`` 再按 ``summary/action_items/notes`` 重建，
  无 ``what``/无来源的 action_item 丢弃（零编造兜底）；
- ``source_task_ids`` 是**派生**字段（不新增存储）：``{task_id} ∪ action_items[].source_task_id``。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from app.orchestrator.result import meta_int
from app.orchestrator.store import Store

CODE_INVALID_PARAM = "INVALID_PARAM"
CODE_UNSUPPORTED_GOAL = "UNSUPPORTED_GOAL"
CODE_TOKEN_REQUIRED = "AGENT_TOKEN_REQUIRED"
CODE_FORBIDDEN = "AGENT_FORBIDDEN"
CODE_DISABLED = "AGENT_INTERNAL_DISABLED"
CODE_UNAVAILABLE = "AGENT_UNAVAILABLE"
CODE_BUSY = "AGENT_BUSY"
CODE_TASK_NOT_FOUND = "TASK_NOT_FOUND"
CODE_TASK_NOT_DONE = "TASK_NOT_DONE"
CODE_SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
CODE_SESSION_NOT_RETRYABLE = "SESSION_NOT_RETRYABLE"
CODE_QUOTA = "AGENT_QUOTA_EXCEEDED"
CODE_MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
CODE_BYOK_UNAVAILABLE = "BYOK_UNAVAILABLE"

MESSAGE_INVALID_PARAM = "请求参数不合法"
MESSAGE_UNSUPPORTED_GOAL = "暂时只支持三种：整理待办、本周回顾、复习计划"
MESSAGE_TOKEN_REQUIRED = "缺少 X-Agent-Token"
MESSAGE_FORBIDDEN = "X-Agent-Token 无效"
MESSAGE_DISABLED = "Agent 内网接口未启用（AGENT_INTERNAL_TOKEN 未配置）"
MESSAGE_UNAVAILABLE = "Agent 服务未就绪或暂时不可用"
MESSAGE_BUSY = "Agent 正在处理另一条请求，请约 5 秒后重试"
MESSAGE_TASK_NOT_FOUND = "材料不存在或无权访问"
MESSAGE_TASK_NOT_DONE = "这条材料还没处理完，完成后再让 Agent 分析"
MESSAGE_SESSION_NOT_FOUND = "会话不存在或无权访问"
MESSAGE_SESSION_NOT_RETRYABLE = "这次会话不需要重试"
MESSAGE_QUOTA = "本月 Agent 额度已用完（任务 + 对话合计 30 次），下月 1 日重置"
MESSAGE_MODEL_UNAVAILABLE = "当前部署没有可用的云端模型，暂时无法调用"
MESSAGE_BYOK_UNAVAILABLE = "你的模型 Key 不可用（未回退平台 Key），请检查 Key 后重试"

BUSY_RETRY_AFTER_SECONDS = 5
SESSION_ID_LENGTH = 32

#: 产物白名单（schema 之外再兜一层：多余键一律不透出）。
ARTIFACT_KEYS = ("summary", "action_items", "notes")
ACTION_ITEM_KEYS = ("id", "who", "what", "when", "source_turn", "source_task_id", "confidence")
PAYLOAD_KEYS = (
    "session_id",
    "status",
    "goal",
    "task_id",
    "attempt",
    "reused",
    "artifact",
    "source_task_ids",
    "stats",
    "error_code",
    "created_at",
    "started_at",
    "finished_at",
)
STATS_KEYS = ("llm_calls", "total_tokens", "steps", "latency_ms")


class SessionApiError(Exception):
    """B 侧固定错误：``{code,message}`` + HTTP 状态；消息不含上游正文。"""

    def __init__(self, status: int, code: str, message: str, *, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after


# ---------------------------------------------------------------- 白名单/派生


def _iso_or_none(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _text_or_none(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _source_ref(value: Any) -> int | str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip():
        text = value.strip()
        return int(text) if text.isdigit() else text
    return None


def _confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    number = float(value)
    if number != number:  # NaN
        return 0.0
    return min(1.0, max(0.0, number))


def whitelist_artifact(raw: Any) -> dict[str, Any] | None:
    """按契约重建 artifact：多余键丢弃；无 what/无来源的 action_item 丢弃（零编造兜底）。"""
    if not isinstance(raw, dict):
        return None
    summary = raw.get("summary")
    summary = summary.strip() if isinstance(summary, str) else ""
    notes_raw = raw.get("notes")
    notes = (
        [note.strip() for note in notes_raw if isinstance(note, str) and note.strip()]
        if isinstance(notes_raw, list)
        else []
    )
    items_raw = raw.get("action_items")
    items: list[dict[str, Any]] = []
    if isinstance(items_raw, list):
        for raw_item in items_raw:
            if not isinstance(raw_item, dict):
                continue
            what = _text_or_none(raw_item.get("what"))
            source_turn = _source_ref(raw_item.get("source_turn"))
            source_task_id = _source_ref(raw_item.get("source_task_id"))
            if what is None or (source_turn is None and source_task_id is None):
                continue
            items.append(
                {
                    "id": _text_or_none(raw_item.get("id")) or f"act-{len(items) + 1}",
                    "who": _text_or_none(raw_item.get("who")),
                    "what": what,
                    "when": _text_or_none(raw_item.get("when")),
                    "source_turn": source_turn,
                    "source_task_id": None if source_task_id is None else str(source_task_id),
                    "confidence": _confidence(raw_item.get("confidence")),
                }
            )
    return {"summary": summary, "action_items": items, "notes": notes}


def _artifact_of(store: Store, session_id: str) -> dict[str, Any] | None:
    raw = store.get_meta(session_id, "artifact")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return whitelist_artifact(parsed)


def _source_task_ids(task_id: int, artifact: dict[str, Any] | None) -> list[int]:
    """``{task_id} ∪ action_items[].source_task_id``（纯数字才收，去重升序）。"""
    found = {int(task_id)}
    if artifact is not None:
        for item in artifact.get("action_items", []):
            ref = item.get("source_task_id")
            if isinstance(ref, str) and ref.isdigit():
                found.add(int(ref))
    return sorted(found)


def build_payload(store: Store, session: dict[str, Any], *, reused: bool) -> dict[str, Any]:
    """B 的响应白名单（契约 §4.1）；不含 reason/model/debug/transcript。"""
    session_id = str(session["id"])
    status = str(session["status"])
    artifact = _artifact_of(store, session_id) if status == "succeeded" else None
    steps = store.list_steps(session_id)
    started, finished = _iso_or_none(session.get("started_at")), _iso_or_none(session.get("finished_at"))
    latency_ms = (
        max(0, int((finished - started).total_seconds() * 1000))
        if started is not None and finished is not None
        else None
    )
    return {
        "session_id": session_id,
        "status": status,
        "goal": session["goal"],
        "task_id": int(session["task_id"]),
        "attempt": int(session.get("attempt") or 1),
        "reused": bool(reused),
        "artifact": artifact,
        "source_task_ids": _source_task_ids(int(session["task_id"]), artifact),
        "stats": {
            "llm_calls": meta_int(store, session_id, "llm_calls"),
            "total_tokens": meta_int(store, session_id, "total_tokens"),
            "steps": len(steps),
            "latency_ms": latency_ms,
        },
        "error_code": session.get("error_code"),
        "created_at": session.get("created_at"),
        "started_at": session.get("started_at"),
        "finished_at": session.get("finished_at"),
    }


__all__ = [
    "ACTION_ITEM_KEYS",
    "ARTIFACT_KEYS",
    "PAYLOAD_KEYS",
    "STATS_KEYS",
    "SessionApiError",
    "build_payload",
    "whitelist_artifact",
]