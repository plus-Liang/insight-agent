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


class Artifact(BaseModel):
    model_config = ConfigDict(extra="ignore")

    summary: str
    action_items: list[ActionItem]
    notes: list[str]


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