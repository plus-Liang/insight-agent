"""纯 Python BM25 材料索引（P6-C1 检索层）。

边界：
- 只索引 A materials 接口允许的四个正文字段（summary/keypoints/snippets/todos），
  **不索引 transcript**（即使调用方多传也会被忽略）；``task_id`` 只作元数据；
- 同 ``task_id`` 重复材料按“后者覆盖前者”去重，``size`` 为去重后的文档数；
- 空索引、空 query（含纯标点）、``limit <= 0`` 一律返回 ``[]``；
- 不接 orchestrator、不持久化、不依赖第三方库。
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.retrieval.tokenize import tokenize

K1 = 1.5
B = 0.75
DEFAULT_LIMIT = 10


@dataclass(frozen=True)
class SearchHit:
    """一条检索结果：只暴露 task_id / 分数 / scene，不带正文。"""

    task_id: int
    score: float
    scene: str


@dataclass
class _Doc:
    task_id: int
    scene: str
    term_freq: Counter[str] = field(default_factory=Counter)
    length: int = 0


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _dicts(value: Any) -> Iterable[Mapping[str, Any]]:
    if not isinstance(value, (list, tuple)):
        return ()
    return (item for item in value if isinstance(item, Mapping))


def _task_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def _document_text(item: Mapping[str, Any]) -> str:
    """把白名单字段拼成文档；明确不读 transcript。"""
    parts: list[str] = [_text(item.get("summary"))]
    for keypoint in _dicts(item.get("keypoints")):
        parts.append(_text(keypoint.get("title")))
        parts.append(_text(keypoint.get("detail")))
    for snippet in _dicts(item.get("snippets")):
        parts.append(_text(snippet.get("text")))
    for todo in _dicts(item.get("todos")):
        parts.append(_text(todo.get("action")))
        parts.append(_text(todo.get("owner")))
        parts.append(_text(todo.get("deadline")))
    return " ".join(part for part in parts if part)


class MaterialIndex:
    """内存 BM25 索引；``build`` 可重复调用（全量重建）。"""

    def __init__(self) -> None:
        self._docs: list[_Doc] = []
        self._doc_freq: Counter[str] = Counter()
        self._avgdl = 0.0

    @property
    def size(self) -> int:
        """已索引材料数（按 task_id 去重）。"""
        return len(self._docs)

    def build(self, items: Iterable[Mapping[str, Any]]) -> "MaterialIndex":
        """重建索引；非映射条目与无合法 task_id 的条目直接跳过。"""
        docs: dict[int, _Doc] = {}
        for item in items:
            if not isinstance(item, Mapping):
                continue
            task_id = _task_id(item.get("task_id"))
            if task_id is None:
                continue
            tokens = tokenize(_document_text(item))
            docs[task_id] = _Doc(
                task_id=task_id,
                scene=_text(item.get("scene")),
                term_freq=Counter(tokens),
                length=len(tokens),
            )
        self._docs = list(docs.values())
        doc_freq: Counter[str] = Counter()
        for doc in self._docs:
            doc_freq.update(doc.term_freq.keys())
        self._doc_freq = doc_freq
        total = sum(doc.length for doc in self._docs)
        self._avgdl = total / len(self._docs) if self._docs else 0.0
        return self

    def search(
        self,
        query: str,
        *,
        scene: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> list[SearchHit]:
        """返回按 BM25 分数降序的结果；同分时 task_id 升序保持稳定。"""
        if not self._docs or not isinstance(query, str):
            return []
        try:
            capped = int(limit)
        except (TypeError, ValueError):
            return []
        if capped <= 0:
            return []
        query_terms = sorted(set(tokenize(query)))
        if not query_terms:
            return []

        total_docs = len(self._docs)
        avgdl = self._avgdl or 1.0
        wanted_scene = _text(scene)
        hits: list[SearchHit] = []
        for doc in self._docs:
            if wanted_scene and doc.scene != wanted_scene:
                continue
            score = 0.0
            for term in query_terms:
                term_freq = doc.term_freq.get(term, 0)
                if not term_freq:
                    continue
                doc_freq = self._doc_freq.get(term, 0)
                idf = math.log(1 + (total_docs - doc_freq + 0.5) / (doc_freq + 0.5))
                denominator = term_freq + K1 * (1 - B + B * doc.length / avgdl)
                score += idf * term_freq * (K1 + 1) / denominator
            if score > 0:
                hits.append(SearchHit(task_id=doc.task_id, score=score, scene=doc.scene))

        hits.sort(key=lambda hit: (-hit.score, hit.task_id))
        return hits[:capped]