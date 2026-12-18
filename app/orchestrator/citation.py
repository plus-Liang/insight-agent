"""D-405：回答引用的确定性核验（不靠模型自觉）。

规则：
- 每条 `sources[i].quote` 必须**逐字**出现在它声明的材料的证据文本里：
  summary / keypoints(title+detail) / snippets(text)。
- 比对前做归一化：去掉所有空白与标点、统一小写；不做同义改写匹配（宁严勿松）。
- `turn` 指向第 N 段片段（1 起）时，优先只在该片段里找；找不到再看整份材料。
- 长度 < MIN_QUOTE_CHARS 的引用不核验（太短无法区分是抄的还是编的）。
- 没有 quote 的来源（模型只给 task_id）视为"无引用可核验"，不算失败。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

MIN_QUOTE_CHARS = 4

_STRIP = re.compile(r"[\s\W_]+", re.UNICODE)


class UnverifiedQuote:
    """一条无法核验的引用。"""

    __slots__ = ("index", "task_id", "turn", "quote")

    def __init__(self, index: int, task_id: Any, turn: Any, quote: str) -> None:
        self.index = index
        self.task_id = task_id
        self.turn = turn
        self.quote = quote

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"UnverifiedQuote(index={self.index}, task_id={self.task_id!r}, quote={self.quote!r})"

    def as_dict(self) -> dict[str, Any]:
        return {"index": self.index, "task_id": self.task_id, "turn": self.turn,
                "quote": self.quote}


def normalize(text: Any) -> str:
    """去空白/标点并小写；用于引用比对。"""
    return _STRIP.sub("", str(text or "")).lower()


def _material_evidence(result: dict[str, Any]) -> list[str]:
    """一份材料的全部证据文本（不含 transcript 全文）。"""
    parts: list[str] = [str(result.get("summary") or "")]
    for keypoint in result.get("keypoints") or []:
        if isinstance(keypoint, dict):
            parts.append(str(keypoint.get("title") or ""))
            parts.append(str(keypoint.get("detail") or ""))
    for snippet in result.get("snippets") or []:
        if isinstance(snippet, dict):
            parts.append(str(snippet.get("text") or ""))
        else:
            parts.append(str(snippet))
    return parts


def _snippet_texts(result: dict[str, Any]) -> list[str]:
    texts: list[str] = []
    for snippet in result.get("snippets") or []:
        if isinstance(snippet, dict):
            texts.append(str(snippet.get("text") or ""))
        else:
            texts.append(str(snippet))
    return texts


def unverified_quotes(
    sources: Iterable[Any],
    materials: Iterable[dict[str, Any]],
) -> list[UnverifiedQuote]:
    """返回无法在对应材料里找到的引用（空列表 = 全部可核验）。"""
    by_task: dict[str, dict[str, Any]] = {}
    for material in materials:
        task = material.get("task") if isinstance(material, dict) else None
        task = task if isinstance(task, dict) else {}
        result = material.get("result") if isinstance(material, dict) else None
        result = result if isinstance(result, dict) else {}
        task_id = task.get("task_id", task.get("id"))
        if task_id is None:
            continue
        by_task[str(task_id)] = result

    bad: list[UnverifiedQuote] = []
    for index, source in enumerate(sources or []):
        if not isinstance(source, dict):
            continue
        quote = str(source.get("quote") or "").strip()
        if len(normalize(quote)) < MIN_QUOTE_CHARS:
            continue  # 没有引用 / 太短：无引用可核验，不算失败
        task_id = source.get("task_id")
        result = by_task.get(str(task_id))
        if result is None:
            bad.append(UnverifiedQuote(index, task_id, source.get("turn"), quote))
            continue

        turn = source.get("turn")
        if isinstance(turn, int) and not isinstance(turn, bool) and turn > 0:
            snippets = _snippet_texts(result)
            if turn <= len(snippets) and normalize(quote) in normalize(snippets[turn - 1]):
                continue
        evidence = normalize("\n".join(_material_evidence(result)))
        if normalize(quote) not in evidence:
            bad.append(UnverifiedQuote(index, task_id, turn, quote))
    return bad


def drop_unverified_quotes(artifact: dict[str, Any], bad: Iterable[UnverifiedQuote]) -> int:
    """把核验失败的引用置空（保留 task_id/来源，不编造），返回处理条数。"""
    sources = artifact.get("sources") if isinstance(artifact, dict) else None
    if not isinstance(sources, list):
        return 0
    count = 0
    for item in bad:
        if 0 <= item.index < len(sources) and isinstance(sources[item.index], dict):
            sources[item.index]["quote"] = None
            count += 1
    return count