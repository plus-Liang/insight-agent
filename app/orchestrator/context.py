"""上下文白名单：只允许「summary / keypoints / todos + 命中片段 ≤3 段」。

A 的 internal result 端点本身不返回 transcript，但 B 仍按**字段白名单**主动裁剪：
即使上游以后多回一个正文字段，这里也只读白名单键。跨材料只带入同标签近 5 条的
``task_id/summary/todos``（P5-C5 的正式工具也复用这一口径）。

硬约束：本模块不读、不拼、不记录任何全文；snippets 每段截断到 500 字符、最多 3 段。
"""

from __future__ import annotations

from typing import Any

MAX_SIBLINGS = 5
MAX_SNIPPETS = 3
SNIPPET_CHARS = 500
MAX_KEYPOINTS = 10
MAX_TODOS = 20
SUMMARY_CHARS = 2000
FIELD_CHARS = 500

_TODO_KEYS = ("action", "who", "when", "done", "status", "source_turn", "source_task_id")


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _clip(value: Any, limit: int = FIELD_CHARS) -> Any:
    if isinstance(value, str):
        return value[:limit]
    return value


def _keypoints(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value[:MAX_KEYPOINTS]:
        if isinstance(item, dict):
            result.append(
                {
                    "title": _clip(_text(item.get("title")), 200),
                    "detail": _clip(_text(item.get("detail"))),
                }
            )
        elif isinstance(item, str) and item.strip():
            result.append({"title": item.strip()[:200], "detail": None})
    return result


def _todos(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value[:MAX_TODOS]:
        if not isinstance(item, dict):
            continue
        picked = {key: _clip(item.get(key)) for key in _TODO_KEYS if key in item}
        if picked:
            result.append(picked)
    return result


def _pending_todos(value: Any) -> list[dict[str, Any]]:
    """跨材料只带**未完成**待办（已完成的历史事项不进上下文）。"""
    return [todo for todo in _todos(value) if todo.get("done") is not True]


def _snippets(result: dict[str, Any]) -> list[str]:
    raw = result.get("snippets")
    if not isinstance(raw, list):
        raw = result.get("hits")
    if not isinstance(raw, list):
        return []
    snippets: list[str] = []
    for item in raw:
        text = _text(item.get("text")) if isinstance(item, dict) else _text(item)
        if text:
            snippets.append(text[:SNIPPET_CHARS])
        if len(snippets) >= MAX_SNIPPETS:
            break
    return snippets


def _related(siblings: Any) -> list[dict[str, Any]]:
    if not isinstance(siblings, list):
        return []
    related: list[dict[str, Any]] = []
    for sibling in siblings[:MAX_SIBLINGS]:
        if not isinstance(sibling, dict):
            continue
        task_id = sibling.get("task_id")
        if task_id is None:
            task_id = sibling.get("id")
        todos = _pending_todos(sibling.get("todos"))
        if task_id is not None:
            # 每条历史待办都带来源任务，保证行动项可追溯（工具层也会补，双保险）
            for todo in todos:
                todo.setdefault("source_task_id", str(task_id))
        related.append(
            {
                "task_id": task_id,
                "summary": _clip(_text(sibling.get("summary")), SUMMARY_CHARS),
                "todos": todos,
            }
        )
    return related


def build_context(
    *,
    task_id: str,
    goal: str,
    material: dict[str, Any] | None,
    siblings: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """把 A 的材料拼成有限的上下文字典；键集合固定，不含任何全文字段。"""
    material = material or {}
    task = _dict(material.get("task"))
    result = _dict(material.get("result"))
    return {
        "goal": goal,
        "material": {
            # 模型必须知道「当前材料」的 id，才能区分本材料 action 与 related 复用项
            "task_id": task.get("task_id") or task.get("id") or task_id,
            "scene": task.get("scene") or result.get("scene"),
            "summary": _clip(_text(result.get("summary")), SUMMARY_CHARS),
            "keypoints": _keypoints(result.get("keypoints")),
            "todos": _todos(result.get("todos")),
        },
        "related": _related(siblings),
        "snippets": _snippets(result),
    }