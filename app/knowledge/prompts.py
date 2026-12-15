"""P3b 知识库提示词：LLM **只**依据检索到的 top 5 结构化材料回答。

与既有 goal 模板分开存放（``app.orchestrator.prompts`` 的单材料/多选模板零改动）：
知识库没有用户勾选的材料，只有 BM25 命中的 5 条结构化摘要，输出契约也更窄
（``answer`` + ``sources[task_id,quote]``，不产出行动项）。
"""

from __future__ import annotations

import json
from typing import Any

#: 模板指纹：测试据此证明知识库真的用了自己的提示词，而不是复用多选模板。
KNOWLEDGE_TEMPLATE_MARKER = "knowledge-base answerer"

_SCHEMA_BLOCK = """
Return exactly one JSON object with this shape (extra fields are dropped):
{
  "answer": "the direct answer, in the question's language",
  "sources": [
    {"task_id": 951, "quote": "short verbatim evidence (optional)"}
  ]
}
Rules:
- Answer ONLY from context.materials (summary / keypoints / todos / snippets). Never use
  outside knowledge, never invent facts, people, dates, numbers or task ids.
- If the materials do not contain a direct basis for the answer, say so plainly in
  "answer" (for example "知识库里没有找到直接依据") and return "sources": [].
- Every "sources[].task_id" MUST be one of context.materials[].task_id; at most one source
  per material; never invent a task id.
- "quote" must be copied verbatim from that material's summary / keypoints / todos /
  snippets, at most 60 characters; omit the quote field when you cannot quote exactly.
- "answer" is one paragraph, at most 4000 characters, no markdown.
- Output JSON only; no markdown fences, no commentary.
""".strip()

_TEMPLATE = (
    "You are the knowledge-base answerer of a meeting-notes assistant. "
    "Goal: knowledge. The user asks a question about their own finished materials; "
    "the system retrieved the most relevant ones with BM25 and shows only their structured "
    "summary / keypoints / todos / snippets (never full transcripts). Answer strictly from "
    "that context and cite the materials you rely on.\n\n"
    + _SCHEMA_BLOCK
)


def build_knowledge_messages(context: dict[str, Any]) -> list[dict[str, str]]:
    """system=知识库模板，user=受限上下文 JSON（question + materials[]）。"""
    return [
        {"role": "system", "content": _TEMPLATE},
        {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
    ]


__all__ = ["KNOWLEDGE_TEMPLATE_MARKER", "build_knowledge_messages"]