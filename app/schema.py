"""产物 schema：``{summary, notes[], sources[]}`` 的唯一校验入口。

规则：
- 多余字段一律丢弃（根对象与 sources 都按白名单重建）；
- ``sources[].task_id`` 必须是本次选中的材料之一，``turn`` 只收正整数（否则视为无段号）；
- 根对象不是 JSON 对象 / summary 非字符串 / notes 类型错 → ``SchemaError``
  （编排层映射为 ``SCHEMA_INVALID``，不落库）。

通过校验的模型才允许写 ``run_meta.artifact``；未通过时编排层不会落任何产物。
"""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

_FENCE_START = re.compile(r"^```[A-Za-z0-9_-]*\s*")
_FENCE_END = re.compile(r"\s*```$")


class SchemaError(ValueError):
    """产物不符合契约；消息只描述结构问题，不含模型输出内容。"""


class SourceRef(BaseModel):
    """一条来源：材料 id + 段号（该材料 snippets[].index）+ 可选原文引用。

    ``turn=None`` 表示结论来自该材料的摘要/要点/待办，而不是某个具体片段（不编段号）。
    """

    model_config = ConfigDict(extra="ignore")

    task_id: int
    turn: int | None = None
    quote: str | None = None


class AnswerArtifact(BaseModel):
    """问答会话产物：``summary`` + 可选 ``notes`` + 逐条 ``sources``。"""

    model_config = ConfigDict(extra="ignore")

    summary: str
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
    turn = _positive_int(raw.get("turn"))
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


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    return None


def parse_answer_artifact(content: str, material_ids: list[int]) -> AnswerArtifact:
    """解析问答会话的模型输出。

    - ``answer`` 与 ``summary`` 二者取其一（模型可任选，落库统一成 ``summary``）；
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

    return AnswerArtifact(summary=answer, notes=notes, sources=sources)


def revalidate_answer(artifact: dict[str, Any]) -> AnswerArtifact:
    """交付前最后一道闸：按契约重建产物（保留 sources）。"""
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