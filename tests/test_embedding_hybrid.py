"""检索层：本地 embedding + 混合排序（原 P3b3 能力，知识库删除后只保留问答兜底所需部分）。

覆盖：

- 混合排序：``0.5*归一化 BM25 + 0.5*cosine``，零 BM25 的语义候选能进入候选池；
- 模型缺失 / 返回 None / 形状不符 / 抛异常 → 完全回退纯 BM25；
- 进程内 LRU 缓存文本向量（重复文本不重复推理、超出上限按最旧淘汰）；
- 真实本机模型（``D:\\new\\models\\bge-small-zh-v1.5``）：512 维、L2=1、
  「发货慢」能命中「交付延迟」材料；模型未就位时自动 skip。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.retrieval.hybrid import (
    BM25_WEIGHT,
    MIN_SEMANTIC_SIMILARITY,
    VECTOR_WEIGHT,
    candidate_text,
    hybrid_rank,
)
from app.retrieval.index import MaterialIndex
from app.retrieval.local_embed import LocalEmbedder

REPO_ROOT = Path(__file__).resolve().parents[1]


class FakeEmbedder:
    """按文本查表返回向量；可配置返回 None / 形状不符 / 抛异常，并记录收到的 texts。"""

    def __init__(
        self,
        vectors: dict[str, list[float]] | None = None,
        *,
        default: list[float] | None = None,
        return_none: bool = False,
        truncate_to: int | None = None,
        error: Exception | None = None,
        hits_per_call: int = 0,
    ) -> None:
        self.vectors = dict(vectors or {})
        self.default = default if default is not None else [0.0, 1.0]
        self.return_none = return_none
        self.truncate_to = truncate_to
        self.error = error
        self.hits_per_call = hits_per_call
        self.calls: list[list[str]] = []
        self._hits = 0

    @property
    def cache_hit_count(self) -> int:
        return self._hits

    def embed(self, texts: list[str]) -> list[list[float]] | None:
        self.calls.append(list(texts))
        self._hits += self.hits_per_call
        if self.error is not None:
            raise self.error
        if self.return_none:
            return None
        vectors = [list(self.vectors.get(text, self.default)) for text in texts]
        if self.truncate_to is not None:
            return vectors[: self.truncate_to]
        return vectors


def material(
    task_id: int,
    *,
    title: str = "",
    summary: str = "",
    keypoints: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "title": title,
        "summary": summary,
        "keypoints": keypoints or [],
        "snippets": [],
    }


def _cosine(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = sum(a * a for a in left) ** 0.5
    right_norm = sum(b * b for b in right) ** 0.5
    return dot / (left_norm * right_norm)


# ---------------------------------------------------------------- 混合排序


def test_hybrid_ranks_semantic_candidate_above_weak_bm25_hits() -> None:
    items = [
        material(951, title="项目周会", summary="发货 物流 快递"),
        material(952, title="客户投诉", summary="交付延迟风险"),
        material(953, title="仓储同步", summary="发货 发货"),
    ]
    hits = MaterialIndex().build(items).search("发货慢", limit=len(items))
    question = "发货慢"
    embedder = FakeEmbedder(
        {question: [1.0, 0.0], candidate_text(items[1]): [1.0, 1.0]},
        default=[0.0, 1.0],
    )

    result = hybrid_rank(question=question, items=items, hits=hits, embedder=embedder)

    assert result.embedding_used is True
    assert [item["task_id"] for item in result.candidates] == [953, 952, 951]
    assert embedder.calls[0][0] == question
    assert len(embedder.calls[0]) == len(items) + 1
    assert all(0 < len(text) <= 300 for text in embedder.calls[0][1:])


def test_hybrid_score_uses_half_bm25_half_cosine() -> None:
    """权重口径：分数 = 0.5*归一化 BM25 + 0.5*cosine。"""
    assert (BM25_WEIGHT, VECTOR_WEIGHT) == (0.5, 0.5)
    items = [
        material(951, summary="发货 物流 快递"),
        material(952, summary="交付延迟风险"),
    ]
    hits = MaterialIndex().build(items).search("发货慢", limit=len(items))
    question = "发货慢"
    embedder = FakeEmbedder(
        {question: [1.0, 0.0], candidate_text(items[1]): [1.0, 0.0]},
        default=[0.0, 1.0],
    )

    result = hybrid_rank(question=question, items=items, hits=hits, embedder=embedder)

    assert result.embedding_used is True
    assert [item["task_id"] for item in result.candidates] == [951, 952]


def test_hybrid_skips_semantic_candidate_below_similarity_floor() -> None:
    items = [material(951, summary="发货 物流 快递"), material(952, summary="午餐与天气")]
    hits = MaterialIndex().build(items).search("发货慢", limit=len(items))
    question = "发货慢"
    embedder = FakeEmbedder(
        {question: [1.0, 0.0], candidate_text(items[1]): [0.0, 1.0]},
        default=[0.0, 1.0],
    )

    result = hybrid_rank(question=question, items=items, hits=hits, embedder=embedder)

    assert [item["task_id"] for item in result.candidates] == [951]
    assert MIN_SEMANTIC_SIMILARITY == 0.45


def test_hybrid_without_embedder_keeps_bm25_order_and_caps_20() -> None:
    items = [material(task_id, summary="项目预算与排期") for task_id in range(951, 976)]
    hits = MaterialIndex().build(items).search("项目预算", limit=len(items))

    result = hybrid_rank(question="项目预算", items=items, hits=hits, embedder=None)

    assert result.embedding_used is False
    assert result.embedding_cached == 0
    assert [item["task_id"] for item in result.candidates] == list(range(951, 971))


@pytest.mark.parametrize(
    "embedder",
    [
        FakeEmbedder(return_none=True),
        FakeEmbedder(truncate_to=1),
        FakeEmbedder(error=RuntimeError("onnx boom")),
    ],
    ids=["none", "shape", "raise"],
)
def test_hybrid_falls_back_to_bm25_when_embedding_unavailable(embedder: FakeEmbedder) -> None:
    items = [material(task_id, summary="项目预算与排期") for task_id in range(951, 959)]
    hits = MaterialIndex().build(items).search("项目预算", limit=len(items))

    result = hybrid_rank(question="项目预算", items=items, hits=hits, embedder=embedder)

    assert result.embedding_used is False
    assert result.embedding_cached == 0
    assert [item["task_id"] for item in result.candidates] == list(range(951, 959))


def test_embedding_text_never_contains_transcript() -> None:
    item = material(951, title="周会", summary="项目预算")
    item["transcript"] = "绝不能进向量的全文"

    text = candidate_text(item)

    assert "绝不能进向量的全文" not in text
    assert "transcript" not in text


# ---------------------------------------------------------------- LocalEmbedder：缓存 / 缺失 / 输入校验


def _stub_encoder(embedder: LocalEmbedder, calls: list[list[str]], monkeypatch) -> None:
    """绕过 ONNX：把 _ensure_ready 置真，_encode_batch 换成记录器。"""
    monkeypatch.setattr(embedder, "_ensure_ready", lambda: True)
    monkeypatch.setattr(
        embedder,
        "_encode_batch",
        lambda texts: (calls.append(list(texts)) or [[1.0, 0.0] for _ in texts]),
    )


def test_local_embed_caches_vectors_and_only_encodes_misses(tmp_path, monkeypatch) -> None:
    embedder = LocalEmbedder(model_dir=tmp_path)
    calls: list[list[str]] = []
    _stub_encoder(embedder, calls, monkeypatch)

    first = embedder.embed(["a", "b"])
    second = embedder.embed(["a", "c"])

    assert first == [[1.0, 0.0], [1.0, 0.0]]
    assert second == [[1.0, 0.0], [1.0, 0.0]]
    assert calls == [["a", "b"], ["c"]]
    assert embedder.cache_hit_count == 1
    assert embedder.cache_size == 3


def test_local_embed_cache_is_lru_bounded(tmp_path, monkeypatch) -> None:
    embedder = LocalEmbedder(model_dir=tmp_path, cache_max=2)
    calls: list[list[str]] = []
    _stub_encoder(embedder, calls, monkeypatch)

    embedder.embed(["a", "b"])
    embedder.embed(["c"])
    assert embedder.cache_size == 2
    embedder.embed(["a"])

    assert calls == [["a", "b"], ["c"], ["a"]]


def test_local_embed_missing_model_returns_none_without_raising(tmp_path) -> None:
    embedder = LocalEmbedder(model_dir=tmp_path)

    assert embedder.available is False
    assert embedder.embed(["x"]) is None
    assert embedder.embed(["y"]) is None
    assert embedder.loaded is False


def test_local_embed_rejects_non_sequence_input(tmp_path) -> None:
    embedder = LocalEmbedder(model_dir=tmp_path)
    assert embedder.embed(123) is None  # type: ignore[arg-type]
    assert embedder.embed({"a": 1}) is None  # type: ignore[arg-type]


# ---------------------------------------------------------------- 真实本机模型


def _real_embedder() -> LocalEmbedder:
    embedder = LocalEmbedder()
    if not embedder.available:
        pytest.skip("本地 bge-small-zh-v1.5 未就位（容器/CI 无模型时跳过）")
    return embedder


def test_real_model_dimensions_normalisation_and_semantics() -> None:
    embedder = _real_embedder()

    vectors = embedder.embed(["发货慢", "交付延迟", "投诉发货太慢", "今天天气不错，午餐吃什么"])
    assert vectors is not None
    assert len(vectors) == 4
    assert len(vectors[0]) == 512
    for vector in vectors:
        assert abs(sum(value * value for value in vector) - 1.0) < 1e-5

    related = _cosine(vectors[0], vectors[1])
    paraphrase = _cosine(vectors[0], vectors[2])
    unrelated = _cosine(vectors[0], vectors[3])
    assert related >= MIN_SEMANTIC_SIMILARITY
    assert paraphrase >= related
    assert unrelated < MIN_SEMANTIC_SIMILARITY


def test_real_model_ranks_semantic_material_that_bm25_misses() -> None:
    items = [
        material(951, title="周会", summary="客户反馈交付延迟，需给出补偿方案"),
        material(952, title="午餐", summary="午餐订餐与天气"),
    ]
    question = "发货慢"
    hits = MaterialIndex().build(items).search(question, limit=len(items))
    assert [hit.task_id for hit in hits] == []  # 纯 BM25 零命中

    result = hybrid_rank(question=question, items=items, hits=hits, embedder=_real_embedder())

    assert result.embedding_used is True
    assert [item["task_id"] for item in result.candidates][0] == 951