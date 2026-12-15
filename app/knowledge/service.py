"""P3b 知识库问答服务：全量 DONE 材料 BM25 → top 5 → 只依据这 5 条回答。

数据流（写死）：

1. 拉 A 的 ``GET /api/v1/internal/agent/materials/recent?limit=50``（当前用户、DONE、未删）；
2. 用现有 :class:`app.retrieval.index.MaterialIndex`（BM25）取 top 5；无材料/无命中 →
   **不调模型**，直接回固定文案「知识库里没有找到直接依据」；
3. 只把 top 5 的 summary/keypoints/todos/snippets（+title 标签）拼成上下文，经 A 的
   ``/api/v1/internal/agent/chat`` 调用模型；``sources`` 只含 ``task_id/quote``，
   **不读 transcript、不返回全文**；
4. 同用户同问题在**进程内**做幂等缓存（LRU ≤256 条，键含用户 + 问题指纹 + 口径版本），
   第二次不再调模型（``stats.cached=true``）；缓存只在内存里，不落库、不碰 session 表。

边界：不写回、不调 candidates/todos、不建 session、不占会话并发闸。
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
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
from app.knowledge.prompts import build_knowledge_messages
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
#: BM25 取前 5 条参与作答。
TOP_K = 5
#: 缓存键带版本：提示词/口径升级后旧答案自动失效（不需要迁移脚本）。
CACHE_VERSION = "knowledge-v1"

NO_MATERIAL_ANSWER = "知识库里没有找到直接依据：还没有已完成的材料。"
NO_BASIS_ANSWER = (
    "知识库里没有找到直接依据。可以换个问法，或者先积累更多已完成的材料再问。"
)

CODE_AGENT_TIMEOUT = "AGENT_TIMEOUT"
CODE_BAD_RESPONSE = "AGENT_BAD_RESPONSE"
MESSAGE_BAD_RESPONSE = "知识库回答异常，请稍后重试"


class KnowledgeService:
    """知识库问答；材料/对话客户端由工厂注入（测试用假客户端，不启网络）。"""

    #: 进程内幂等缓存上限（超过后按最旧淘汰；只在内存，不落库）。
    CACHE_MAX = 256

    def __init__(
        self,
        *,
        materials_factory: Callable[[], Any],
        chat_factory: Callable[[], Any],
        cache_max: int = CACHE_MAX,
    ) -> None:
        self._materials_factory = materials_factory
        self._chat_factory = chat_factory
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

        hits = MaterialIndex().build(items).search(text, limit=TOP_K)
        by_id = {int(item["task_id"]): item for item in items}
        selected = [by_id[hit.task_id] for hit in hits if hit.task_id in by_id][:TOP_K]
        if not selected:
            logger.info(
                "knowledge_no_hit",
                extra={"user_id": user_id, "materials": len(items)},
            )
            return self._plain(NO_BASIS_ANSWER, materials=len(items))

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
                "llm_calls": 1,
                "total_tokens": max(0, int(response.total_tokens)),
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
                "total_tokens": payload["stats"]["total_tokens"],
            },
        )
        return payload

    # ---------------- internals ----------------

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
    def _plain(answer: str, *, materials: int) -> dict[str, Any]:
        """无材料/无命中：如实说没有依据，不调模型、不编 sources。"""
        return {
            "answer": answer,
            "sources": [],
            "stats": {
                "materials": materials,
                "matched": 0,
                "cited": 0,
                "llm_calls": 0,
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

    return KnowledgeService(
        materials_factory=materials_factory,
        chat_factory=chat_factory,
    )


__all__ = [
    "FETCH_LIMIT",
    "KnowledgeService",
    "NO_BASIS_ANSWER",
    "NO_MATERIAL_ANSWER",
    "TOP_K",
    "build_default_knowledge_service",
]