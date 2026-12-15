"""P3b3 本地 embedding + 混合检索：融合排序、模型缺失回退、向量缓存、stats、真实模型语义。

覆盖卡面验收：

- 混合排序：``0.5*归一化 BM25 + 0.5*cosine``，零 BM25 的语义候选能进入 top20；
- 模型缺失 / 返回 None / 形状不符 / 抛异常 → 完全回退纯 BM25（行为与 P3b2 一致）；
- 与材料无关的问题仍「不调模型、直接说没有依据」（零 BM25 候选有 cosine 闸门）；
- 进程内 LRU 缓存文本向量（重复文本不重复推理、超出上限按最旧淘汰）；
- ``stats.embedding_used`` / ``stats.embedding_cached`` 口径；
- 真实本机模型（``D:\\new\\models\\bge-small-zh-v1.5``）：512 维、L2=1、语义相近度；
  「发货慢」能命中「交付延迟」材料，而同口径纯 BM25 **命中不到**（模型未就位时自动 skip）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from app.knowledge.hybrid import (
    BM25_WEIGHT,
    MIN_SEMANTIC_SIMILARITY,
    VECTOR_WEIGHT,
    candidate_text,
    hybrid_rank,
)
from app.knowledge.local_embed import LocalEmbedder
from app.knowledge.service import NO_BASIS_ANSWER, KnowledgeService
from app.retrieval.index import MaterialIndex

REPO_ROOT = Path(__file__).resolve().parents[1]
USER = 7


# ---------------------------------------------------------------- 替身


@dataclass(frozen=True)
class FakeChatResponse:
    content: str
    total_tokens: int = 123
    model: str = "fake-model"


class FakeMaterials:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self.items = items
        self.calls: list[dict[str, Any]] = []

    def __enter__(self) -> "FakeMaterials":
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def get_recent(self, *, user_id: Any, limit: int = 50, q: str | None = None):
        self.calls.append({"user_id": str(user_id), "limit": limit, "q": q})
        return list(self.items)


class FakeChat:
    def __init__(self, content: str = "答案", *, total_tokens: int = 123) -> None:
        self.content = content
        self.total_tokens = total_tokens
        self.calls: list[dict[str, Any]] = []

    def __enter__(self) -> "FakeChat":
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def chat(self, *, user_id: Any, task_id: Any, messages: list[dict[str, str]]):
        self.calls.append({"user_id": str(user_id), "task_id": task_id, "messages": messages})
        return FakeChatResponse(content=self.content, total_tokens=self.total_tokens)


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
        "todos": [],
        "snippets": [],
    }


def answer_json(sources: list[dict[str, Any]] | None = None) -> str:
    return json.dumps(
        {"answer": "已确认", "sources": sources if sources is not None else []},
        ensure_ascii=False,
    )


def build_service(
    items: list[dict[str, Any]],
    chat: FakeChat,
    embedder: Any | None = None,
) -> KnowledgeService:
    materials = FakeMaterials(items)
    return KnowledgeService(
        materials_factory=lambda: materials,
        chat_factory=lambda: chat,
        embedder=embedder,
    )


def selected_ids(chat: FakeChat) -> list[int]:
    context = json.loads(chat.calls[-1]["messages"][1]["content"])
    return [int(item["task_id"]) for item in context["materials"]]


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
    # 953 BM25 最强（0.5*1 + 0）= 0.5；952 零 BM25 但 cosine≈0.707（0.354）；951 归一化 0 且 cos 0。
    assert [item["task_id"] for item in result.candidates] == [953, 952, 951]
    # 问题在前，候选摘要按池顺序；池里每条都送进 embedder
    assert embedder.calls[0][0] == question
    assert len(embedder.calls[0]) == len(items) + 1
    assert all(0 < len(text) <= 300 for text in embedder.calls[0][1:])


def test_hybrid_score_uses_half_bm25_half_cosine() -> None:
    """权重口径：分数 = 0.5*归一化 BM25 + 0.5*cosine（cos 高的零 BM25 候选能进 top20）。"""
    assert (BM25_WEIGHT, VECTOR_WEIGHT) == (0.5, 0.5)
    items = [
        material(951, summary="发货 物流 快递"),
        material(952, summary="交付延迟风险"),
    ]
    hits = MaterialIndex().build(items).search("发货慢", limit=len(items))
    question = "发货慢"
    # 952 的 cosine 刚好卡在闸门上（0.5）：0.5*0 + 0.5*0.5 = 0.25 < 951 的 0.5*1 + 0 = 0.5
    embedder = FakeEmbedder(
        {question: [1.0, 0.0], candidate_text(items[1]): [1.0, 0.0]},
        default=[0.0, 1.0],
    )

    result = hybrid_rank(question=question, items=items, hits=hits, embedder=embedder)

    assert result.embedding_used is True
    assert [item["task_id"] for item in result.candidates] == [951, 952]


def test_hybrid_skips_semantic_candidate_below_similarity_floor() -> None:
    """无关材料（零 BM25 + cosine < 0.5）不进入候选池：保住「无关问题不调模型」。"""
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


# ---------------------------------------------------------------- 服务层：stats / 回退 / 不读 transcript


def test_service_reports_embedding_stats_and_keeps_rerank_chain() -> None:
    items = [material(task_id, summary="项目预算与排期") for task_id in range(951, 959)]
    chat = FakeChat(answer_json([{"task_id": 951, "quote": "项目预算"}]))
    embedder = FakeEmbedder(hits_per_call=3)
    service = build_service(items, chat, embedder)

    payload = service.ask(user_id=USER, question="项目预算")

    stats = payload["stats"]
    assert stats["embedding_used"] is True
    assert stats["embedding_cached"] == 3  # 每次 embed 的缓存命中差
    assert stats["rerank_calls"] == 1  # 候选 >5 仍走现有 rerank
    assert stats["llm_calls"] == 2


def test_service_without_embedder_keeps_bm25_behaviour() -> None:
    items = [material(task_id, summary="项目预算与排期") for task_id in range(951, 959)]
    chat = FakeChat(answer_json([{"task_id": 951, "quote": "项目预算"}]))
    service = build_service(items, chat, None)

    payload = service.ask(user_id=USER, question="项目预算")

    assert payload["stats"]["embedding_used"] is False
    assert payload["stats"]["embedding_cached"] == 0
    assert selected_ids(chat) == [951, 952, 953, 954, 955]


def test_service_embedding_failure_falls_back_to_bm25() -> None:
    items = [material(task_id, summary="项目预算与排期") for task_id in range(951, 959)]
    chat = FakeChat(answer_json([{"task_id": 951, "quote": "项目预算"}]))
    service = build_service(items, chat, FakeEmbedder(return_none=True))

    payload = service.ask(user_id=USER, question="项目预算")

    assert payload["stats"]["embedding_used"] is False
    assert selected_ids(chat) == [951, 952, 953, 954, 955]


def test_unrelated_question_still_returns_no_basis_without_llm() -> None:
    items = [material(951, summary="项目预算与排期"), material(952, summary="客户合同评审")]
    chat = FakeChat(answer_json())
    service = build_service(
        items,
        chat,
        FakeEmbedder({"量子纠缠退相干": [1.0, 0.0]}, default=[0.0, 1.0]),  # 与材料 cosine 全 0
    )

    payload = service.ask(user_id=USER, question="量子纠缠退相干")

    assert payload["answer"] == NO_BASIS_ANSWER
    assert payload["sources"] == []
    assert payload["stats"]["llm_calls"] == 0
    assert chat.calls == []  # 无关问题不调模型（成本保证）


def test_embedding_text_never_contains_transcript() -> None:
    items = [material(951, title="周会", summary="项目预算"), material(952, summary="项目排期")]
    items[0]["transcript"] = "绝不能进向量的全文"
    chat = FakeChat(answer_json([{"task_id": 951, "quote": "项目预算"}]))
    embedder = FakeEmbedder({}, default=[1.0, 0.0])
    service = build_service(items, chat, embedder)

    service.ask(user_id=USER, question="项目预算")

    sent = "\n".join(embedder.calls[0])
    assert "绝不能进向量的全文" not in sent
    assert "transcript" not in sent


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
    assert calls == [["a", "b"], ["c"]]  # 缓存命中不再推理
    assert embedder.cache_hit_count == 1
    assert embedder.cache_size == 3


def test_local_embed_cache_is_lru_bounded(tmp_path, monkeypatch) -> None:
    embedder = LocalEmbedder(model_dir=tmp_path, cache_max=2)
    calls: list[list[str]] = []
    _stub_encoder(embedder, calls, monkeypatch)

    embedder.embed(["a", "b"])
    embedder.embed(["c"])  # 淘汰最旧的 a
    assert embedder.cache_size == 2
    embedder.embed(["a"])  # 已淘汰 → 重新推理

    assert calls == [["a", "b"], ["c"], ["a"]]


def test_local_embed_missing_model_returns_none_without_raising(tmp_path) -> None:
    embedder = LocalEmbedder(model_dir=tmp_path)

    assert embedder.available is False
    assert embedder.embed(["x"]) is None
    assert embedder.embed(["y"]) is None  # 失败只记一次，也不抛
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

    # 让 pytest 的错误信息直接指向「模型缺失」以外的原因
    vectors = embedder.embed(["发货慢", "交付延迟", "投诉发货太慢", "今天天气不错，午餐吃什么"])
    assert vectors is not None
    assert len(vectors) == 4
    assert len(vectors[0]) == 512  # bge-small-zh-v1.5 hidden size
    for vector in vectors:
        assert abs(sum(value * value for value in vector) - 1.0) < 1e-5  # L2 归一化

    related = _cosine(vectors[0], vectors[1])
    paraphrase = _cosine(vectors[0], vectors[2])
    unrelated = _cosine(vectors[0], vectors[3])
    assert related >= MIN_SEMANTIC_SIMILARITY  # 「发货慢」≈「交付延迟」
    assert paraphrase >= related  # 同义改写更接近
    assert unrelated < MIN_SEMANTIC_SIMILARITY  # 无关句被闸门挡住


def test_real_model_finds_semantic_material_that_bm25_misses() -> None:
    items = [
        material(951, title="周会", summary="客户反馈交付延迟，需给出补偿方案"),
        material(952, title="午餐", summary="午餐订餐与天气"),
    ]
    question = "发货慢"

    # 纯 BM25：没有任何字面重叠 → 直接「没有依据」，链路根本走不到向量
    baseline_chat = FakeChat(answer_json())
    baseline = build_service(items, baseline_chat, None).ask(user_id=USER, question=question)
    assert baseline["answer"] == NO_BASIS_ANSWER
    assert baseline_chat.calls == []

    chat = FakeChat(answer_json([{"task_id": 951, "quote": "交付延迟"}]))
    embedder = _real_embedder()
    payload = build_service(items, chat, embedder).ask(user_id=USER, question=question)

    assert payload["stats"]["embedding_used"] is True
    assert payload["sources"] == [{"task_id": 951, "quote": "交付延迟"}]
    assert selected_ids(chat) == [951]  # 语义召回补上了 BM25 的漏检
