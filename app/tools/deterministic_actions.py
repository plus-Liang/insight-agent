"""P6：action_items 的确定性复用（不再让 LLM 改写/压缩 A 已清洗的 todos）。

背景：A 已经把 ``owner`` 回补、``action`` 清洗到 ``who/when/action``；B 再让 LLM
「摘要/合并」todos 只会引入改写、丢失与跨材料 carry-over 不可控。因此当**当前材料**
有可用未完成 todo 时，本模块直接按原顺序把它们转成 action_item：

- ``what`` 原样取 todo.action（不重写、不摘要）；
- ``who/when`` 原样取 todo.who/when（缺失即 null，绝不猜）；
- 当前材料的项默认 ``source_task_id = str(当前 task_id)``、``source_turn = null``、
  ``confidence = 1.0``（确定性复用的置信度不来自模型）；
- **来源归属**：当前 todo 若与 related（siblings）的某条未完成 todo 是同一件事
  （归一化 action 相同，或中文 2-gram Jaccard ≥ ``RELATED_ACTION_MIN_JACCARD``，
  且 who 一致），说明它是上一份材料遗留、当前材料又复述了一遍：``source_task_id``
  改指向那条 related todo 的 task_id，``source_turn`` 有就沿用，并标记
  ``carried_over=True``；what/who/when 一律保留当前材料的值，当前 todo 本身不删除。
  一条 related todo 最多归属一次；``who`` 一侧为空另一侧非空视为不一致（不猜）。
- 跨材料 ``siblings`` 最多追加 **1 条**未被归属过的未完成项（优先 source_task_id
  不在当前、且未出现在已选项里的第一条）；总数硬上限 5，追加前先预留 1 个槽位；
- 去重键 ``(action, who, source_task_id)``，同键只留一条；已被归属的 related todo
  不会再作为追加项重复出现。

``carried_over`` 是归属/追加项的跨材料标记（追加的那条 related 同样标记）：本模块
内的可观测字段，``app.schema`` 按白名单重建 action_item，落库前会忽略它（不改变
产物契约）。

当前材料没有可用未完成 todo 时返回 ``None``，由调用方保留 LLM 的 action_items
（兜底；LLM 仍负责 summary/notes）。已完成 todo（``done is True``）不产出行动项。
本模块不读 transcript、不新增外部依赖。
"""

from __future__ import annotations

import re
from typing import Any

from app.tools.normalize import FIELD_CHARS, structured_result

MAX_ACTION_ITEMS = 5

# 来源归属阈值：归一化（去空白/标点、大小写）后 action 完全相同，或中文 2-gram
# Jaccard 达到该值，且 who 一致，才把当前 todo 归到 related 的 task_id。
RELATED_ACTION_MIN_JACCARD = 0.6

_PUNCTUATION = re.compile(r"[\s\W_]+", re.UNICODE)


def _text(value: Any, limit: int = FIELD_CHARS) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:limit] if text else None


def _id_text(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (str, int)) and str(value).strip():
        return str(value).strip()
    return None


def _material_result(material: dict[str, Any]) -> dict[str, Any]:
    """兼容嵌套材料 ``{task, result}`` 与扁平材料（顶层直接带 todos）。"""
    result = material.get("result")
    if isinstance(result, dict):
        return result
    return material


def _current_task_id(material: dict[str, Any]) -> str | None:
    task = material.get("task")
    if isinstance(task, dict):
        task_id = _id_text(task.get("task_id", task.get("id")))
        if task_id is not None:
            return task_id
    return _id_text(material.get("task_id", material.get("id")))


def _normalized_action(action: str) -> str:
    """去空白/标点的 action；只用于相似度比较，不改输出文本。"""
    return _PUNCTUATION.sub("", action).lower()


def _bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[index : index + 2] for index in range(len(text) - 1)}


def _action_similarity(left: str, right: str) -> float:
    """归一化完全相同 → 1.0；否则中文 2-gram Jaccard（0..1）。"""
    left_norm = _normalized_action(left)
    right_norm = _normalized_action(right)
    if not left_norm or not right_norm:
        return 0.0
    if left_norm == right_norm:
        return 1.0
    left_grams, right_grams = _bigrams(left_norm), _bigrams(right_norm)
    union = left_grams | right_grams
    if not union:
        return 0.0
    return len(left_grams & right_grams) / len(union)


def _who_compatible(current_who: str | None, related_who: str | None) -> bool:
    """who 一致才算同一件事；一侧为空另一侧非空时不猜、不归属。"""
    if current_who is None or related_who is None:
        return current_who is None and related_who is None
    return current_who == related_who


def _current_todos(material: dict[str, Any], task_id: str) -> list[dict[str, Any]]:
    """当前材料的未完成 todo（按原顺序）；归一化按 B 的 who/when 口径。"""
    normalized = structured_result(_material_result(material))
    todos = normalized.get("todos")
    if not isinstance(todos, list):
        return []
    picked: list[dict[str, Any]] = []
    for todo in todos:
        if not isinstance(todo, dict) or todo.get("done") is True:
            continue
        action = _text(todo.get("action"))
        if action is None:
            continue
        picked.append(
            {
                "action": action,
                "who": _text(todo.get("who")),
                "when": _text(todo.get("when")),
                "source_task_id": task_id,
                "source_turn": None,
            }
        )
    return picked


def _related_candidates(
    siblings: list[dict[str, Any]] | None,
    task_id: str,
) -> list[dict[str, Any]]:
    """siblings 里所有可归属/可追加的未完成 todo（按 sibling、todo 原顺序）。"""
    candidates: list[dict[str, Any]] = []
    for sibling in siblings or []:
        if not isinstance(sibling, dict):
            continue
        sibling_id = _id_text(sibling.get("task_id", sibling.get("id")))
        if sibling_id is None or sibling_id == task_id:
            continue
        todos = sibling.get("todos")
        if not isinstance(todos, list):
            continue
        for todo in todos:
            if not isinstance(todo, dict) or todo.get("done") is True:
                continue
            action = _text(todo.get("action"))
            if action is None:
                continue
            source_id = _id_text(todo.get("source_task_id")) or sibling_id
            if source_id == task_id:
                continue
            source_turn = todo.get("source_turn")
            if isinstance(source_turn, bool) or not isinstance(source_turn, (int, str)):
                source_turn = None
            candidates.append(
                {
                    "action": action,
                    "who": _text(todo.get("who")),
                    "when": _text(todo.get("when")),
                    "source_task_id": source_id,
                    "source_turn": source_turn,
                    "used": False,
                }
            )
    return candidates


def _attribute_related(
    current: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
) -> None:
    """把「当前材料复述的旧行动」归到 related 的 task_id（就地改 source，不删项）。"""
    for todo in current:
        best_index: int | None = None
        best_score = 0.0
        for index, candidate in enumerate(candidates):
            if candidate["used"]:
                continue
            if not _who_compatible(todo.get("who"), candidate.get("who")):
                continue
            score = _action_similarity(todo["action"], candidate["action"])
            if score < RELATED_ACTION_MIN_JACCARD:
                continue
            if score > best_score:  # 归一化相同（1.0）优先，其次相似度最高
                best_index, best_score = index, score
        if best_index is None:
            continue
        candidate = candidates[best_index]
        candidate["used"] = True
        todo["source_task_id"] = candidate["source_task_id"]
        todo["source_turn"] = candidate.get("source_turn")
        todo["carried_over"] = True


def _dedupe_key(todo: dict[str, Any]) -> tuple[str, str | None, str | None]:
    return (todo["action"], todo.get("who"), todo.get("source_task_id"))


def _related_todo(
    candidates: list[dict[str, Any]],
    selected: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """跨材料最多追加 1 条：未被归属、且未出现在已选项里的第一条。"""
    known = {_dedupe_key(todo) for todo in selected}
    known_normalized = {
        (_normalized_action(todo["action"]), todo.get("who"), todo.get("source_task_id"))
        for todo in selected
    }
    for candidate in candidates:
        if candidate["used"]:
            continue
        if _dedupe_key(candidate) in known:
            continue
        normalized_key = (
            _normalized_action(candidate["action"]),
            candidate.get("who"),
            candidate.get("source_task_id"),
        )
        if normalized_key in known_normalized:
            continue
        return candidate
    return None


def _to_action_item(todo: dict[str, Any], index: int) -> dict[str, Any]:
    item = {
        "id": f"act-{index}",
        "who": todo.get("who"),
        "what": todo["action"],
        "when": todo.get("when"),
        "source_turn": todo.get("source_turn"),
        "source_task_id": todo.get("source_task_id"),
        "confidence": 1.0,
    }
    if todo.get("carried_over") is True:
        item["carried_over"] = True
    return item


def build_deterministic_action_items(
    material: dict[str, Any],
    siblings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]] | None:
    """返回确定性 action_items；当前材料无可用未完成 todo 时返回 ``None``。

    上限 5 条：先给当前 todos 留 4 个槽（按原顺序截断）做来源归属，再尝试追加 1 条
    未被归属的 related；没有可追加项时当前 todos 最多取 5 条。
    """
    if not isinstance(material, dict):
        return None
    task_id = _current_task_id(material)
    if task_id is None:
        return None

    current = _current_todos(material, task_id)
    if not current:
        return None

    candidates = _related_candidates(siblings, task_id)
    # 先按「可能追加 1 条 related」预留槽位，再实际判断是否有可追加项：
    # 这样 9 条当前 todos 时不会先塞满 5 条、把 related 挤掉。
    selected = current[: MAX_ACTION_ITEMS - 1]
    _attribute_related(selected, candidates)
    related = _related_todo(candidates, selected)
    if related is None:
        selected = current[:MAX_ACTION_ITEMS]
        _attribute_related(selected, candidates)
    else:
        related["carried_over"] = True
        selected = selected + [related]

    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None, str | None]] = set()
    for todo in selected:
        key = _dedupe_key(todo)
        if key in seen:
            continue
        seen.add(key)
        items.append(_to_action_item(todo, len(items) + 1))
    return items