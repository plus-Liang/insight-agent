"""工具输出的字段白名单。

A 的 internal result 端点按契约不返回 transcript，但 B **不依赖上游永远正确**：
本模块按白名单重建 task/result，任何未列出的键（transcript/raw_text/...）一律丢弃。
snippets 额外保留 A 提供的 ``speaker``/``line`` 证据位置（其余键仍丢弃），
无证据时退化为纯字符串。
"""

from __future__ import annotations

from typing import Any

MAX_SNIPPETS = 3
SNIPPET_CHARS = 500
MAX_SPEAKER_CHARS = 32
SUMMARY_CHARS = 2000
FIELD_CHARS = 500
MAX_KEYPOINTS = 10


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
    """结果白名单：summary/keypoints/snippets，**永不**返回 transcript。"""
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
    normalized["snippets"] = _snippets(data)
    return normalized


def normalize_material(material: Any) -> dict[str, Any]:
    data = _dict(material)
    return {
        "task": structured_task(data.get("task")),
        "result": structured_result(data.get("result")),
    }
