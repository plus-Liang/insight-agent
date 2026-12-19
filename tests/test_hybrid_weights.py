"""D-412：混合排序权重可调——闸否掉 BM25 候选时走纯语义排序（bge 排序里目标常是第 1 名）。"""

from __future__ import annotations

from app.knowledge.hybrid import hybrid_rank
from app.retrieval.index import SearchHit


class _Embedder:
    """问题与"目标材料"同向；干扰材料正交。"""

    def embed(self, texts):
        return [[1.0, 0.0] if ("退不回来" in text or "目标" in text) else [0.0, 1.0]
                for text in texts]


ITEMS = [
    {"task_id": 1, "title": "干扰", "summary": "客户退款流程说明"},   # BM25 高、语义低
    {"task_id": 2, "title": "目标", "summary": "目标材料：退换货积压"},  # BM25 0、语义高
]


def test_default_weights_prefer_bm25_hit() -> None:
    hits = [SearchHit(task_id=1, score=9.0, scene="generic")]

    result = hybrid_rank(question="钱一直退不回来", items=ITEMS, hits=hits, embedder=_Embedder())

    assert [item["task_id"] for item in result.candidates][0] == 1


def test_pure_semantic_weights_rank_target_first() -> None:
    hits = [SearchHit(task_id=1, score=9.0, scene="generic")]

    result = hybrid_rank(
        question="钱一直退不回来",
        items=ITEMS,
        hits=hits,
        embedder=_Embedder(),
        bm25_weight=0.0,
        vector_weight=1.0,
    )

    assert [item["task_id"] for item in result.candidates][0] == 2


def test_pure_semantic_still_needs_min_similarity() -> None:
    class _WeakEmbedder:
        def embed(self, texts):
            return [[1.0, 0.0] if "退不回来" in text else [0.0, 1.0] for text in texts]

    result = hybrid_rank(
        question="钱一直退不回来",
        items=ITEMS,
        hits=[],
        embedder=_WeakEmbedder(),
        bm25_weight=0.0,
        vector_weight=1.0,
    )

    # 两份材料与问题的余弦都低于 0.45 → 全部不放行
    assert result.candidates == []