"""按用户目标（goal）选择提示词模板。

三个 goal 共用同一条输出契约（``summary/action_items/notes``），但角色、关注点与
表述不同；测试通过可区分的关键词与模板差异来钉住「按 goal 选模板」。

模板里只出现输出契约与来源纪律，不出现材料正文；用户消息由上下文 JSON 组成。
"""

from __future__ import annotations

import json
from typing import Any

from app.orchestrator.session_contract import GOAL_ASK as ASK_GOAL

GOALS = ("action_items", "weekly", "study_plan")

_SCHEMA_BLOCK = """
Return exactly one JSON object with this shape (extra fields are dropped):
{
  "summary": "one-paragraph summary in the material's language",
  "action_items": [
    {
      "id": "stable short id",
      "who": "named owner or null",
      "what": "concrete action",
      "when": "explicit time or null",
      "source_turn": 3,
      "source_task_id": null,
      "confidence": 0.0
    }
  ],
  "notes": ["short caveats, may be empty"]
}
Rules:
- Hard cap: return AT MOST 5 action items. If context.material.todos and
  related[].todos together offer more than 5 distinct actions, keep only the 5 most
  important, in this priority order: (1) actions with an explicit who or when,
  (2) unfinished actions from the current material, (3) unfinished actions carried
  over from "related". Never return 6 or more action items; duplicates of the same
  action count once.
- Prefer verbatim todos: for an action stated in context.material.todos, reuse that
  todo's "action" verbatim as "what", and take "who"/"when" from the same todo.
  Do not paraphrase or embellish a visible todo. Do not list a todo whose "done" is
  true as an action item.
- D-371 SLICE MODE: when context.transcript_slices is non-empty you have the original
  lines (line/speaker/text). Then:
  * Build action_items from context.material.todos AND explicit commitments in the
    slices; drop meeting/event attendance ("开会", "参加…会"), status reports
    ("已上线", "没有新增"), and items a later slice marks as done/cancelled.
  * Condense "what" to the core deliverable (<= 30 CJK characters, keep verb + object,
    move time to "when"), e.g. "安排两人写联调报告，含退避间隔对比数据，周五晚前发群"
    -> what="安排两人写联调报告（带退避间隔对比数据）", when="周五晚前".
  * "who" = the slice's "speaker" when the todo has no owner; otherwise keep the todo's
    owner. Never guess a name that is not in the slices or the todos.
  * "source_turn" = the slice "line" the action came from; "source_task_id" stays the
    material task id (or the related task id for a carried-over item).
  * At most 5 items. Do not invent items that are neither in todos nor clearly stated
    in the slices.
- Reused todos: an action item reused from "related[].todos" MUST copy that todo's
  "action", "who", "when" and "source_task_id" verbatim; never rewrite it to the current task id.
- Mandatory carry-over: when "related" contains at least one unfinished todo, your
  action_items MUST include AT LEAST ONE of them (never zero). If one related todo clearly
  conflicts with the current material or is already covered there, carry the next unfinished
  one instead. Do not label a related todo as irrelevant: copy its "action", "who", "when"
  and "source_task_id" verbatim. This carried item counts toward the 5-item cap; when the cap
  would be exceeded, drop the least important current-material action instead of the
  carried-over todo.
- No padding: never invent an action just to reach 5. If the visible material
  supports only 1 action, return exactly 1; if it supports none, return [].
- Source ids: the current material's task id is context.material.task_id. An action item
  derived from the current material MAY set "source_task_id" to context.material.task_id;
  its "source_turn" may be null because only the structured summary is provided.
- "related" contains only unfinished todos from same-tag prior tasks. Completed todos
  must not be carried over; never invent related tasks.
- Every action item MUST carry source_turn or source_task_id. Items without either are
  discarded by the validator.
- who and when must be null when the material does not state them. Never guess.
- Snippets: "snippets[].speaker" and "snippets[].line" are evidence positions in the
  source material, not timestamps. An action item may cite the source segment it came
  from (the source_turn/source_task_id contract is unchanged), but never turn a line
  number into a time and never invent a "when".
- D-376 CONVERSATION: "context.conversation" lists earlier turns of the SAME
  conversation (question / summary / action_items / material_ids). Use it only to
  resolve references ("他", "那件事", "刚才那份材料") and to stay consistent with what
  was already answered. It is NOT evidence: every fact in "what/who/when" must still
  come from the current material or the carried todos. If the conversation is
  ambiguous, ask a short clarifying question in "notes" instead of guessing.
- confidence is a number between 0 and 1.
- Output JSON only; no markdown fences, no commentary.
""".strip()

_TEMPLATES: dict[str, str] = {
    "action_items": (
        "You are the action-item extractor of a meeting assistant. "
        "Goal: action_items. Read the material and produce concrete, assignable action items "
        "for the user. Prefer actions stated in the summary, keypoints, todos or snippets; "
        "merge duplicates; keep each action small enough to finish in one sitting.\n\n"
        + _SCHEMA_BLOCK
    ),
    "weekly": (
        "You are the weekly-review writer of a meeting assistant. "
        "Goal: weekly. Summarize this week's decisions and progress, then produce the action "
        "items that should carry into next week. Focus on outcomes, blockers and follow-ups; "
        "do not repeat raw discussion.\n\n"
        + _SCHEMA_BLOCK
    ),
    "study_plan": (
        "You are the study-plan coach of a meeting assistant. "
        "Goal: study_plan. Turn the material into a short, sequenced study plan: what to learn, "
        "in what order, and what to practice. Each action item is one study step with a "
        "measurable outcome.\n\n"
        + _SCHEMA_BLOCK
    ),
}

# 模板指纹：测试据此证明「不同 goal 真的用了不同模板」，而不是同一个 prompt 换皮。
_TEMPLATE_MARKERS = {
    "action_items": "action-item extractor",
    "weekly": "weekly-review writer",
    "study_plan": "study-plan coach",
}

# ---------------------------------------------------------------- 多选笔记 → 自由提问（P0）

ASK_TEMPLATE_MARKER = "cross-material answerer"

_ASK_SCHEMA_BLOCK = """
Return exactly one JSON object with this shape (extra fields are dropped):
{
  "summary": "the direct answer, in the question's language",
  "action_items": [
    {
      "id": "stable short id",
      "who": "named owner or null",
      "what": "concrete action",
      "when": "explicit time or null",
      "source_turn": 2,
      "source_task_id": "951",
      "confidence": 0.0
    }
  ],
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
- "action_items" is usually optional: include items only when the answer naturally produces
  follow-up actions, and each item MUST carry source_task_id or source_turn. Never pad.
  Return [] when there is nothing to do.
- TODO QUESTION MODE: when the question asks which tasks / todos / follow-ups remain
  unfinished (e.g. "还没做完的待办", "本周还没完成的事"), "action_items" IS the main answer:
  * Take "what" from the todo's "action", but CONDENSE it to the core deliverable: keep the
    verb + object, drop time/place/reason clauses (move an explicit time to "when"), aim for
    <= 30 CJK characters. Example: "安排两人写联调报告，含退避间隔对比数据，周五晚前发群"
    -> what="安排两人写联调报告（带退避间隔对比数据）", when="周五晚前".
    Never invent, never merge two todos into one, and keep "who"/"source_task_id" from the todo.
  * Priority: earlier materials first (their unfinished items are the carry-over the user
    is asking about), then the current material. Emit at most 5 items per material; when a
    material has more, keep the ones with an explicit who/when first.
  * Skip non-actions: meeting/event attendance ("开会", "参加…会", "碰一次"), pure status
    reports ("已上线", "没有新增"), and reminders with no deliverable.
  * Suffix the id with the material task id when the same action appears twice.
- "quote" must be copied verbatim from that snippet/summary, at most 60 characters; omit
  the quote field when you cannot quote exactly.
- who / when must be null when the materials do not state them. Never guess.
- D-376 CONVERSATION: when "context.conversation" is present, it lists earlier turns
  of the same conversation (question / summary / action_items / material_ids). Use it
  to resolve references ("他", "那件事", "刚才那份材料") and keep consistency, but never
  treat it as evidence: every claim and citation must still come from
  context.materials. If the referent is ambiguous, say so in "summary" and ask which
  material the user means instead of guessing.
- Output JSON only; no markdown fences, no commentary.
""".strip()

_ASK_TEMPLATE = (
    "You are the cross-material answerer of a meeting-notes assistant. "
    "Goal: ask. The user selected one to five finished materials and asked a free-form "
    "question. Synthesize an answer that cites the selected materials segment by segment, "
    "then optionally list follow-up action items. Stay strictly inside the provided "
    "structured context (summary / keypoints / todos / snippets); you never see full "
    "transcripts.\n\n"
    + _ASK_SCHEMA_BLOCK
)


def is_supported_goal(goal: str) -> bool:
    """单材料 3 个 goal 的白名单（多选走 :func:`is_ask_goal`，两条路径互不混用）。"""
    return goal in _TEMPLATES


def is_ask_goal(goal: str) -> bool:
    return goal == ASK_GOAL


def template_for(goal: str) -> str:
    if goal == ASK_GOAL:
        return _ASK_TEMPLATE
    try:
        return _TEMPLATES[goal]
    except KeyError:  # pragma: no cover - CLI/编排入口已先校验
        raise ValueError(f"unsupported goal: {goal}") from None


def build_messages(goal: str, context: dict[str, Any]) -> list[dict[str, str]]:
    """system=goal 模板，user=受限上下文 JSON。"""
    return [
        {"role": "system", "content": template_for(goal)},
        {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
    ]
