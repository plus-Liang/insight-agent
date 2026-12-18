"""P1a：回答历史 + 两条回答合并（纯读，不新增会话、不写回）。

契约（任务卡 P1a）：

- 历史列表每项只回 ``session_id / goal / status / source_task_ids / created_at /
  summary(<=120 字)``；reason/transcript 一类的内部字段永不出现在这里；
- 合并只接受**同一用户**的两条 ``succeeded`` 会话，且两条不能相同；
- 合并是确定性的（不调模型）：summary 拼接、sources 去重、notes 去重，
  最后输出 summary/sources/notes/stats；
- 去重口径：来源按 ``(task_id, turn)`` 去重，notes 按去空白后的全文去重。

归一化只做去首尾空白；不改原文展示值。
"""

from __future__ import annotations

import json
from typing import Any

from app.orchestrator.session_contract import (
    CODE_INVALID_PARAM,
    GOAL_ASK,
    HISTORY_SUMMARY_CHARS,
    MERGE_SOURCE_LIMIT,
    MERGE_SESSIONS,
    MESSAGE_INVALID_PARAM,
    SessionApiError,
    parse_material_ids,
    whitelist_artifact,
    whitelist_artifact_with_sources,
)
from app.orchestrator.store import Store


# ---------------------------------------------------------------- 历史列表


def build_history_item(store: Store, session: dict[str, Any]) -> dict[str, Any]:
    """把一行 session 变成历史列表项（只含契约字段，不泄漏 meta/transcript/reason）。"""
    session_id = str(session["id"])
    goal = str(session.get("goal") or "")
    status = str(session.get("status") or "")
    artifact = artifact_of(store, session) if status == "succeeded" else None
    summary = _clean((artifact or {}).get("summary")) or ""
    if len(summary) > HISTORY_SUMMARY_CHARS:
        summary = summary[: HISTORY_SUMMARY_CHARS - 1] + "…"
    return {
        "session_id": session_id,
        "goal": goal,
        "status": status,
        "source_task_ids": source_task_ids_of(session, artifact),
        "created_at": session.get("created_at"),
        "summary": summary,
    }


def artifact_of(store: Store, session: dict[str, Any]) -> dict[str, Any] | None:
    """读取并经白名单重建一条会话的产物；损坏/缺失一律 None（不猜）。"""
    raw = store.get_meta(str(session["id"]), "artifact")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if str(session.get("goal")) == GOAL_ASK:
        # 自动检索会话的键里没有材料 id（命中后才写 run_meta）：此时不按材料过滤来源。
        allowed = set(_material_ids(session)) or None
        return whitelist_artifact_with_sources(parsed, allowed)
    return whitelist_artifact(parsed)


def source_task_ids_of(
    session: dict[str, Any], artifact: dict[str, Any] | None
) -> list[int]:
    """派生来源：选中/锚点材料 ∪ sources[].task_id（纯数字、升序去重）。"""
    found = set(_material_ids(session) or [_anchor_task_id(session)])
    for source in (artifact or {}).get("sources") or []:
        ref = source.get("task_id") if isinstance(source, dict) else None
        if isinstance(ref, int) and not isinstance(ref, bool) and ref > 0:
            found.add(ref)
    return sorted(value for value in found if value > 0)


# ---------------------------------------------------------------- 合并


def validate_merge_ids(session_ids: Any) -> list[str]:
    """恰好两条、形状合法、互不相同；任何一条不满足都是 400。"""
    if not isinstance(session_ids, (list, tuple)) or len(session_ids) != MERGE_SESSIONS:
        raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
    normalized: list[str] = []
    for value in session_ids:
        if not isinstance(value, str):
            raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
        candidate = value.strip().lower()
        if len(candidate) != 32 or any(ch not in "0123456789abcdef" for ch in candidate):
            raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
        normalized.append(candidate)
    if normalized[0] == normalized[1]:
        raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
    return normalized


def merge_sessions(
    records: list[tuple[dict[str, Any], dict[str, Any] | None]]
) -> dict[str, Any]:
    """合并两条已成功会话的 (session, artifact)，返回契约里的四个顶层字段。"""
    sources = _merge_sources(records)
    notes = _merge_notes(records)
    summary = "\n\n".join(
        summary
        for summary in (_clean((artifact or {}).get("summary")) for _, artifact in records)
        if summary
    )
    return {
        "summary": summary,
        "sources": sources,
        "notes": notes,
        "stats": {
            "sessions": len(records),
            "sources": len(sources),
        },
    }


def _merge_sources(
    records: list[tuple[dict[str, Any], dict[str, Any] | None]]
) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    index: dict[tuple[int, int | None], dict[str, Any]] = {}

    def add(task_id: Any, turn: Any, quote: Any) -> None:
        ref = _source_ref(task_id)
        if not isinstance(ref, int) or ref <= 0 or len(sources) >= MERGE_SOURCE_LIMIT:
            return
        normalized_turn = _positive_int(turn)
        key = (ref, normalized_turn)
        if key in index:
            existing = index[key]
            if not existing.get("quote") and isinstance(quote, str) and quote.strip():
                existing["quote"] = quote.strip()[:120]
            return
        item = {
            "task_id": ref,
            "turn": normalized_turn,
            "quote": quote.strip()[:120] if isinstance(quote, str) and quote.strip() else None,
        }
        index[key] = item
        sources.append(item)

    for _session, artifact in records:
        for source in (artifact or {}).get("sources") or []:
            if isinstance(source, dict):
                add(source.get("task_id"), source.get("turn"), source.get("quote"))

    # 没有 artifact.sources 的旧产物：用派生 source_task_ids 补齐，保证两条都被引用。
    for session, artifact in records:
        present = {source["task_id"] for source in sources}
        for task_id in source_task_ids_of(session, artifact):
            if task_id not in present:
                add(task_id, None, None)
                present.add(task_id)
    return sources


def _merge_notes(
    records: list[tuple[dict[str, Any], dict[str, Any] | None]]
) -> list[str]:
    notes: list[str] = []
    seen: set[str] = set()
    for _session, artifact in records:
        for note in (artifact or {}).get("notes") or []:
            text = _clean(note)
            if text and text not in seen:
                seen.add(text)
                notes.append(text)
    return notes


# ---------------------------------------------------------------- 取值


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _source_ref(value: Any) -> int | str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip():
        text = value.strip()
        return int(text) if text.isdigit() else text
    return None


def _material_ids(session: dict[str, Any]) -> list[int]:
    return parse_material_ids(session.get("task_id"))


def _anchor_task_id(session: dict[str, Any]) -> int:
    try:
        return int(session.get("task_id") or 0)
    except (TypeError, ValueError):
        return 0


__all__ = [
    "artifact_of",
    "build_history_item",
    "merge_sessions",
    "source_task_ids_of",
    "validate_merge_ids",
]
