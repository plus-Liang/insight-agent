"""P3b3 混合检索：最近 50 条材料上「BM25 归一化 + 本地向量 cosine」各半混合，取 top 20 进 LLM rerank。

数据口径（卡面 P3b3）：

1. 候选池 = 本次拉到的全部材料（≤50 条，按 ``task_id`` 去重，口径与
   :class:`app.retrieval.index.MaterialIndex` 一致：后者覆盖前者、位置按首次出现）；
2. BM25 分取 ``MaterialIndex.search`` 的原始分，在候选池内做 **min-max 归一化到 0..1**
   （全池同分时统一按 1.0 处理，避免除零；全池零分时统一 0.0）；
3. 向量分 = 问题向量与候选文本（:func:`candidate_text`：title + summary + keypoints 的纯文本，
   ≤300 字，**不含 transcript、不带 rerank 的 ``title:`` 之类的 prompt 标签**——标签会稀释相似度，
   实测同一材料加标签后 0.492、纯文本 0.506）向量的 cosine，截到 0..1；
4. ``score = 0.5 * bm25_norm + 0.5 * cosine``，按分数降序（同分 ``task_id`` 升序）取 top 20，
   之后仍走现有 LLM rerank top 5；
5. **零 BM25 命中的候选**只有 cosine ≥ ``MIN_SEMANTIC_SIMILARITY``（0.45）才允许进入候选池：
   这条闸门保住「问题与材料无关时不调模型、直接回『没有找到直接依据』」的既有成本约定。
   阈值取自本机 bge-small-zh-v1.5 实测：相关 0.482–0.622（「发货慢」vs「客户反馈交付延迟」
   这类材料），无关最高 0.430（3 问题 × 12 材料矩阵；更早的 5×5 探针最高 0.426）。
   不取 0.5 是因为「发货慢→交付延迟」这类合法命中只有 0.482 会被误挡；取 0.45 偏向召回——
   判错的代价只是多一次 LLM 调用，不会污染答案（作答仍只依据材料，sources 仍只认入选材料）；
6. 模型缺失 / 加载失败 / 推理异常 / 返回形状不符 → **完全回退现有 BM25 top 20 → rerank**，
   行为与 P3b2 一致（``embedding_used=False``）。

边界：本模块只在内存里排序，不建向量库、不落库、不额外调模型；BM25 仍是召回基线。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.knowledge.rerank import (
    DIGEST_CHARS,
    KEYPOINT_CHARS,
    MAX_CANDIDATES,
    MAX_KEYPOINTS,
    TITLE_CHARS,
)
from app.log import get_logger
from app.retrieval.index import SearchHit

logger = get_logger("knowledge.hybrid")

#: BM25 归一化分权重（卡面：0.5 / 0.5）。
BM25_WEIGHT = 0.5
#: 向量 cosine 权重。
VECTOR_WEIGHT = 0.5
#: 零 BM25 命中的语义候选闸门（0.45；理由与实测见模块 docstring 第 5 条）。
MIN_SEMANTIC_SIMILARITY = 0.45


class Embedder(Protocol):
    """最小 embedding 契约：成功返回逐条向量，失败返回 ``None``（不抛异常）。"""

    def embed(self, texts: Sequence[str]) -> list[list[float]] | None: ...


@dataclass(frozen=True)
class HybridResult:
    """一次混合排序的结果：候选（已按融合分排序）+ 观测口径。"""

    candidates: list[dict[str, Any]] = field(default_factory=list)
    embedding_used: bool = False
    embedding_cached: int = 0


def _task_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _clip(value: str | None, limit: int) -> str | None:
    return value[:limit] if value is not None else None


def candidate_text(item: Mapping[str, Any], limit: int = DIGEST_CHARS) -> str:
    """向量化用的候选文本：title + summary + keypoints（≤300 字），不读 transcript、无 prompt 标签。"""
    parts: list[str] = []
    title = _text(item.get("title"))
    if title:
        parts.append(_clip(title, TITLE_CHARS) or "")
    summary = _text(item.get("summary"))
    if summary:
        parts.append(summary)
    points: list[str] = []
    raw_keypoints = item.get("keypoints")
    if isinstance(raw_keypoints, (list, tuple)):
        for keypoint in raw_keypoints:
            if not isinstance(keypoint, Mapping):
                continue
            line = " / ".join(
                part
                for part in (_text(keypoint.get("title")), _text(keypoint.get("detail")))
                if part
            )
            if not line:
                continue
            points.append(_clip(line, KEYPOINT_CHARS) or "")
            if len(points) >= MAX_KEYPOINTS:
                break
    if points:
        parts.append(" ".join(points))
    return _clip(" ".join(parts), limit) or "(no structured summary)"


def _candidate_pool(items: Sequence[Any]) -> list[dict[str, Any]]:
    """按 task_id 去重（后者覆盖前者，位置按首次出现），过滤非法条目。"""
    by_id: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        task_id = _task_id(item.get("task_id"))
        if task_id is None:
            continue
        if task_id not in by_id:
            order.append(task_id)
        by_id[task_id] = dict(item)
    return [by_id[task_id] for task_id in order]


def _vector(value: Any) -> list[float] | None:
    """校验一条向量：非空、数值有限；否则视为无效（触发整体回退）。"""
    if not isinstance(value, (list, tuple)) or not value:
        return None
    vector: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        number = float(item)
        if math.isnan(number) or math.isinf(number):
            return None
        vector.append(number)
    return vector


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    """真 cosine（不依赖上游是否归一化），零向量返回 0.0，截到 0..1。"""
    if len(left) != len(right):
        return 0.0
    dot = 0.0
    left_norm = 0.0
    right_norm = 0.0
    for a, b in zip(left, right):
        dot += a * b
        left_norm += a * a
        right_norm += b * b
    if left_norm <= 0.0 or right_norm <= 0.0:
        return 0.0
    value = dot / math.sqrt(left_norm * right_norm)
    return max(0.0, min(1.0, value))


def _min_max(values: Sequence[float]) -> list[float]:
    """把 BM25 原始分压到 0..1；全池同分按 1.0（有命中）/ 0.0（全零）处理。"""
    if not values:
        return []
    lowest = min(values)
    highest = max(values)
    spread = highest - lowest
    if spread <= 0.0:
        return [1.0 if value > 0.0 else 0.0 for value in values]
    return [(value - lowest) / spread for value in values]


def _cache_hits(embedder: Any) -> int:
    value = getattr(embedder, "cache_hit_count", 0)
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def _bm25_candidates(
    hits: Sequence[SearchHit], by_id: Mapping[int, dict[str, Any]]
) -> list[dict[str, Any]]:
    """现有行为：BM25 顺序，只保留本次拉到的材料，最多 20 条。"""
    ordered: list[dict[str, Any]] = []
    for hit in hits:
        item = by_id.get(int(hit.task_id))
        if item is not None:
            ordered.append(item)
        if len(ordered) >= MAX_CANDIDATES:
            break
    return ordered


def hybrid_rank(
    *,
    question: str,
    items: Sequence[Any],
    hits: Sequence[SearchHit],
    embedder: Embedder | None = None,
    bm25_weight: float = BM25_WEIGHT,
    vector_weight: float = VECTOR_WEIGHT,
    max_candidates: int = MAX_CANDIDATES,
) -> HybridResult:
    """BM25 + 向量融合排序；``embedder`` 为空或不可用时原样返回 BM25 top 20。

    D-412：权重可调——当 BM25 候选已被相关性闸全否时，调用方传
    ``bm25_weight=0, vector_weight=1`` 走纯语义排序（此时 BM25 分数已无信息量）。
    """
    pool = _candidate_pool(items)
    by_id = {int(item["task_id"]): item for item in pool}
    fallback = _bm25_candidates(hits, by_id)
    if embedder is None or not pool:
        return HybridResult(candidates=fallback)

    texts = [candidate_text(item) for item in pool]
    before = _cache_hits(embedder)
    try:
        vectors = embedder.embed([question, *texts])
    except Exception as exc:  # 契约要求不抛；这里仍防御一次，绝不让检索 500
        logger.warning(
            "knowledge_embedding_failed",
            extra={"reason": type(exc).__name__, "candidates": len(pool)},
        )
        vectors = None
    if not isinstance(vectors, (list, tuple)) or len(vectors) != len(pool) + 1:
        logger.info(
            "knowledge_embedding_unavailable",
            extra={"candidates": len(pool), "got": type(vectors).__name__},
        )
        return HybridResult(candidates=fallback)

    query_vector = _vector(vectors[0])
    document_vectors = [_vector(vector) for vector in vectors[1:]]
    if query_vector is None or any(vector is None for vector in document_vectors):
        logger.info("knowledge_embedding_invalid", extra={"candidates": len(pool)})
        return HybridResult(candidates=fallback)

    bm25_scores = {int(hit.task_id): float(hit.score) for hit in hits}
    raw_bm25 = [bm25_scores.get(int(item["task_id"]), 0.0) for item in pool]
    normalized = _min_max(raw_bm25)

    total_weight = bm25_weight + vector_weight
    if total_weight <= 0:
        raise ValueError("bm25_weight + vector_weight must be > 0")
    scored: list[tuple[float, int]] = []
    for index, item in enumerate(pool):
        similarity = _cosine(query_vector, document_vectors[index] or [])
        # 零 BM25 命中：只放行语义足够接近的候选，保住「无关问题不调模型」
        if (raw_bm25[index] <= 0.0 or bm25_weight <= 0) and similarity < MIN_SEMANTIC_SIMILARITY:
            continue
        blended = (bm25_weight * normalized[index] + vector_weight * similarity) / total_weight
        scored.append((blended, int(item["task_id"])))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))

    candidates = [by_id[task_id] for _, task_id in scored[:max_candidates]]
    cached = max(0, _cache_hits(embedder) - before)
    logger.info(
        "knowledge_hybrid_done",
        extra={
            "pool": len(pool),
            "selected": len(candidates),
            "semantic_only": len(scored) - sum(1 for value in raw_bm25 if value > 0.0),
            "embedding_cached": cached,
        },
    )
    return HybridResult(candidates=candidates, embedding_used=True, embedding_cached=cached)


__all__ = [
    "BM25_WEIGHT",
    "Embedder",
    "HybridResult",
    "MIN_SEMANTIC_SIMILARITY",
    "VECTOR_WEIGHT",
    "candidate_text",
    "hybrid_rank",
]
