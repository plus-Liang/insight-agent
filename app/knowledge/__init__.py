"""P3b 知识库问答（BM25 候选 + LLM rerank + 只依据 top5 回答）。

对外入口只有 :class:`app.knowledge.service.KnowledgeService`：
拉取 A 的最近 50 条 DONE 材料 → 现有 ``MaterialIndex`` BM25 取 top 20 候选 →
（候选 >5 时）LLM rerank 成 top 5 → A 的内部 LLM 代理只依据这 5 条的
summary/keypoints/todos/snippets 作答 → 返回 ``{answer, sources, stats}``。
"""

from __future__ import annotations

from app.knowledge.answer import KnowledgeAnswerError, parse_knowledge_answer
from app.knowledge.service import KnowledgeService, build_default_knowledge_service

__all__ = [
    "KnowledgeAnswerError",
    "KnowledgeService",
    "build_default_knowledge_service",
    "parse_knowledge_answer",
]