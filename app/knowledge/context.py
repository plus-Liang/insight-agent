"""P3b 知识库上下文白名单：只允许 summary / keypoints / todos / snippets(+title)。

与 ``app.orchestrator.context`` 的多选上下文同一套纪律（每段 ≤500 字、最多 3 段、
只读白名单键），但输入形状不同：A 的 ``materials/recent`` 直接回扁平条目
``{task_id,title,summary,keypoints,todos,snippets}``，不嵌套 ``task/result``。

硬约束：本模块不读、不拼、不记录任何全文；``title`` 只作为可读标签（≤120 字）。
"""

from __future__ import annotations

from typing import Any

#: 知识库 top 5（卡面：BM25 取前 5 条参与作答）。
MAX_MATERIALS = 5
MAX_SNIPPETS = 3
SNIPPET_CHARS = 500
MAX_KEYPOINTS = 10
MAX_TODOS = 20
SUMMARY_CHARS = 2000
FIELD_CHARS = 500
MAX_TITLE_CHARS = 120
MAX_QUESTION_CHARS = 500

# A 的 recent 端点沿用公开待办视图（owner/deadline）；多选上下文用 who/when。
# 两个别名都读，输出统一成 who/when（不丢负责人与截止时间）。
def _todo(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "action": _clip(_text(item.get("action")), FIELD_CHARS),
        "who": _clip(_text(item.get("who")) or _text(item.get("owner")), FIELD_CHARS),
        "when": _clip(_text(item.get("when")) or _text(item.get("deadline")), FIELD_CHARS),
        "done": item.get("done") is True,
    }


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _clip(value: str | None, limit: int) -> str | None:
    return value[:limit] if value is not None else None


def _keypoints(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in value[:MAX_KEYPOINTS]:
        if not isinstance(item, dict):
            continue
        title = _clip(_text(item.get("title")), 200)
        detail = _clip(_text(item.get("detail")), FIELD_CHARS)
        if title is None and detail is None:
            continue
        out.append({"title": title, "detail": detail})
    return out


def _todos(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in value[:MAX_TODOS]:
        if not isinstance(item, dict):
            continue
        todo = _todo(item)
        if todo["action"] or todo["who"] or todo["when"]:
            out.append(todo)
    return out


def _snippets(value: Any) -> list[dict[str, Any]]:
    """带段号的片段：``index`` 从 1 起，只保留 text（不消费时间/说话人字段）。"""
    if not isinstance(value, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in value:
        text = _text(item.get("text")) if isinstance(item, dict) else _text(item)
        if text is None:
            continue
        out.append({"index": len(out) + 1, "text": text[:SNIPPET_CHARS]})
        if len(out) >= MAX_SNIPPETS:
            break
    return out


def build_knowledge_context(items: list[dict[str, Any]] | None, question: str) -> dict[str, Any]:
    """把 top 5 材料拼成固定键集合的上下文；多余键（scene/transcript/updated_at…）一律丢弃。"""
    materials: list[dict[str, Any]] = []
    for item in (items or [])[:MAX_MATERIALS]:
        if not isinstance(item, dict):
            continue
        task_id = item.get("task_id")
        if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
            continue
        materials.append(
            {
                "task_id": task_id,
                "title": _clip(_text(item.get("title")), MAX_TITLE_CHARS),
                "summary": _clip(_text(item.get("summary")), SUMMARY_CHARS),
                "keypoints": _keypoints(item.get("keypoints")),
                "todos": _todos(item.get("todos")),
                "snippets": _snippets(item.get("snippets")),
            }
        )
    return {
        "question": (question or "").strip()[:MAX_QUESTION_CHARS],
        "materials": materials,
    }


__all__ = ["MAX_MATERIALS", "build_knowledge_context"]