"""产物 schema：``{summary, action_items[], notes[]}`` 的唯一校验入口。

规则（P5-C4 写死）：
- 多余字段一律丢弃（action_item 与根对象都按白名单重建）；
- ``who`` / ``when`` 缺失或非法 → ``null``，绝不猜；
- **零编造红线**：每条 action_item 必须带 ``source_turn`` 或 ``source_task_id``，
  两者都没有 → 该条丢弃并 WARN；WARN 只记条数与原因，不记内容；
- 根对象不是 JSON 对象 / summary 非字符串 / action_items/notes 类型错 → ``SchemaError``
  （编排层映射为 ``SCHEMA_INVALID``，不落库）。

通过校验的模型才允许写 ``run_meta.artifact``；未通过时编排层不会落任何产物。
"""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from app.log import get_logger

logger = get_logger("schema")

# P1b 行动项字段上限/枚举：与 app.tools.action_fields 同口径（此处独立定义，
# 避免 schema 反向依赖工具包）。
MAX_EVIDENCE_CHARS = 120
MAX_TIME_POSITION_CHARS = 40
MAX_DEPENDENCY_CHARS = 120
MAX_RISK_CHARS = 120
OWNER_STATUSES = ("explicit", "unconfirmed", "ai_suggested")
PRIORITIES = ("high", "medium", "low")
CONFIRMATION_PENDING = "pending"

_FENCE_START = re.compile(r"^```[A-Za-z0-9_-]*\s*")
_FENCE_END = re.compile(r"\s*```$")


class SchemaError(ValueError):
    """产物不符合契约；消息只描述结构问题，不含模型输出内容。"""


class ActionItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    who: str | None = None
    what: str
    when: str | None = None
    source_turn: int | str | None = None
    source_task_id: str | None = None
    confidence: float = 0.0
    # P1b：可验证字段。默认值只保证形状稳定；真实值由 app.tools.action_fields
    # 从材料原文补齐（owner_status=unconfirmed 表示“没有负责人”，不是模型结论）。
    evidence: str | None = None
    time_position: str | None = None
    owner_status: str = "unconfirmed"
    priority: str | None = None
    dependency: str | None = None
    risk: str | None = None
    confirmation: str = CONFIRMATION_PENDING


class Artifact(BaseModel):
    model_config = ConfigDict(extra="ignore")

    summary: str
    action_items: list[ActionItem]
    notes: list[str]


# ---------------------------------------------------------------- 多选笔记 → 自由提问（P0）


class SourceRef(BaseModel):
    """一条来源：材料 id + 段号（该材料 snippets[].index）+ 可选原文引用。

    ``turn=None`` 表示结论来自该材料的摘要/要点/待办，而不是某个具体片段（不编段号）。
    """

    model_config = ConfigDict(extra="ignore")

    task_id: int
    turn: int | None = None
    quote: str | None = None


class AnswerArtifact(BaseModel):
    """多选会话产物：与单材料 artifact 同构，额外带 ``sources``（逐条来源）。

    单材料 3 个 goal 仍用 :class:`Artifact`，本模型**只**在两处使用：多选解析与多选二次校验，
    因此旧路径的 schema 形状与 ``model_dump`` 结果完全不变。
    """

    model_config = ConfigDict(extra="ignore")

    summary: str
    action_items: list[ActionItem]
    notes: list[str]
    sources: list[SourceRef]


MAX_SOURCES = 12
MAX_QUOTE_CHARS = 60


def _source_ref(raw: Any, allowed: set[int]) -> SourceRef | None:
    """单条来源：task_id 必须在本次选中的材料集合内，turn 只收正整数（否则视为无段号）。"""
    if not isinstance(raw, dict):
        return None
    task_id = _source_task_id_for(raw.get("task_id"))
    if task_id is None or task_id not in allowed:
        return None
    turn = _source_turn(raw.get("turn"))
    if not isinstance(turn, int) or turn <= 0:
        turn = None
    quote = _text_or_none(raw.get("quote"))
    if quote is not None:
        quote = quote[:MAX_QUOTE_CHARS]
    return SourceRef(task_id=task_id, turn=turn, quote=quote)


def _source_task_id_for(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def parse_answer_artifact(content: str, material_ids: list[int]) -> tuple[AnswerArtifact, int]:
    """解析多选会话的模型输出；返回 ``(artifact, dropped_action_items)``。

    - ``answer`` 与 ``summary`` 二者取其一（模型可任选，落库统一成 ``summary``）；
    - action_items 复用单材料的零编造校验（无来源整条丢弃）；
    - sources 只收本次选中的材料；每一条选中材料**至少出现一次**（模型没引用的补 ``turn=null``，
      表示"该材料参与了回答"，页面对应「材料 #N」而不是编一个段号）。
    """
    if not isinstance(content, str) or not content.strip():
        raise SchemaError("model output is empty")
    try:
        raw = json.loads(_strip_fence(content))
    except (TypeError, ValueError):
        raise SchemaError("model output is not valid JSON") from None
    if not isinstance(raw, dict):
        raise SchemaError("answer root must be a JSON object")

    answer = _text_or_none(raw.get("answer"))
    if answer is None:
        answer = _text_or_none(raw.get("summary"))
    if answer is None:
        raise SchemaError("answer.summary must be a non-empty string")

    notes_raw = raw.get("notes", [])
    if not isinstance(notes_raw, list):
        raise SchemaError("answer.notes must be an array")
    notes = [note.strip() for note in notes_raw if isinstance(note, str) and note.strip()]

    items_raw = raw.get("action_items", [])
    if not isinstance(items_raw, list):
        raise SchemaError("answer.action_items must be an array")

    items: list[ActionItem] = []
    dropped: dict[str, int] = {}
    for index, raw_item in enumerate(items_raw, start=1):
        item, reason = _action_item(raw_item, index)
        if reason is not None:
            dropped[reason] = dropped.get(reason, 0) + 1
            continue
        items.append(item)  # type: ignore[arg-type]

    allowed = {int(value) for value in material_ids if int(value) > 0}
    sources: list[SourceRef] = []
    seen: set[tuple[int, int | None]] = set()
    sources_raw = raw.get("sources", [])
    if isinstance(sources_raw, list):
        for raw_source in sources_raw:
            source = _source_ref(raw_source, allowed)
            if source is None:
                continue
            key = (source.task_id, source.turn)
            if key in seen:
                continue
            seen.add(key)
            sources.append(source)
            if len(sources) >= MAX_SOURCES:
                break
    for task_id in sorted(allowed):
        if len(sources) >= MAX_SOURCES:
            break
        if all(source.task_id != task_id for source in sources):
            sources.append(SourceRef(task_id=task_id, turn=None, quote=None))

    total_dropped = sum(dropped.values())
    if total_dropped:
        logger.warning(
            "answer_items_dropped",
            extra={"dropped": total_dropped, "reasons": dropped},
        )

    return (
        AnswerArtifact(summary=answer, action_items=items, notes=notes, sources=sources),
        total_dropped,
    )


def revalidate_answer(artifact: dict[str, Any]) -> AnswerArtifact:
    """多选产物交付前最后一道闸（与 :func:`revalidate` 同语义，保留 sources）。"""
    try:
        return AnswerArtifact.model_validate(artifact)
    except ValidationError:
        raise SchemaError("answer artifact failed final schema validation") from None


def _strip_fence(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = _FENCE_START.sub("", stripped, count=1)
        stripped = _FENCE_END.sub("", stripped, count=1)
    return stripped.strip()


def _text_or_none(value: Any) -> str | None:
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
        stripped = value.strip()
        return int(stripped) if stripped.isdigit() else stripped
    return None


def _source_task_id(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return str(value)
    return _text_or_none(value)


def _confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    number = float(value)
    if number != number:  # NaN
        return 0.0
    return min(1.0, max(0.0, number))


def _owner_status(value: Any) -> str:
    return value if value in OWNER_STATUSES else "unconfirmed"


def _priority(value: Any) -> str | None:
    return value if value in PRIORITIES else None


def _confirmation(_value: Any) -> str:
    """Agent 行动项永远待确认：模型/B 传入的 confirmed 一律不采信。"""
    return CONFIRMATION_PENDING


def _clipped(value: Any, limit: int) -> str | None:
    text = _text_or_none(value)
    return text[:limit] if text is not None else None


def _action_item(raw: Any, index: int) -> tuple[ActionItem | None, str | None]:
    """返回 ``(item, drop_reason)``；``drop_reason`` 只用于计数，不日志内容。"""
    if not isinstance(raw, dict):
        return None, "not_object"
    what = _text_or_none(raw.get("what"))
    if what is None:
        return None, "missing_what"
    source_turn = _source_turn(raw.get("source_turn"))
    source_task_id = _source_task_id(raw.get("source_task_id"))
    if source_turn is None and source_task_id is None:
        return None, "missing_source"
    item_id = _text_or_none(raw.get("id")) or f"act-{index}"
    return (
        ActionItem(
            id=item_id,
            who=_text_or_none(raw.get("who")),
            what=what,
            when=_text_or_none(raw.get("when")),
            source_turn=source_turn,
            source_task_id=source_task_id,
            confidence=_confidence(raw.get("confidence")),
            evidence=_clipped(raw.get("evidence"), MAX_EVIDENCE_CHARS),
            time_position=_clipped(raw.get("time_position"), MAX_TIME_POSITION_CHARS),
            owner_status=_owner_status(raw.get("owner_status")),
            priority=_priority(raw.get("priority")),
            dependency=_clipped(raw.get("dependency"), MAX_DEPENDENCY_CHARS),
            risk=_clipped(raw.get("risk"), MAX_RISK_CHARS),
            confirmation=_confirmation(raw.get("confirmation")),
        ),
        None,
    )


def parse_artifact(content: str) -> tuple[Artifact, int]:
    """解析并校验模型输出；返回 ``(artifact, dropped_action_items)``。

    只丢弃单条无来源/无 what 的行动项；结构性问题直接 ``SchemaError``。
    """
    if not isinstance(content, str) or not content.strip():
        raise SchemaError("model output is empty")
    try:
        raw = json.loads(_strip_fence(content))
    except (TypeError, ValueError):
        raise SchemaError("model output is not valid JSON") from None
    if not isinstance(raw, dict):
        raise SchemaError("artifact root must be a JSON object")

    summary = raw.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise SchemaError("artifact.summary must be a non-empty string")

    notes_raw = raw.get("notes", [])
    if not isinstance(notes_raw, list):
        raise SchemaError("artifact.notes must be an array")
    notes = [note.strip() for note in notes_raw if isinstance(note, str) and note.strip()]

    items_raw = raw.get("action_items", [])
    if not isinstance(items_raw, list):
        raise SchemaError("artifact.action_items must be an array")

    items: list[ActionItem] = []
    dropped: dict[str, int] = {}
    for index, raw_item in enumerate(items_raw, start=1):
        item, reason = _action_item(raw_item, index)
        if reason is not None:
            dropped[reason] = dropped.get(reason, 0) + 1
            continue
        items.append(item)  # type: ignore[arg-type]

    total_dropped = sum(dropped.values())
    if total_dropped:
        logger.warning(
            "action_items_dropped",
            extra={"dropped": total_dropped, "reasons": dropped},
        )

    return Artifact(summary=summary.strip(), action_items=items, notes=notes), total_dropped


def revalidate(artifact: dict[str, Any]) -> Artifact:
    """对已存 dict 再验一次（交付前最后一道闸）。"""
    try:
        return Artifact.model_validate(artifact)
    except ValidationError:
        raise SchemaError("artifact failed final schema validation") from None