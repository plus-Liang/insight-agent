"""P6：action_items 的确定性复用（不再让 LLM 改写/压缩 A 已清洗的 todos）。

背景：A 已经把 ``owner`` 回补、``action`` 清洗到 ``who/when/action``；B 再让 LLM
「摘要/合并」todos 只会引入改写、丢失与跨材料 carry-over 不可控。因此当**当前材料**
有可用未完成 todo 时，本模块直接按原顺序把它们转成 action_item：

- ``what`` 原样取 todo.action（不重写、不摘要）；
- ``who/when`` 原样取 todo.who/when（缺失即 null，绝不猜）；
- 当前材料的项一律 ``source_task_id = str(当前 task_id)``、``source_turn = null``、
  ``confidence = 1.0``（确定性复用的置信度不来自模型）；
- 跨材料 ``siblings`` 最多追加 **1 条**未完成项（优先 source_task_id 不在当前、
  且未出现在已选项里的第一条）；总数硬上限 5，追加前先预留 1 个槽位；
- 去重键 ``(action, who, source_task_id)``，同键只留一条。

当前材料没有可用未完成 todo 时返回 ``None``，由调用方保留 LLM 的 action_items
（兜底；LLM 仍负责 summary/notes）。已完成 todo（``done is True``）不产出行动项。
本模块不读 transcript、不新增外部依赖。
"""

from __future__ import annotations

from typing import Any

from app.tools.normalize import FIELD_CHARS, structured_result

MAX_ACTION_ITEMS = 5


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
            }
        )
    return picked


def _dedupe_key(todo: dict[str, Any]) -> tuple[str, str | None, str | None]:
    return (todo["action"], todo.get("who"), todo.get("source_task_id"))


def _related_todo(
    siblings: list[dict[str, Any]] | None,
    task_id: str,
    selected: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """跨材料最多 1 条未完成项：source 不是当前 task，且未出现在已选项里。"""
    known = {_dedupe_key(todo) for todo in selected}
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
            candidate = {
                "action": action,
                "who": _text(todo.get("who")),
                "when": _text(todo.get("when")),
                "source_task_id": source_id,
            }
            if _dedupe_key(candidate) in known:
                continue
            return candidate
    return None


def _to_action_item(todo: dict[str, Any], index: int) -> dict[str, Any]:
    return {
        "id": f"act-{index}",
        "who": todo.get("who"),
        "what": todo["action"],
        "when": todo.get("when"),
        "source_turn": None,
        "source_task_id": todo.get("source_task_id"),
        "confidence": 1.0,
    }


def build_deterministic_action_items(
    material: dict[str, Any],
    siblings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]] | None:
    """返回确定性 action_items；当前材料无可用未完成 todo 时返回 ``None``。

    上限 5 条：有可追加的跨材料项时先给当前 todos 留 4 个槽（按原顺序截断），
    再追加 1 条 related；没有 related 时当前 todos 最多取 5 条。
    """
    if not isinstance(material, dict):
        return None
    task_id = _current_task_id(material)
    if task_id is None:
        return None

    current = _current_todos(material, task_id)
    if not current:
        return None

    limit = MAX_ACTION_ITEMS
    related: dict[str, Any] | None = None
    # 先按「可能追加 1 条 related」预留槽位，再实际判断是否有可追加项：
    # 这样 9 条当前 todos 时不会先塞满 5 条、把 related 挤掉。
    selected = current[: MAX_ACTION_ITEMS - 1]
    related = _related_todo(siblings, task_id, selected)
    if related is None:
        selected = current[:MAX_ACTION_ITEMS]
    else:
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