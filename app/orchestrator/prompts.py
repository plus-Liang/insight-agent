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
- Source ids: the current material's task id is context.material.task_id. An action item
  derived from the current material MAY set "source_task_id" to context.material.task_id;
  its "source_turn" may be null because only the structured summary is provided.
- Reused todos: an action item reused from "related[].todos" MUST copy that todo's
  "source_task_id" verbatim; never rewrite it to the current task id. Copy its
  who/what/when unchanged.
- "related" contains only unfinished todos from same-tag prior tasks. Completed todos
  must not be carried over; never invent related tasks.
- Every action item MUST carry source_turn or source_task_id. Items without either are
  discarded by the validator.
- who and when must be null when the material does not state them. Never guess.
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