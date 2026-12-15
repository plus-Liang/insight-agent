"""P3b2 知识库 rerank：BM25 top 20 候选 → 让现有 LLM 排序出最相关 top 5。

不引入向量/embedding（当前 LLM 平台 ``/embeddings`` 返回 404，向量方案另决策）：
rerank 复用 A 的内部 chat 代理，只把**结构化摘要**（title / summary / keypoints，
每条 ≤300 字）交给模型，不读、不拼 transcript。

边界：
- 本模块是纯函数层（拼提示词 + 解析输出），不调模型、不缓存、不写库；
- 模型只回 ``{"task_ids": [...]}``；非法 id / 重复由 :func:`parse_rerank_ids` 过滤，
  不足 5 条、超时、非法 JSON 一律由 service 回退 BM25 top5。
"""

from __future__ import annotations

import json
import re
from typing import Any

#: 模板指纹：测试据此区分 rerank 调用与作答调用（两者走同一个 chat 客户端）。
RERANK_TEMPLATE_MARKER = "knowledge-base reranker"
#: rerank 候选上限（卡面：BM25 top 20）。
MAX_CANDIDATES = 20
#: rerank 输出上限（最终回答仍只依据 top 5）。
RERANK_TOP_K = 5
#: 每条候选摘要总长度上限（卡面：≤300 字）。
DIGEST_CHARS = 300
#: 单条候选里 title 的截断长度（title 只作可读标签）。
TITLE_CHARS = 80
#: 单条 keypoint 的截断长度。
KEYPOINT_CHARS = 120
#: 单条候选最多带几个 keypoint（控制 prompt 体积）。
MAX_KEYPOINTS = 3

_FENCE_START = re.compile(r"^```[A-Za-z0-9_-]*\s*")
_FENCE_END = re.compile(r"\s*```$")

_SCHEMA_BLOCK = """
Return exactly one JSON object with this shape:
{
  "task_ids": [951, 952, 953]
}
Rules:
- Rank the candidate materials that best answer the question, most relevant first.
- Return at most 5 ids.
- Every id MUST be one of context.candidates[].task_id; never invent an id, never repeat an id.
- Judge ONLY from context.candidates[].digest (title / summary / keypoints). Do not use outside
  knowledge and do not assume facts that are not in the digests.
- Prefer materials that directly contain the asked information; drop loosely related ones.
- Output JSON only; no markdown fences, no commentary.
""".strip()

_TEMPLATE = (
    "You are the knowledge-base reranker of a meeting-notes assistant. "
    "The system retrieved candidate materials with BM25; your job is to order the ones that "
    "actually answer the user's question. You see only short structured digests, never full "
    "transcripts.\n\n" + _SCHEMA_BLOCK
)


class RerankError(ValueError):
    """rerank 输出不符合契约；消息只描述结构问题，不含模型正文。"""


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _clip(value: str | None, limit: int) -> str | None:
    return value[:limit] if value is not None else None


def candidate_digest(item: dict[str, Any], limit: int = DIGEST_CHARS) -> str:
    """把一条候选压成 ≤300 字摘要（title / summary / keypoints），不读 transcript。"""
    parts: list[str] = []
    title = _text(item.get("title"))
    if title:
        parts.append(f"title: {_clip(title, TITLE_CHARS)}")
    summary = _text(item.get("summary"))
    if summary:
        parts.append(f"summary: {summary}")
    keypoints: list[str] = []
    raw_keypoints = item.get("keypoints")
    if isinstance(raw_keypoints, (list, tuple)):
        for keypoint in raw_keypoints:
            if not isinstance(keypoint, dict):
                continue
            title_text = _text(keypoint.get("title"))
            detail_text = _text(keypoint.get("detail"))
            line = " / ".join(part for part in (title_text, detail_text) if part)
            if not line:
                continue
            keypoints.append(_clip(line, KEYPOINT_CHARS) or "")
            if len(keypoints) >= MAX_KEYPOINTS:
                break
    if keypoints:
        parts.append("keypoints: " + " | ".join(keypoints))
    digest = "; ".join(parts)
    return _clip(digest, limit) or "(no structured summary)"


def build_rerank_messages(
    question: str, candidates: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """system=rerank 模板，user=受限候选 JSON（question + candidates[{task_id,digest}]）。"""
    payload = {
        "question": (question or "").strip(),
        "top_k": RERANK_TOP_K,
        "candidates": [
            {"task_id": int(item["task_id"]), "digest": candidate_digest(item)}
            for item in candidates
        ],
    }
    return [
        {"role": "system", "content": _TEMPLATE},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


def _strip_fence(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = _FENCE_START.sub("", stripped, count=1)
        stripped = _FENCE_END.sub("", stripped, count=1)
    return stripped.strip()


def _task_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def parse_rerank_ids(
    content: str,
    allowed_task_ids: set[int],
    limit: int = RERANK_TOP_K,
) -> list[int]:
    """解析模型排序；只保留候选内 id、去重保序、最多 ``limit`` 条。

    非法 JSON / 根不是对象或数组 / 无 ``task_ids`` 字段 / 一条可用 id 都没有 → ``RerankError``
    （调用方据此回退 BM25 top5）；合法但不足 ``limit`` 条时正常返回，由调用方补齐。
    """
    if not isinstance(content, str) or not content.strip():
        raise RerankError("rerank output is empty")
    try:
        raw = json.loads(_strip_fence(content))
    except (TypeError, ValueError):
        raise RerankError("rerank output is not valid JSON") from None
    if isinstance(raw, dict):
        values = raw.get("task_ids")
        if values is None:
            values = raw.get("ids")
        if values is None:
            raise RerankError("rerank output must contain a task_ids array")
    elif isinstance(raw, list):
        values = raw
    else:
        raise RerankError("rerank root must be a JSON object or array")
    if not isinstance(values, list):
        raise RerankError("task_ids must be a JSON array")

    allowed = {int(value) for value in allowed_task_ids if int(value) > 0}
    ordered: list[int] = []
    for value in values:
        task_id = _task_id(value)
        if task_id is None or task_id not in allowed or task_id in ordered:
            continue
        ordered.append(task_id)
        if len(ordered) >= limit:
            break
    if not ordered:
        raise RerankError("rerank output contains no usable candidate ids")
    return ordered


__all__ = [
    "DIGEST_CHARS",
    "MAX_CANDIDATES",
    "RERANK_TEMPLATE_MARKER",
    "RERANK_TOP_K",
    "RerankError",
    "build_rerank_messages",
    "candidate_digest",
    "parse_rerank_ids",
]