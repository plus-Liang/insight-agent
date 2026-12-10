"""``extract_actions`` 工具：上下文裁剪 → A 内部 LLM 代理 → schema/零编造校验。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.orchestrator.context import build_context
from app.orchestrator.prompts import build_messages, is_supported_goal
from app.schema import SchemaError, parse_artifact
from app.tools.errors import ToolInputError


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
        return ExtractActionsResult(
            artifact=artifact.model_dump(),
            tokens=max(0, int(response.total_tokens)),
            llm_calls=1,
            dropped=dropped,
            model=response.model,
            raw_output=response.content,
            context=context,
        )