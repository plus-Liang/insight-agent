"""工具输出的字段白名单。

A 的 internal result 端点按契约不返回 transcript，但 B **不依赖上游永远正确**：
本模块按白名单重建 task/result/sibling，任何未列出的键（transcript/raw_text/...）
一律丢弃。跨材料 todos 只保留 ``done is not True`` 的未完成项，并补上
``source_task_id``，保证行动项能溯源到具体历史任务。snippets 额外保留 A 提供的
``speaker``/``line`` 证据位置（其余键仍丢弃），无证据时退化为纯字符串。
"""

from __future__ import annotations

import re
from typing import Any

MAX_SIBLINGS = 5
MAX_SNIPPETS = 3
SNIPPET_CHARS = 500
MAX_SPEAKER_CHARS = 32
SUMMARY_CHARS = 2000
FIELD_CHARS = 500
MAX_KEYPOINTS = 10
MAX_TODOS = 20

# A 的 internal todos 用 ``owner``/``deadline``（P5-C7 真实 smoke 暴露）；B 的对外字段
# 固定为 ``who``/``when``。两者都接受，但只输出 who/when，且不修改 A 的原始字段。
_OWNER_ALIASES = ("who", "owner")
_WHEN_ALIASES = ("when", "deadline")
_TODO_PASSTHROUGH_KEYS = ("done", "source_turn", "source_task_id")

# P6-C3 冒烟发现：A 的 todos 有时把说话人写进 action（``"王五：直播预告文案周五之前肯定给..."``）
# 而 ``owner`` 为 null。B 在归一化时按**保守**规则补 who：2–4 个中英文字母 + 冒号 + 正文；
# 常见非人名前缀（注意/备注/TODO…）不拆，纯数字/单字/空正文也不拆，避免误伤正文。
_SPEAKER_PREFIX = re.compile(r"^([\u4e00-\u9fa5A-Za-z]{2,4})\s*[：:]\s*(.+)$")
_NON_NAME_PREFIXES = frozenset(
    {
        "注意", "备注", "提醒", "说明", "要求", "建议", "结论", "决定", "目标", "问题",
        "待办", "跟进", "风险", "时间", "地点", "重点", "事项", "下一步", "本周", "下周",
        "todo", "note", "fixme", "action", "owner", "deadline", "warning", "attention",
    }
)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any, limit: int = FIELD_CHARS) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:limit] if text else None


def _task_id(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (str, int)) and str(value).strip():
        return str(value).strip()
    return None


def structured_task(task: Any) -> dict[str, Any]:
    """任务元数据白名单；``id`` 归一为 ``task_id``。"""
    data = _dict(task)
    result: dict[str, Any] = {}
    task_id = _task_id(data.get("task_id", data.get("id")))
    if task_id is not None:
        result["task_id"] = task_id
    user_id = _task_id(data.get("user_id"))
    if user_id is not None:
        result["user_id"] = user_id
    for key in ("status", "scene", "display_name"):
        value = _text(data.get(key))
        if value is not None:
            result[key] = value
    confidence = data.get("scene_confidence")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        result["scene_confidence"] = float(confidence)
    return result


def _keypoints(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value[:MAX_KEYPOINTS]:
        if isinstance(item, dict):
            result.append(
                {"title": _text(item.get("title"), 200), "detail": _text(item.get("detail"))}
            )
        elif isinstance(item, str) and item.strip():
            result.append({"title": item.strip()[:200], "detail": None})
    return result


def _positive_line(value: Any) -> int | None:
    """``line`` 只保留正整数；负数/零/布尔/浮点/非数字字符串一律丢弃（不猜）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
        return number if number > 0 else None
    return None


def _snippet(item: Any) -> str | dict[str, Any] | None:
    """单段片段：有 speaker/line 证据时输出 ``{text,speaker,line}``，否则退化为纯字符串。

    证据位置只保留 ``speaker``（≤32 字）与 ``line``（正整数）；两者都无效时仍是字符串，
    保证旧 A（纯字符串/只有 text）向后兼容。永远不透传 item 的其它键（transcript/raw_text…）。
    """
    if isinstance(item, dict):
        text = _text(item.get("text"), SNIPPET_CHARS)
        if text is None:
            return None
        speaker = _text(item.get("speaker"), MAX_SPEAKER_CHARS)
        line = _positive_line(item.get("line"))
        if speaker is None and line is None:
            return text
        return {"text": text, "speaker": speaker, "line": line}
    return _text(item, SNIPPET_CHARS)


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


def structured_result(result: Any) -> dict[str, Any]:
    """结果白名单：summary/keypoints/todos/snippets，**永不**返回 transcript。"""
    data = _dict(result)
    normalized: dict[str, Any] = {}
    task_id = _task_id(data.get("task_id"))
    if task_id is not None:
        normalized["task_id"] = task_id
    scene = _text(data.get("scene"))
    if scene is not None:
        normalized["scene"] = scene
    normalized["summary"] = _text(data.get("summary"), SUMMARY_CHARS)
    normalized["keypoints"] = _keypoints(data.get("keypoints"))
    normalized["todos"] = _todos(data.get("todos"))
    normalized["snippets"] = _snippets(data)
    return normalized


def _first_present(item: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    """按别名顺序取第一个非空值（``who`` 优先于 ``owner``，``when`` 优先于 ``deadline``）。"""
    for key in aliases:
        value = item.get(key)
        if value is not None and value != "":
            return value
    return None


def _split_speaker(action: Any, who: Any) -> tuple[str | None, Any]:
    """从 ``action`` 的「人名：」前缀补 who，并只剥离前缀（保留正文原句）。

    已有非空 who/owner 时一律不覆盖；前缀不像人名、或冒号后无正文时原样返回。
    """
    if _text(who) is not None or not isinstance(action, str):
        return None, action
    match = _SPEAKER_PREFIX.match(action.strip())
    if match is None:
        return None, action
    prefix, rest = match.group(1), match.group(2).strip()
    if not rest or prefix.lower() in _NON_NAME_PREFIXES:
        return None, action
    return prefix, rest


def _todos(value: Any) -> list[dict[str, Any]]:
    """todo 白名单 + A/B 字段兼容：``owner``→``who``、``deadline``→``when``。"""
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value[:MAX_TODOS]:
        if not isinstance(item, dict):
            continue
        action = item.get("action")
        who = _first_present(item, _OWNER_ALIASES)
        prefix_who, action = _split_speaker(action, who)
        picked: dict[str, Any] = {}
        if "action" in item:
            picked["action"] = action
        if any(alias in item for alias in _OWNER_ALIASES):
            picked["who"] = who
        if prefix_who is not None:
            picked["who"] = prefix_who
        if any(alias in item for alias in _WHEN_ALIASES):
            picked["when"] = _first_present(item, _WHEN_ALIASES)
        for key in _TODO_PASSTHROUGH_KEYS:
            if key in item:
                picked[key] = item.get(key)
        if picked:
            result.append(picked)
    return result


def pending_todos(value: Any, source_task_id: str) -> list[dict[str, Any]]:
    """跨材料只带未完成待办（``done is True`` 的历史事项直接丢弃）。

    ``source_task_id`` 优先用 todo 自带的，否则用所属 sibling 的 task_id；who/what
    原样保留（只做去空白/长度裁剪），保证与原文一致、可逐条溯源。
    """
    result: list[dict[str, Any]] = []
    for todo in _todos(value):
        if todo.get("done") is True:
            continue
        action = _text(todo.get("action")) or _text(todo.get("what"))
        if action is None:
            continue
        own_source = _task_id(todo.get("source_task_id")) or source_task_id
        item: dict[str, Any] = {
            "action": action,
            "who": _text(todo.get("who")),
            "when": _text(todo.get("when")),
            "done": False,
            "source_task_id": own_source,
        }
        source_turn = todo.get("source_turn")
        if isinstance(source_turn, (int, str)) and not isinstance(source_turn, bool):
            item["source_turn"] = source_turn
        result.append(item)
    return result


def normalize_material(material: Any) -> dict[str, Any]:
    data = _dict(material)
    return {
        "task": structured_task(data.get("task")),
        "result": structured_result(data.get("result")),
    }


def normalize_sibling(sibling: Any) -> dict[str, Any] | None:
    """单条同标签材料：task_id/scene/summary + 仅未完成 todos。"""
    data = _dict(sibling)
    task_id = _task_id(data.get("task_id", data.get("id")))
    if task_id is None:
        return None
    return {
        "task_id": task_id,
        "scene": _text(data.get("scene")),
        "summary": _text(data.get("summary"), SUMMARY_CHARS),
        "todos": pending_todos(data.get("todos"), task_id),
    }


def normalize_siblings(siblings: Any, limit: int = MAX_SIBLINGS) -> list[dict[str, Any]]:
    if not isinstance(siblings, list):
        return []
    cap = max(1, min(MAX_SIBLINGS, int(limit)))
    result: list[dict[str, Any]] = []
    for sibling in siblings:
        normalized = normalize_sibling(sibling)
        if normalized is not None:
            result.append(normalized)
        if len(result) >= cap:
            break
    return result