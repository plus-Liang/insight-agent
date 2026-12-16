"""P3b 知识库问答服务：全量 DONE 材料 BM25（+P3b3 本地向量混合）→ rerank → top 5 → 只依据这 5 条回答。

数据流（写死）：

1. 拉 A 的 ``GET /api/v1/internal/agent/materials/recent?limit=50``（当前用户、DONE、未删）；
2. 用现有 :class:`app.retrieval.index.MaterialIndex`（BM25）给这 50 条打分；
   P3b3 再叠加本地 embedding：``score = 0.5*归一化 BM25 + 0.5*cosine``，取 top 20 候选
   （:func:`app.knowledge.hybrid.hybrid_rank`；模型不可用时**完全回退** BM25 top 20，
   行为与 P3b2 一致）；无材料/无任何候选 → **不调模型**，直接回固定文案「知识库里没有找到直接依据」；
3. P3b2：候选 **多于 5 条**时用现有 LLM 做一次 rerank（问题 + 每条 ≤300 字结构化摘要），
   模型输出候选内 top5 的 ``task_id`` 顺序；非法 id / 重复由解析层过滤、不足 5 条用候选顺序
   补齐、非法 JSON / 超时 / 失败整段回退候选 top5。候选 ≤5 条时顺序不影响最终 top5，
   跳过 rerank 省一次模型调用（``stats.rerank_calls=0``）；
4. 只把最终 top 5 的 summary/keypoints/todos/snippets（+title 标签）拼成上下文，经 A 的
   ``/api/v1/internal/agent/chat`` 调用模型；``sources`` 只含 ``task_id/quote``，
   **不读 transcript、不返回全文**；
5. 同用户同问题在**进程内**做幂等缓存（LRU ≤256 条，键含用户 + 问题指纹 + 口径版本），
   第二次不再调模型、也不重复计 rerank（``stats.cached=true``）；缓存只在内存里，不落库、
   不碰 session 表。``stats`` 另有 ``embedding_used`` / ``embedding_cached``（向量是否参与、
   本次命中进程内向量缓存的文本条数）。

边界：不写回、不调 candidates/todos、不建 session、不占会话并发闸；向量只在进程内参与排序，
不建向量库、不持久化、不读 transcript。
"""

from __future__ import annotations

import os

import hashlib
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from typing import Any, Callable

from app.a_client import (
    AAuthError,
    AByokUnavailableError,
    AClientError,
    AModelUnavailableError,
    AQuotaError,
    ATaskNotFoundError,
    ATimeoutError,
    AInternalClient,
)
from app.config import ConfigError, get_settings, require_a_base_url, require_internal_token
from app.knowledge.answer import KnowledgeAnswerError, parse_knowledge_answer
from app.knowledge.context import build_knowledge_context
from app.knowledge.hybrid import hybrid_rank
from app.knowledge.local_embed import LocalEmbedder
from app.knowledge.prompts import build_knowledge_messages
from app.knowledge.rerank import (
    MAX_CANDIDATES,
    RERANK_TOP_K,
    RerankError,
    build_rerank_messages,
    parse_rerank_ids,
)
from app.log import get_logger
from app.orchestrator.session_contract import (
    CODE_BYOK_UNAVAILABLE,
    CODE_DISABLED,
    CODE_INVALID_PARAM,
    CODE_MODEL_UNAVAILABLE,
    CODE_QUOTA,
    CODE_UNAVAILABLE,
    MAX_QUESTION_CHARS,
    MESSAGE_BYOK_UNAVAILABLE,
    MESSAGE_DISABLED,
    MESSAGE_INVALID_PARAM,
    MESSAGE_MODEL_UNAVAILABLE,
    MESSAGE_QUOTA,
    MESSAGE_UNAVAILABLE,
    SessionApiError,
)
from app.retrieval import MaterialsClient
from app.retrieval.index import MaterialIndex

logger = get_logger("knowledge")

#: 一次知识库问答最多拉取的材料条数（卡面：最近 50 条）。
FETCH_LIMIT = 50
#: BM25 取前 20 条作为 rerank 候选（P3b2）。
CANDIDATE_LIMIT = MAX_CANDIDATES
#: 最终参与作答的 top 5。
TOP_K = RERANK_TOP_K
#: 候选不超过 5 条时顺序不影响最终 top5，跳过 rerank（省一次模型调用）。
RERANK_MIN_CANDIDATES = TOP_K + 1
#: 缓存键带版本：提示词/口径升级后旧答案自动失效（不需要迁移脚本）。
#: P3b2 加入 rerank，结果口径变了，版本一起升到 knowledge-v2。
#: P3b3 加入本地向量混合排序，候选顺序可能变化 → 升到 knowledge-v3。
CACHE_VERSION = "knowledge-v4"

NO_MATERIAL_ANSWER = "知识库里没有找到直接依据：还没有已完成的材料。"
NO_BASIS_ANSWER = (
    "知识库里没有找到直接依据。可以换个问法，或者先积累更多已完成的材料再问。"
)

CODE_AGENT_TIMEOUT = "AGENT_TIMEOUT"
CODE_BAD_RESPONSE = "AGENT_BAD_RESPONSE"
MESSAGE_BAD_RESPONSE = "知识库回答异常，请稍后重试"


@dataclass(frozen=True)
class _RerankOutcome:
    """一次 rerank 的成本与生效情况（0 次调用时全为默认值）。"""

    calls: int = 0
    applied: bool = False
    tokens: int = 0


class KnowledgeService:
    """知识库问答；材料/对话客户端由工厂注入（测试用假客户端，不启网络）。"""

    #: 进程内幂等缓存上限（超过后按最旧淘汰；只在内存，不落库）。
    CACHE_MAX = 256

    def __init__(
        self,
        *,
        materials_factory: Callable[[], Any],
        chat_factory: Callable[[], Any],
        embedder: Any | None = None,
        cache_max: int = CACHE_MAX,
    ) -> None:
        self._materials_factory = materials_factory
        self._chat_factory = chat_factory
        #: P3b3 本地 embedding；None（或模型不可用）时完全回退纯 BM25。
        self._embedder = embedder
        self._cache: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        self._cache_lock = Lock()
        self._cache_max = max(1, int(cache_max))

    # ---------------- public ----------------

    def ask(self, *, user_id: int, question: Any) -> dict[str, Any]:
        """返回 ``{answer, sources, stats}``；输入/上游错误一律映射成固定 ``{code,message}``。"""
        text = self._normalize_question(question)
        user = str(user_id)

        cache_key = self._cache_key(text)
        cached = self._cache_get(user, cache_key)
        if cached is not None:
            stats = dict(cached.get("stats") or {})
            stats["cached"] = True
            logger.info(
                "knowledge_answer_cached",
                extra={"user_id": user_id, "sources": len(cached.get("sources") or [])},
            )
            return {
                "answer": str(cached.get("answer") or ""),
                "sources": list(cached.get("sources") or []),
                "stats": stats,
            }

        items = self._fetch_recent(user_id)
        if not items:
            return self._plain(NO_MATERIAL_ANSWER, materials=0)

        # BM25 给全池打分；P3b3 向量混合后取 top20（模型不可用时 hybrid_rank 原样回退 BM25 顺序）。
        hits = MaterialIndex().build(items).search(text, limit=max(len(items), CANDIDATE_LIMIT))
        hybrid = hybrid_rank(
            question=text, items=items, hits=hits, embedder=self._embedder
        )
        candidates = hybrid.candidates[:CANDIDATE_LIMIT]
        if not candidates:
            logger.info(
                "knowledge_no_hit",
                extra={
                    "user_id": user_id,
                    "materials": len(items),
                    "embedding_used": hybrid.embedding_used,
                },
            )
            return self._plain(
                NO_BASIS_ANSWER,
                materials=len(items),
                embedding_used=hybrid.embedding_used,
                embedding_cached=hybrid.embedding_cached,
            )

        skip_rerank = hybrid.embedding_used and os.environ.get("KNOWLEDGE_SKIP_RERANK_WITH_EMBEDDING", "0") == "1"
        selected, rerank = self._select(user_id, text, candidates, skip_rerank=skip_rerank)

        context = build_knowledge_context(selected, text)
        response = self._chat(user_id, selected[0]["task_id"], build_knowledge_messages(context))
        try:
            answer, sources = parse_knowledge_answer(
                response.content, {int(item["task_id"]) for item in selected}
            )
        except KnowledgeAnswerError:
            logger.warning(
                "knowledge_answer_invalid",
                extra={"user_id": user_id, "materials": len(selected)},
            )
            raise SessionApiError(502, CODE_BAD_RESPONSE, MESSAGE_BAD_RESPONSE) from None

        payload = {
            "answer": answer,
            "sources": sources,
            "stats": {
                "materials": len(items),
                "matched": len(selected),
                "cited": len(sources),
                "llm_calls": 1 + rerank.calls,
                "rerank_calls": rerank.calls,
                "rerank_applied": rerank.applied,
                "embedding_used": hybrid.embedding_used,
                "embedding_cached": hybrid.embedding_cached,
                "total_tokens": max(0, int(response.total_tokens)) + rerank.tokens,
                "cached": False,
            },
        }
        self._cache_put(user, cache_key, payload)
        logger.info(
            "knowledge_answer_done",
            extra={
                "user_id": user_id,
                "materials": len(items),
                "matched": len(selected),
                "sources": len(sources),
                "rerank_calls": rerank.calls,
                "rerank_applied": rerank.applied,
                "embedding_used": hybrid.embedding_used,
                "embedding_cached": hybrid.embedding_cached,
                "total_tokens": payload["stats"]["total_tokens"],
            },
        )
        return payload

    # ---------------- internals ----------------

    def _select(
        self, user_id: int, question: str, candidates: list[dict[str, Any]], *, skip_rerank: bool = False
    ) -> tuple[list[dict[str, Any]], _RerankOutcome]:
        """BM25 候选 → 最终 top5：rerank 最多一次，任何失败都回退 BM25 顺序。"""
        base = candidates[:TOP_K]
        if skip_rerank or len(candidates) < RERANK_MIN_CANDIDATES:
            return base, _RerankOutcome()

        candidate_ids = [int(item["task_id"]) for item in candidates]
        by_id = {int(item["task_id"]): item for item in candidates}
        tokens = 0
        try:
            response = self._chat(
                user_id,
                candidate_ids[0],
                build_rerank_messages(question, candidates),
            )
            tokens = max(0, int(response.total_tokens))
            ranked = parse_rerank_ids(response.content, set(candidate_ids), limit=TOP_K)
        except (RerankError, SessionApiError) as exc:
            # 输出非法 / 超时 / 额度等：如实回退 BM25 top5，不把 rerank 失败暴露给提问者。
            logger.warning(
                "knowledge_rerank_fallback",
                extra={
                    "user_id": user_id,
                    "candidates": len(candidates),
                    "reason": type(exc).__name__,
                },
            )
            return base, _RerankOutcome(calls=1, applied=False, tokens=tokens)

        # 不足 5 条按 BM25 候选顺序补齐（解析层已保证 only-candidate / 去重 / ≤5）。
        ordered = ranked + [tid for tid in candidate_ids if tid not in ranked]
        selected = [by_id[tid] for tid in ordered[:TOP_K]]
        logger.info(
            "knowledge_rerank_done",
            extra={
                "user_id": user_id,
                "candidates": len(candidates),
                "kept": len(selected),
            },
        )
        return selected, _RerankOutcome(calls=1, applied=True, tokens=tokens)

    @staticmethod
    def _normalize_question(question: Any) -> str:
        text = question.strip() if isinstance(question, str) else ""
        if not text or len(text) > MAX_QUESTION_CHARS:
            raise SessionApiError(400, CODE_INVALID_PARAM, MESSAGE_INVALID_PARAM)
        return text

    @staticmethod
    def _cache_key(question: str) -> str:
        return hashlib.sha256(f"{CACHE_VERSION}\n{question}".encode("utf-8")).hexdigest()

    def _cache_get(self, user: str, key: str) -> dict[str, Any] | None:
        with self._cache_lock:
            cached = self._cache.get((user, key))
            if cached is not None:
                self._cache.move_to_end((user, key))
            return dict(cached) if cached is not None else None

    def _cache_put(self, user: str, key: str, payload: dict[str, Any]) -> None:
        with self._cache_lock:
            self._cache[(user, key)] = dict(payload)
            self._cache.move_to_end((user, key))
            while len(self._cache) > self._cache_max:
                self._cache.popitem(last=False)

    @staticmethod
    def _plain(
        answer: str,
        *,
        materials: int,
        embedding_used: bool = False,
        embedding_cached: int = 0,
    ) -> dict[str, Any]:
        """无材料/无命中：如实说没有依据，不调模型、不编 sources。"""
        return {
            "answer": answer,
            "sources": [],
            "stats": {
                "materials": materials,
                "matched": 0,
                "cited": 0,
                "llm_calls": 0,
                "rerank_calls": 0,
                "rerank_applied": False,
                "embedding_used": bool(embedding_used),
                "embedding_cached": max(0, int(embedding_cached)),
                "total_tokens": 0,
                "cached": False,
            },
        }

    def _fetch_recent(self, user_id: int) -> list[dict[str, Any]]:
        try:
            with self._materials_factory() as client:
                items = client.get_recent(user_id=user_id, limit=FETCH_LIMIT)
        except ConfigError:
            raise SessionApiError(503, CODE_DISABLED, MESSAGE_DISABLED) from None
        except ATimeoutError:
            raise SessionApiError(504, CODE_AGENT_TIMEOUT, "知识库检索超时，请稍后重试") from None
        except AAuthError:
            raise SessionApiError(503, CODE_UNAVAILABLE, MESSAGE_UNAVAILABLE) from None
        except AClientError:
            raise SessionApiError(503, CODE_UNAVAILABLE, MESSAGE_UNAVAILABLE) from None
        if not isinstance(items, (list, tuple)):
            return []
        return [item for item in items if isinstance(item, dict)]

    def _chat(self, user_id: int, task_id: Any, messages: list[dict[str, str]]) -> Any:
        try:
            with self._chat_factory() as client:
                return client.chat(user_id=user_id, task_id=task_id, messages=messages)
        except SessionApiError:
            raise
        except ConfigError:
            raise SessionApiError(503, CODE_DISABLED, MESSAGE_DISABLED) from None
        except AQuotaError:
            raise SessionApiError(429, CODE_QUOTA, MESSAGE_QUOTA) from None
        except AModelUnavailableError:
            raise SessionApiError(503, CODE_MODEL_UNAVAILABLE, MESSAGE_MODEL_UNAVAILABLE) from None
        except AByokUnavailableError:
            raise SessionApiError(503, CODE_BYOK_UNAVAILABLE, MESSAGE_BYOK_UNAVAILABLE) from None
        except ATaskNotFoundError:
            # 检索与作答之间材料被删：不猜测，按上游异常快速失败
            raise SessionApiError(502, CODE_BAD_RESPONSE, MESSAGE_BAD_RESPONSE) from None
        except ATimeoutError:
            raise SessionApiError(504, CODE_AGENT_TIMEOUT, "知识库回答超时，请稍后重试") from None
        except AClientError:
            raise SessionApiError(503, CODE_UNAVAILABLE, MESSAGE_UNAVAILABLE) from None


# ---------------------------------------------------------------- 默认装配


def build_default_knowledge_service() -> KnowledgeService:
    """生产装配：每次提问现建 A 客户端（用完即关）；幂等缓存留在进程内。"""
    settings = get_settings()

    def materials_factory() -> Any:
        return MaterialsClient(require_a_base_url(settings), require_internal_token(settings))

    def chat_factory() -> Any:
        return AInternalClient(require_a_base_url(settings), require_internal_token(settings))

    embedder = LocalEmbedder()
    # 启动预热模型；目录缺失/加载失败时 prewarm 返回 False，知识库仍回退纯 BM25。
    embedder.prewarm()
    return KnowledgeService(
        materials_factory=materials_factory,
        chat_factory=chat_factory,
        embedder=embedder,
    )


__all__ = [
    "CANDIDATE_LIMIT",
    "FETCH_LIMIT",
    "KnowledgeService",
    "NO_BASIS_ANSWER",
    "NO_MATERIAL_ANSWER",
    "RERANK_MIN_CANDIDATES",
    "TOP_K",
    "build_default_knowledge_service",
]