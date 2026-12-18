"""``answer_question`` 工具：多材料结构化上下文 → A 内部 LLM 代理 → 带来源的答案。

- 上下文是**多条**材料（1..5 条，逐条摘要/要点/待办/≤3 段片段）；
- 输出契约是 ``summary / notes / sources``（逐条来源：材料 id + 段号），零编造纪律不变：
  ``task_id`` 必须落在本次选中的材料里，段号只认该材料片段的下标，编不出来就留空。

本模块不读全文、不写库、不接触模型 Key；LLM 只走 A 的 ``/api/v1/internal/agent/chat``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.log import get_logger
from app.orchestrator.citation import drop_unverified_quotes, unverified_quotes
from app.orchestrator.context import build_multi_context
from app.orchestrator.prompts import ASK_GOAL, build_messages
from app.orchestrator.session_contract import MAX_QUESTION_CHARS
from app.schema import SchemaError, parse_answer_artifact

logger = get_logger(__name__)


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
        time_window: str | None = None,
        window: tuple[str, int, int] | None = None,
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
        # 上下文只带白名单字段（摘要/要点/片段），由 build_multi_context 统一裁剪
        context = build_multi_context(
            materials, question_text, history, time_window=time_window, window=window
        )
        messages = build_messages(ASK_GOAL, context)
        response = self._client.chat(
            user_id=user_id,
            task_id=anchor_task_id,
            messages=messages,
        )
        try:
            artifact = parse_answer_artifact(response.content, material_ids)
        except SchemaError as exc:
            raise AnswerQuestionSchemaError(
                str(exc), tokens=response.total_tokens, raw_output=response.content
            ) from None
        artifact_dict = artifact.model_dump()
        tokens = max(0, int(response.total_tokens))
        llm_calls = 1
        raw_output = response.content

        # D-405：引用核验——quote 必须真能在材料里找到；不过关就带着反馈补全一次
        bad = unverified_quotes(artifact_dict.get("sources") or [], materials)
        if bad:
            feedback = "\n".join(
                f"- 引用「{item.quote}」在材料 {item.task_id} 里找不到原文"
                for item in bad
            )
            repair_messages = messages + [
                {"role": "assistant", "content": response.content},
                {
                    "role": "user",
                    "content": (
                        "你的输出里有引用无法在材料原文中找到：\n"
                        f"{feedback}\n\n"
                        "请修正：quote 必须逐字摘自材料的 summary / keypoints / snippets；"
                        "找不到原文就删除该 quote（保留 task_id 即可），不要改写或编造。"
                        "按原 JSON 结构重新输出完整对象。"
                    ),
                },
            ]
            repaired = self._client.chat(
                user_id=user_id,
                task_id=anchor_task_id,
                messages=repair_messages,
            )
            tokens += max(0, int(repaired.total_tokens))
            llm_calls += 1
            raw_output = repaired.content
            try:
                artifact = parse_answer_artifact(repaired.content, material_ids)
            except SchemaError:
                # 补全输出不合法：保留原答案，但把核验失败的 quote 置空（不编造）
                dropped = drop_unverified_quotes(artifact_dict, bad)
                logger.warning(
                    "answer_repair_invalid_json",
                    extra={"dropped_quotes": dropped, "materials": len(material_ids)},
                )
            else:
                artifact_dict = artifact.model_dump()
                still_bad = unverified_quotes(artifact_dict.get("sources") or [], materials)
                dropped = drop_unverified_quotes(artifact_dict, still_bad)
                logger.info(
                    "answer_repaired",
                    extra={
                        "bad_before": len(bad),
                        "bad_after": len(still_bad),
                        "dropped_quotes": dropped,
                        "materials": len(material_ids),
                    },
                )

        return AnswerQuestionResult(
            artifact=artifact_dict,
            tokens=tokens,
            llm_calls=llm_calls,
            model=response.model,
            raw_output=raw_output,
            context=context,
        )


__all__ = ["AnswerQuestionResult", "AnswerQuestionSchemaError", "AnswerQuestionTool"]
