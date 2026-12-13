"""P6-C1 检索层：BM25 内存索引 + A 材料客户端（不接 orchestrator）。"""

from __future__ import annotations

from app.retrieval.index import DEFAULT_LIMIT, MaterialIndex, SearchHit
from app.retrieval.materials import MaterialsClient
from app.retrieval.tokenize import tokenize

__all__ = [
    "DEFAULT_LIMIT",
    "MaterialIndex",
    "MaterialsClient",
    "SearchHit",
    "tokenize",
]