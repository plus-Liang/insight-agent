"""按用户目标（goal）选择提示词模板。

三个 goal 共用同一条输出契约（``summary/action_items/notes``），但角色、关注点与
表述不同；测试通过可区分的关键词与模板差异来钉住「按 goal 选模板」。

模板里只出现输出契约与来源纪律，不出现材料正文；用户消息由上下文 JSON 组成。
"""

from __future__ import annotations

import json
from typing import Any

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
- Hard cap: return AT MOST 5 action items. The cap counts current-material actions and
  carried-over related todos together. If the current material and related[].todos
  together offer more than 5 distinct actions, keep only the 5 most important, in this
  priority order: (1) actions with an explicit who or when, (2) unfinished actions from
  the current material, (3) unfinished actions carried over from "related".
  Never return 6 or more action items; duplicates of the same action count once.
- Keypoints and snippets first: for the current material, prefer distilling actions from
  context.material.keypoints ("title"/"detail") and context.snippets. Write "what" as a
  concise imperative phrase of at most 30 characters; never copy a long discussion
  sentence as "what".
- Todos are a fallback: use context.material.todos only when keypoints and snippets do not
  already state the action. If a todo's "action" reads like a conversational sentence,
  starts with a speaker prefix such as "李四：" (a name followed by a colon), or is
  longer than 40 characters, clean it into a short imperative phrase first, or skip it;
  never reuse the whole sentence as "what". Do not list a todo whose "done" is true as an
  action item.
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
- who: only take an owner stated explicitly in the material (an explicit speaker, an
  explicit owner/assignee, or an example sentence that names one). If no who is stated,
  "who" MUST be null. Never guess.
- when: only take an explicit time or deadline stated in the material. If none is
  stated, "when" MUST be null. Never infer a date.
- confidence is a number between 0 and 1.
- Output JSON only; no markdown fences, no commentary.
""".strip()

_TEMPLATES: dict[str, str] = {
    "action_items": (
        "You are the action-item extractor of a meeting assistant. "
        "Goal: action_items. Read the material and produce concrete, assignable action items "
        "for the user. Prefer actions stated in the summary, keypoints or snippets; fall "
        "back to todos only when those do not state the action; "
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


def is_supported_goal(goal: str) -> bool:
    return goal in _TEMPLATES


def template_for(goal: str) -> str:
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