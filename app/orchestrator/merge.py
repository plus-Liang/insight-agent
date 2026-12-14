"""P1a：回答历史 + 两条回答合并（纯读，不新增会话、不写回）。

契约（任务卡 P1a）：

- 历史列表每项只回 ``session_id / goal / status / source_task_ids / created_at /
  summary(<=120 字) / has_action_items``；reason/transcript 一类的内部字段永不出现在这里；
- 合并只接受**同一用户**的两条 ``succeeded`` 会话，且两条不能相同；
- 合并是确定性的（不调模型）：summary 拼接、action_items 去重、冲突保留双方并标
  ``conflict: true``、sources 去重，最后输出 summary/action_items/sources/notes/stats；
- 冲突口径：``what`` 归一后相同、但 ``who`` 或 ``when`` 归一后不同 → 双方都保留并标冲突；
- 去重口径：``who + what + when`` 三者归一后都相同才算重复（同一条行动项只留一条）。

归一化用 NFKC + 去首尾空白 + 连续空白折叠 + casefold；不做同义词推断，也不改原文展示值。
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from app.orchestrator.session_contract import (
    CODE_INVALID_PARAM,
    CONFIRMATION_PENDING,
    DEPENDENCY_CHARS,
    EVIDENCE_CHARS,
    GOAL_ASK,
    HISTORY_SUMMARY_CHARS,
    MERGE_SOURCE_LIMIT,
    MERGE_SESSIONS,
    MESSAGE_INVALID_PARAM,
    OWNER_STATUSES,
    PRIORITIES,
    RISK_CHARS,
    TIME_POSITION_CHARS,
    SessionApiError,
    parse_material_ids,
    whitelist_artifact,
    whitelist_artifact_with_sources,
)
from app.orchestrator.store import Store

_WS_RE = re.compile(r"\s+")
#: 冲突判定用的「动作核心」：去掉常见动作动词后比较宾语，避免
#: 「提交直播预告文案」与「提供直播预告文案」被当成两件无关的事。
_LEADING_ACTION_VERBS = (
    "提交", "提供", "发送", "发出", "整理", "推进", "补充", "评审", "确认",
    "安排", "跟进", "准备", "输出", "撰写", "给出", "把", "将",
)
_TRAILING_PUNCT = " ，,。.;；:：!！?？、"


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
        "has_action_items": bool((artifact or {}).get("action_items")),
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
        allowed = set(_material_ids(session))
        return whitelist_artifact_with_sources(parsed, allowed)
    return whitelist_artifact(parsed)


def source_task_ids_of(
    session: dict[str, Any], artifact: dict[str, Any] | None
) -> list[int]:
    """派生来源：选中/锚点材料 ∪ action_items[].source_task_id（纯数字、升序去重）。"""
    found = set(_material_ids(session) or [_anchor_task_id(session)])
    for item in (artifact or {}).get("action_items") or []:
        ref = item.get("source_task_id")
        if isinstance(ref, str) and ref.isdigit():
            found.add(int(ref))
        elif isinstance(ref, int) and not isinstance(ref, bool) and ref > 0:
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
    """合并两条已成功会话的 (session, artifact)，返回契约里的五个顶层字段。"""
    items = _merge_action_items(records)
    conflicts = sum(1 for item in items if item["conflict"])
    sources = _merge_sources(records)
    notes = _merge_notes(records)
    if conflicts:
        notes.append(f"发现 {conflicts} 个行动项存在冲突（同一事项但负责人或时间不同），已保留并标注。")
    summary = "\n\n".join(
        summary
        for summary in (_clean((artifact or {}).get("summary")) for _, artifact in records)
        if summary
    )
    return {
        "summary": summary,
        "action_items": items,
        "sources": sources,
        "notes": notes,
        "stats": {
            "sessions": len(records),
            "action_items": len(items),
            "conflicts": conflicts,
            "sources": len(sources),
        },
    }


def _merge_action_items(
    records: list[tuple[dict[str, Any], dict[str, Any] | None]]
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    used_ids: set[str] = set()
    for _session, artifact in records:
        for raw in (artifact or {}).get("action_items") or []:
            what = _clean(raw.get("what")) if isinstance(raw, dict) else None
            if not what:
                continue
            who = _clean(raw.get("who"))
            when = _clean(raw.get("when"))
            key = (_norm(who), _norm(what), _norm(when))
            if key in seen:
                continue
            seen.add(key)
            item_id = _clean(raw.get("id")) or f"merge-{len(merged) + 1}"
            if item_id in used_ids:
                item_id = f"merge-{len(merged) + 1}"
            used_ids.add(item_id)
            merged.append(
                {
                    "id": item_id,
                    "who": who,
                    "what": what,
                    "when": when,
                    "source_turn": _positive_int(raw.get("source_turn")),
                    "source_task_id": _text_ref(raw.get("source_task_id")),
                    "confidence": _confidence(raw.get("confidence")),
                    "evidence": _clipped(raw.get("evidence"), EVIDENCE_CHARS),
                    "time_position": _clipped(raw.get("time_position"), TIME_POSITION_CHARS),
                    "owner_status": _owner_status(raw.get("owner_status")),
                    "priority": _priority(raw.get("priority")),
                    "dependency": _clipped(raw.get("dependency"), DEPENDENCY_CHARS),
                    "risk": _clipped(raw.get("risk"), RISK_CHARS),
                    "confirmation": CONFIRMATION_PENDING,
                    "conflict": False,
                }
            )

    # 同一 what、不同 (who, when) → 冲突；冲突组里的每一条都保留并标注。
    # 用「动作核心」比较（去掉提交/提供等前导动词），否则同一事项换个动词就漏报。
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in merged:
        groups.setdefault(_action_core(item["what"]), []).append(item)
    for group in groups.values():
        combos = {(_norm(item["who"]), _norm(item["when"])) for item in group}
        if len(combos) > 1:
            for item in group:
                item["conflict"] = True
    return merged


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

    # 单材料回答没有 artifact.sources：用派生 source_task_ids 补齐，保证两条都被引用。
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


# ---------------------------------------------------------------- 归一化/取值


def _norm(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    return _WS_RE.sub(" ", text.strip()).casefold()


def _action_core(value: Any) -> str:
    """动作核心：去掉一层或多层前导动作动词与尾部标点；去空则回退原文。

    只用于**冲突分组**，不用于去重（去重仍是 who+what+when 全文归一）。
    """
    text = _norm(value).strip(_TRAILING_PUNCT)
    changed = True
    while changed and text:
        changed = False
        for verb in _LEADING_ACTION_VERBS:
            if text.startswith(verb) and len(text) > len(verb):
                text = text[len(verb):].strip(_TRAILING_PUNCT)
                changed = True
                break
    return text or _norm(value)


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _clipped(value: Any, limit: int) -> str | None:
    text = _clean(value)
    return text[:limit] if text is not None else None


def _owner_status(value: Any) -> str | None:
    return value if value in OWNER_STATUSES else None


def _priority(value: Any) -> str | None:
    return value if value in PRIORITIES else None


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


def _text_ref(value: Any) -> str | None:
    """来源字段保持字符串（与 B 既有 payload 的 ``source_task_id`` 同口径）。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, str)):
        text = str(value).strip()
        return text or None
    return None


def _confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    number = float(value)
    if number != number:  # NaN
        return 0.0
    return min(1.0, max(0.0, number))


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