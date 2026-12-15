"""P3b 知识库问答（BM25 + P3b3 本地向量混合 → LLM rerank → 只依据 top5 回答）。

对外入口只有 :class:`app.knowledge.service.KnowledgeService`：
拉取 A 的最近 50 条 DONE 材料 → ``MaterialIndex`` BM25 打分 + 本地 embedding cosine
各半混合取 top 20 候选（模型不可用时回退纯 BM25）→ （候选 >5 时）LLM rerank 成 top 5 →
A 的内部 LLM 代理只依据这 5 条的 summary/keypoints/todos/snippets 作答 →
返回 ``{answer, sources, stats}``。

本地向量只用于进程内排序（:mod:`app.knowledge.hybrid`），不建向量库、不持久化、
不读 transcript；模型不可用它降级为 ``None``，绝不抛异常。
"""

from __future__ import annotations

from app.knowledge.answer import KnowledgeAnswerError, parse_knowledge_answer
from app.knowledge.local_embed import LocalEmbedder
from app.knowledge.service import KnowledgeService, build_default_knowledge_service

__all__ = [
    "KnowledgeAnswerError",
    "KnowledgeService",
    "LocalEmbedder",
    "build_default_knowledge_service",
    "parse_knowledge_answer",
]