"""``extract_actions`` 工具：上下文裁剪 → A 内部 LLM 代理 → schema/零编造校验。

P6 起 action_items 不再以 LLM 输出为准：A 已把 todos 清洗成 ``who/when/action``，
当前材料有未完成 todo 时由 :mod:`app.tools.deterministic_actions` **确定性复用**
（原样、可溯源、上限 5、跨材料最多追加 1 条），LLM 只保留 summary/notes 等字段。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.orchestrator.context import build_context
from app.orchestrator.prompts import build_messages, is_supported_goal
from app.schema import SchemaError, parse_artifact
from app.tools.action_fields import enrich_action_items
from app.tools.deterministic_actions import build_deterministic_action_items
from app.tools.errors import ToolInputError
from app.tools.slice_who import fill_who_from_slices


class ExtractActionsSchemaError(SchemaError):
    """产物校验失败，但 LLM 调用已发生；带上计数供编排如实落 ``llm_calls``。"""

    def __init__(self, message: str, *, tokens: int = 0, raw_output: str = "") -> None:
        super().__init__(message)
        self.tokens = max(0, int(tokens))
        self.llm_calls = 1
        self.raw_output = raw_output


@dataclass(frozen=True)
class ExtractActionsResult:
    """一次抽取的产物与元数据（正文只在内存里，不落盘）。"""

    artifact: dict[str, Any]
    tokens: int = 0
    llm_calls: int = 1
    dropped: int = 0
    model: str = ""
    raw_output: str = ""
    context: dict[str, Any] = field(default_factory=dict)


class ExtractActionsTool:
    """LLM 调用只走 A 的 ``/internal/agent/chat``；B 不接触模型 Key。"""

    name = "extract_actions"
    read_only = True

    def __init__(self, client: Any) -> None:
        self._client = client

    def run(
        self,
        material: dict[str, Any],
        siblings: list[dict[str, Any]],
        goal: str,
        *,
        user_id: str | int | None = None,
        history: list[dict[str, Any]] | None = None,
    ) -> ExtractActionsResult:
        if not is_supported_goal(goal):
            raise ToolInputError(f"unsupported goal: {goal}")
        task = material.get("task") if isinstance(material, dict) else None
        task = task if isinstance(task, dict) else {}
        task_id = task.get("task_id", task.get("id"))
        owner = user_id if user_id is not None else task.get("user_id")
        if task_id is None or owner is None:
            raise ToolInputError("material is missing task_id/user_id")

        context = build_context(
            task_id=str(task_id),
            goal=goal,
            material=material,
            siblings=siblings,
            history=history,
        )
        messages = build_messages(goal, context)
        response = self._client.chat(
            user_id=owner,
            task_id=task_id,
            messages=messages,
        )
        try:
            artifact, dropped = parse_artifact(response.content)
        except SchemaError as exc:
            raise ExtractActionsSchemaError(
                str(exc), tokens=response.total_tokens, raw_output=response.content
            ) from None

        # 确定性复用优先：A 的 todos 原样变成 action_items；当前材料无可用未完成
        # todo 时返回 None，保留 LLM 兜底产物。summary/notes 始终沿用 LLM。
        artifact_dict = artifact.model_dump()
        # D-393：只有 weekly 做跨材料承接；单材料整理待办只出本材料的 todos。
        deterministic_items = build_deterministic_action_items(material, siblings, goal=goal)
        slices = material.get("_slices") if isinstance(material, dict) else None
        if deterministic_items is not None and not slices:
            # 没读原文时保持 P6 口径：确定性复用 A 的 todos（不重写、不压缩）。
            artifact_dict["action_items"] = deterministic_items
        elif not artifact_dict.get("action_items") and deterministic_items:
            # D-371：读了原文但模型没产出行动项 → 退回确定性候选，别把结果清空。
            artifact_dict["action_items"] = deterministic_items
        else:
            # 读了原文：保留模型在"候选 + 原文片段"上做的选择/压缩，只补证据字段。
            enrich_action_items(artifact_dict.get("action_items"), [material], siblings)
            # D-373：模型没给 who 时，用原文说话人做确定性回填（不猜、并列不补）。
            fill_who_from_slices(artifact_dict.get("action_items"), slices)

        # D-393：单材料「整理待办」只保留本材料的行动项。读原文时模型仍可能把
        # related（同场景其他材料）的待办写成自己的产物（实测 927 里混进 928 的
        # "安排两人写联调报告"），所以在这里统一收口：source_task_id 指向别的材料
        # 的条目一律丢弃；weekly 的跨材料承接不受影响。
        if goal == "action_items":
            artifact_dict["action_items"] = [
                item for item in (artifact_dict.get("action_items") or [])
                if str(item.get("source_task_id") or task_id) == str(task_id)
            ]

        return ExtractActionsResult(
            artifact=artifact_dict,
            tokens=max(0, int(response.total_tokens)),
            llm_calls=1,
            dropped=dropped,
            model=response.model,
            raw_output=response.content,
            context=context,
        )
