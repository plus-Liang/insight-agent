"""``answer_question`` 工具：多材料结构化上下文 → A 内部 LLM 代理 → 带来源的答案。

与 ``extract_actions`` 的区别（也是本工具存在的理由）：

- 上下文是**多条**材料（1..5 条，逐条摘要/要点/待办/≤3 段片段），不是"一条主材料 + 同场景参考"；
- 输出契约多一个 ``sources``（逐条来源：材料 id + 段号），零编造纪律不变：
  ``task_id`` 必须落在本次选中的材料里，段号只认该材料片段的下标，编不出来就留空；
- action_items 是**可选**的副产物，仍复用单材料的零编造校验（无来源整条丢弃）。

本模块不读全文、不写库、不接触模型 Key；LLM 只走 A 的 ``/api/v1/internal/agent/chat``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.orchestrator.context import build_multi_context
from app.orchestrator.prompts import ASK_GOAL, build_messages
from app.orchestrator.session_contract import MAX_QUESTION_CHARS
from app.schema import SchemaError, parse_answer_artifact
from app.tools.action_fields import enrich_action_items


class AnswerQuestionSchemaError(SchemaError):
    """产物校验失败，但 LLM 调用已发生；带上计数供编排如实落 ``llm_calls``。"""

    def __init__(self, message: str, *, tokens: int = 0, raw_output: str = "") -> None:
        super().__init__(message)
        self.tokens = max(0, int(tokens))
        self.llm_calls = 1
        self.raw_output = raw_output


@dataclass(frozen=True)
class AnswerQuestionResult:
    """一次问答的产物与元数据（正文只在内存里，不落盘）。"""

    artifact: dict[str, Any]
    tokens: int = 0
    llm_calls: int = 1
    dropped: int = 0
    model: str = ""
    raw_output: str = ""
    context: dict[str, Any] = field(default_factory=dict)


class AnswerQuestionTool:
    """问答工具；``client`` 只要求有 ``chat(user_id, task_id, messages)``（可注入替身）。"""

    name = "answer_question"
    read_only = True

    def __init__(self, client: Any) -> None:
        self._client = client

    def run(
        self,
        materials: list[dict[str, Any]],
        question: str,
        *,
        user_id: str | int,
        anchor_task_id: str | int,
        history: list[dict[str, Any]] | None = None,
    ) -> AnswerQuestionResult:
        if not materials:
            raise SchemaError("no materials for a multi-material question")
        question_text = (question or "").strip()
        if not question_text or len(question_text) > MAX_QUESTION_CHARS:
            raise SchemaError("question must be 1..%d characters" % MAX_QUESTION_CHARS)

        material_ids: list[int] = []
        for material in materials:
            task = material.get("task") if isinstance(material, dict) else None
            task = task if isinstance(task, dict) else {}
            raw_id = task.get("task_id", task.get("id"))
            try:
                value = int(str(raw_id).strip())
            except (TypeError, ValueError):
                continue
            if value > 0:
                material_ids.append(value)
        # 上下文只带白名单字段（摘要/要点/待办/片段），与单材料路径同一套裁剪函数
        context = build_multi_context(materials, question_text, history)
        messages = build_messages(ASK_GOAL, context)
        response = self._client.chat(
            user_id=user_id,
            task_id=anchor_task_id,
            messages=messages,
        )
        try:
            artifact, dropped = parse_answer_artifact(response.content, material_ids)
        except SchemaError as exc:
            raise AnswerQuestionSchemaError(
                str(exc), tokens=response.total_tokens, raw_output=response.content
            ) from None
        # P1b：证据/负责人状态等字段只从选中的 1..5 条材料原文补齐；匹配不到即 null。
        artifact_dict = artifact.model_dump()
        enrich_action_items(artifact_dict.get("action_items"), materials)
        return AnswerQuestionResult(
            artifact=artifact_dict,
            tokens=max(0, int(response.total_tokens)),
            llm_calls=1,
            dropped=dropped,
            model=response.model,
            raw_output=response.content,
            context=context,
        )


__all__ = ["AnswerQuestionResult", "AnswerQuestionSchemaError", "AnswerQuestionTool"]
