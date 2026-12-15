"""P3b 知识库答案校验：``answer`` 非空 + ``sources`` 只收本次命中的材料。

零编造纪律：
- ``sources[].task_id`` 必须落在 top 5 命中的材料集合里，否则整条丢弃；
- 同一 ``task_id`` 只保留第一条（去重保序），最多 5 条；
- ``quote`` 可选、≤60 字；不猜、不补齐没有引用的材料。
"""

from __future__ import annotations

import json
import re
from typing import Any

MAX_SOURCES = 5
MAX_QUOTE_CHARS = 60
MAX_ANSWER_CHARS = 4000

_FENCE_START = re.compile(r"^```[A-Za-z0-9_-]*\s*")
_FENCE_END = re.compile(r"\s*```$")


class KnowledgeAnswerError(ValueError):
    """模型输出不符合知识库契约；消息只描述结构问题，不含模型正文。"""


def _strip_fence(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = _FENCE_START.sub("", stripped, count=1)
        stripped = _FENCE_END.sub("", stripped, count=1)
    return stripped.strip()


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _task_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def parse_knowledge_answer(
    content: str, allowed_task_ids: set[int]
) -> tuple[str, list[dict[str, Any]]]:
    """解析模型输出；返回 ``(answer, sources)``。

    ``sources`` 每条固定为 ``{"task_id": int, "quote": str|None}``，按 task_id 去重。
    """
    if not isinstance(content, str) or not content.strip():
        raise KnowledgeAnswerError("model output is empty")
    try:
        raw = json.loads(_strip_fence(content))
    except (TypeError, ValueError):
        raise KnowledgeAnswerError("model output is not valid JSON") from None
    if not isinstance(raw, dict):
        raise KnowledgeAnswerError("answer root must be a JSON object")

    answer = _text(raw.get("answer"))
    if answer is None:
        answer = _text(raw.get("summary"))
    if answer is None:
        raise KnowledgeAnswerError("answer must be a non-empty string")

    allowed = {int(value) for value in allowed_task_ids if int(value) > 0}
    sources: list[dict[str, Any]] = []
    seen: set[int] = set()
    sources_raw = raw.get("sources", [])
    if isinstance(sources_raw, list):
        for item in sources_raw:
            if not isinstance(item, dict):
                continue
            task_id = _task_id(item.get("task_id"))
            if task_id is None or task_id not in allowed or task_id in seen:
                continue
            seen.add(task_id)
            quote = _text(item.get("quote"))
            sources.append(
                {"task_id": task_id, "quote": quote[:MAX_QUOTE_CHARS] if quote else None}
            )
            if len(sources) >= MAX_SOURCES:
                break

    return answer[:MAX_ANSWER_CHARS], sources


__all__ = [
    "KnowledgeAnswerError",
    "MAX_ANSWER_CHARS",
    "MAX_QUOTE_CHARS",
    "MAX_SOURCES",
    "parse_knowledge_answer",
]