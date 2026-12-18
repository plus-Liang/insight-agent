"""「问材料（ask）」的唯一提示词模板。

用户选中 1..5 条材料后自由提问：系统只提供结构化摘要/要点/待办/≤3 段片段，
模型必须只用这些上下文作答并逐条引用来源。模板里只出现输出契约与来源纪律，
不出现材料正文；用户消息由上下文 JSON 组成。
"""

from __future__ import annotations

import json
from typing import Any

from app.orchestrator.session_contract import GOAL_ASK as ASK_GOAL

GOALS = ("ask",)

#: 模板指纹：测试据此证明问答真的用了本模板，而不是别的 prompt。
ASK_TEMPLATE_MARKER = "cross-material answerer"

_SCHEMA_BLOCK = """
Return exactly one JSON object with this shape (extra fields are dropped):
{
  "summary": "the direct answer, in the question's language",
  "notes": ["short caveats, may be empty"],
  "sources": [
    {"task_id": 951, "turn": 2, "quote": "short verbatim evidence (optional)"}
  ]
}
Rules:
- Answer ONLY from context.materials. Never use outside knowledge, never invent facts,
  people, dates or numbers. If the materials do not contain the answer, say so plainly in
  "summary" and return "sources": [].
- "summary" is the whole answer (one paragraph, <= 400 CJK characters, no markdown).
  When the question asks to compare, explicitly name the materials (for example
  "材料 951 与材料 952") and give both commonalities and differences.
- Sources: every "task_id" MUST be one of context.materials[].task_id; "turn" MUST be one
  of that material's snippets[].index, or null when the claim comes from its summary /
  keypoints / todos rather than a specific snippet. Never invent a task id or a turn.
- Cite the material evidence each claim relies on: compare answers normally cite every
  material that contributes to the comparison.
- "notes" is for short caveats only (ambiguity, missing evidence); it is not part of the
  answer. Return [] when there is nothing to note.
- Snippets: "snippets[].speaker" and "snippets[].line" are evidence positions in the
  source material, not timestamps. Never turn a line number into a time and never invent
  a "when".
- "quote" must be copied verbatim from that snippet/summary, at most 60 characters; omit
  the quote field when you cannot quote exactly.
- who / when must be null when the materials do not state them. Never guess.
- D-404 TIME WINDOW: when "context.time_window" is present (for example "上个月"),
  the materials have ALREADY been filtered to that period. Answer from them directly;
  never say "the materials contain no record of that period" — the period condition is
  satisfied by construction. If the materials simply do not cover the asked detail,
  say what they do say, and only then note the detail is missing.
- D-376 CONVERSATION: when "context.conversation" is present, it lists earlier turns
  of the same conversation (question / summary / material_ids). Use it
  to resolve references ("他", "那件事", "刚才那份材料") and keep consistency, but never
  treat it as evidence: every claim and citation must still come from
  context.materials. If the referent is ambiguous, say so in "summary" and ask which
  material the user means instead of guessing.
- Output JSON only; no markdown fences, no commentary.
""".strip()

_ASK_TEMPLATE = (
    "You are the cross-material answerer of a meeting-notes assistant. "
    "Goal: ask. The user selected one to five finished materials and asked a free-form "
    "question. Synthesize an answer that cites the selected materials segment by segment. "
    "Stay strictly inside the provided structured context (summary / keypoints / "
    "snippets); you never see full transcripts.\n\n"
    + _SCHEMA_BLOCK
)

_TEMPLATES: dict[str, str] = {ASK_GOAL: _ASK_TEMPLATE}


def is_supported_goal(goal: str) -> bool:
    """唯一支持的用途是「问材料（ask）」。"""
    return goal in _TEMPLATES


def is_ask_goal(goal: str) -> bool:
    return goal == ASK_GOAL


def template_for(goal: str) -> str:
    try:
        return _TEMPLATES[goal]
    except KeyError:  # pragma: no cover - CLI/编排入口已先校验
        raise ValueError(f"unsupported goal: {goal}") from None


def build_messages(goal: str, context: dict[str, Any]) -> list[dict[str, str]]:
    """system=ask 模板，user=受限上下文 JSON。"""
    return [
        {"role": "system", "content": template_for(goal)},
        {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
    ]
