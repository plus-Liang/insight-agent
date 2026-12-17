"""上下文白名单：只允许「summary / keypoints / todos + 命中片段 ≤3 段」。

A 的 internal result 端点本身不返回 transcript，但 B 仍按**字段白名单**主动裁剪：
即使上游以后多回一个正文字段，这里也只读白名单键。跨材料只带入同标签近 5 条的
``task_id/summary/todos``（P5-C5 的正式工具也复用这一口径）。

硬约束：本模块不读、不拼、不记录任何全文；snippets 每段截断到 500 字符、最多 3 段，
只保留 ``text``/``speaker``/``line`` 三个键（speaker ≤32 字、line 正整数），
其余键（transcript/raw_text/start/end…）一概丢弃。
"""

from __future__ import annotations

from typing import Any

from app.orchestrator.session_contract import MAX_MATERIALS

MAX_SIBLINGS = 5
MAX_SNIPPETS = 3
SNIPPET_CHARS = 500
MAX_SPEAKER_CHARS = 32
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


def _positive_line(value: Any) -> int | None:
    """``line`` 只保留正整数；其余（负数/零/布尔/浮点/非数字串）视为无证据。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
        return number if number > 0 else None
    return None


def _snippet(item: Any) -> str | dict[str, Any] | None:
    """单段片段透传：保留 ``{text,speaker,line}`` 证据，无证据时退化为字符串。

    只重建这三个键（不复制 item 里的其它键），因此 raw A 的 dict 片段也不会把
    transcript/start/end 带进上下文。
    """
    if isinstance(item, dict):
        text = _text(item.get("text"))
        if text is None:
            return None
        speaker = _text(item.get("speaker"))
        speaker = speaker[:MAX_SPEAKER_CHARS] if speaker is not None else None
        line = _positive_line(item.get("line"))
        if speaker is None and line is None:
            return text[:SNIPPET_CHARS]
        return {"text": text[:SNIPPET_CHARS], "speaker": speaker, "line": line}
    text = _text(item)
    return text[:SNIPPET_CHARS] if text is not None else None


def _snippets(result: dict[str, Any]) -> list[str | dict[str, Any]]:
    raw = result.get("snippets")
    if not isinstance(raw, list):
        raw = result.get("hits")
    if not isinstance(raw, list):
        return []
    snippets: list[str | dict[str, Any]] = []
    for item in raw:
        snippet = _snippet(item)
        if snippet is not None:
            snippets.append(snippet)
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
    history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """把 A 的材料拼成有限的上下文字典；键集合固定，不含任何全文字段。"""
    material = material or {}
    task = _dict(material.get("task"))
    result = _dict(material.get("result"))
    context = {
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
    # D-371：只有真读到原文片段才加这个键（没读到时上下文与旧版逐键一致）。
    slices = _slice_lines(material.get("_slices"))
    if slices:
        context["transcript_slices"] = slices
    conversation = _conversation(history)
    if conversation:
        context["conversation"] = conversation
    return context


def _slice_lines(raw: Any) -> list[dict[str, Any]]:
    """把读到的原文片段裁成有限行（≤40 行 / 每行 ≤400 字），只留 line/speaker/text。"""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw[:40]:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        out.append(
            {
                "line": item.get("line"),
                "speaker": item.get("speaker"),
                "text": text.strip()[:400],
            }
        )
    return out


def _conversation(history: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """D-376：会话短记忆（最近 ≤8 轮，只留问题/摘要/行动项/材料 id，不含正文）。"""
    if not isinstance(history, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in history[-8:]:
        if not isinstance(entry, dict):
            continue
        actions = []
        for action in (entry.get("action_items") or [])[:5]:
            if not isinstance(action, dict):
                continue
            actions.append(
                {
                    "who": action.get("who"),
                    "what": action.get("what"),
                    "when": action.get("when"),
                    "source_task_id": action.get("source_task_id"),
                }
            )
        out.append(
            {
                "question": str(entry.get("question") or "")[:200],
                "summary": str(entry.get("summary") or "")[:200],
                "action_items": actions,
                "material_ids": [str(value) for value in (entry.get("material_ids") or [])][:5],
            }
        )
    return out


# ---------------------------------------------------------------- 多选笔记 → 自由提问（P0）

MAX_QUESTION_CHARS = 500
MATERIAL_TITLE_CHARS = 120


def _indexed_snippets(result: dict[str, Any]) -> list[dict[str, Any]]:
    """带段号的片段：``index`` 从 1 起，作为模型引用时的 ``turn``（= 「第 N 段」）。

    仍复用 :func:`_snippets` 的白名单裁剪（≤3 段、每段 ≤500 字、只留 text/speaker/line）。
    """
    indexed: list[dict[str, Any]] = []
    for index, snippet in enumerate(_snippets(result), start=1):
        if isinstance(snippet, str):
            indexed.append({"index": index, "text": snippet})
        else:
            indexed.append(
                {
                    "index": index,
                    "text": snippet.get("text"),
                    "speaker": snippet.get("speaker"),
                    "line": snippet.get("line"),
                }
            )
    return indexed


def build_multi_context(
    materials: list[dict[str, Any]] | None,
    question: str,
    history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """多选会话的上下文：每条材料只带摘要/要点/待办/≤3 段片段，**绝不带全文**。

    键集合固定（question + materials[]），材料顺序 = 用户勾选顺序（A 侧已去重）：
    ``{"question": str, "materials": [{task_id,title,summary,keypoints,todos,snippets[]}]}``。
    """
    items: list[dict[str, Any]] = []
    for material in (materials or [])[:MAX_MATERIALS]:
        material = _dict(material)
        task = _dict(material.get("task"))
        result = _dict(material.get("result"))
        task_id = task.get("task_id") or task.get("id")
        items.append(
            {
                "task_id": task_id,
                "title": _clip(_text(task.get("display_name")), MATERIAL_TITLE_CHARS),
                "summary": _clip(_text(result.get("summary")), SUMMARY_CHARS),
                "keypoints": _keypoints(result.get("keypoints")),
                "todos": _todos(result.get("todos")),
                "snippets": _indexed_snippets(result),
            }
        )
    context = {
        "question": (question or "").strip()[:MAX_QUESTION_CHARS],
        "materials": items,
    }
    conversation = _conversation(history)
    if conversation:
        context["conversation"] = conversation
    return context
