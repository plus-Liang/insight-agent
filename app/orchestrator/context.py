"""上下文白名单：只允许「summary / keypoints / todos + 命中片段 ≤3 段」。

A 的 internal result 端点本身不返回 transcript，但 B 仍按**字段白名单**主动裁剪：
即使上游以后多回一个正文字段，这里也只读白名单键。问材料（ask）只构造
``build_multi_context``（1..5 条材料 + 问题），并附带极短的会话记忆。

硬约束：本模块不读、不拼、不记录任何全文；snippets 每段截断到 500 字符、最多 3 段，
只保留 ``text``/``speaker``/``line`` 三个键（speaker ≤32 字、line 正整数），
其余键（transcript/raw_text/start/end…）一概丢弃。
"""

from __future__ import annotations

from typing import Any

from app.orchestrator.session_contract import MAX_MATERIALS

#: D-401：回答时给多少段原文——单材料给足（细节问答需要），多材料按份均摊（防上下文爆炸）。
SNIPPETS_SINGLE = 8
#: 多材料按份给 3 段：5 份材料最坏情况下上下文与改动前持平；实测 4 段会让 3 份材料的
#: 长会话 p95 涨到 37s（D-401 对照实验），3 段在收益与时延之间更稳。
SNIPPETS_MULTI = 3
MAX_SNIPPETS_TOTAL = 15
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


def _snippets(result: dict[str, Any], limit: int = SNIPPETS_MULTI) -> list[str | dict[str, Any]]:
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
        if len(snippets) >= limit:
            break
    return snippets


def _conversation(history: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """D-376：会话短记忆（最近 ≤8 轮，只留问题/摘要/材料 id，不含正文）。"""
    if not isinstance(history, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in history[-8:]:
        if not isinstance(entry, dict):
            continue
        out.append(
            {
                "question": str(entry.get("question") or "")[:200],
                "summary": str(entry.get("summary") or "")[:200],
                "material_ids": [str(value) for value in (entry.get("material_ids") or [])][:5],
            }
        )
    return out


# ---------------------------------------------------------------- 多选笔记 → 自由提问（P0）

MAX_QUESTION_CHARS = 500
MATERIAL_TITLE_CHARS = 120


def _indexed_snippets(
    result: dict[str, Any],
    limit: int = SNIPPETS_MULTI,
    *,
    keep_range: tuple[int, int] | None = None,
) -> list[dict[str, Any]]:
    """带段号的片段：``index`` 从 1 起，作为模型引用时的 ``turn``（= 「第 N 段」）。

    仍复用 :func:`_snippets` 的白名单裁剪（≤3 段、每段 ≤500 字、只留 text/speaker/line）。
    """
    indexed: list[dict[str, Any]] = []
    for index, snippet in enumerate(_snippets(result, limit), start=1):
        # D-406 邻近窗口：段号仍用原始序号（引用/turn 指向原文第 N 段），只筛出窗口内
        if keep_range is not None and not (keep_range[0] <= index <= keep_range[1]):
            continue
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
    *,
    time_window: str | None = None,
    window: tuple[str, int, int] | None = None,
) -> dict[str, Any]:
    """多选会话的上下文：每条材料只带摘要/要点/片段（单材料 8 段、多材料各 4 段，总封顶 24）。

    键集合固定（question + materials[]），材料顺序 = 用户勾选顺序（A 侧已去重）：
    ``{"question": str, "materials": [{task_id,title,summary,keypoints,snippets[]}]}``。

    D-401：原来固定 3 段，一场 27 分钟的会模型只能看到 3 句，问细节经常答"材料里没提"。
    单材料场景是主力（"问这场会"），给到 8 段；多材料（2–5 份）每份 4 段，避免上下文膨胀。
    """
    material_list = list((materials or [])[:MAX_MATERIALS])
    per_material = SNIPPETS_SINGLE if len(material_list) == 1 else SNIPPETS_MULTI
    remaining = MAX_SNIPPETS_TOTAL
    items: list[dict[str, Any]] = []
    for material in material_list:
        material = _dict(material)
        task = _dict(material.get("task"))
        result = _dict(material.get("result"))
        task_id = task.get("task_id") or task.get("id")
        budget = max(0, min(per_material, remaining))
        keep_range = None
        if window is not None and str(task_id) == str(window[0]):
            keep_range = (window[1], window[2])
            # 窗口模式要在更长的片段列表里筛（A 侧按 snippet_limit 给到 20 段）
            budget = max(budget, window[2])
        snippets = _indexed_snippets(result, budget, keep_range=keep_range) if budget else []
        remaining -= len(snippets)
        items.append(
            {
                "task_id": task_id,
                "title": _clip(_text(task.get("display_name")), MATERIAL_TITLE_CHARS),
                "summary": _clip(_text(result.get("summary")), SUMMARY_CHARS),
                "keypoints": _keypoints(result.get("keypoints")),
                "snippets": snippets,
            }
        )
    context = {
        "question": (question or "").strip()[:MAX_QUESTION_CHARS],
        "materials": items,
    }
    # D-404：材料已按时间短语筛过时，告诉模型"这是筛过的范围"，
    # 否则它会对着材料说"材料里没有上个月的内容"（明明已经筛过）。
    if time_window:
        context["time_window"] = time_window
    conversation = _conversation(history)
    if conversation:
        context["conversation"] = conversation
    return context
