"""步骤执行层：从 ``runner.py`` 原样拆出，步骤顺序/错误码/回退语义/prompt 均不变。

职责：默认 4 步计划（get_material → search_related → extract_actions →
report_usage）的构建、单步计时/落库/异常映射，以及各工具步骤本身。
``Orchestrator`` 以 mixin 方式继承这些方法，对外入口仍是
``app.orchestrator.runner.Orchestrator``；本模块不持有会话状态，也不改变
``queued → running → succeeded/failed`` 状态机。
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from app.a_client import AClientError
from app.orchestrator.errors import (
    PASSTHROUGH_CODES,
    SCHEMA_INVALID,
    TIMEOUT,
    TOOL_FAILED,
    OrchestrationFailure,
    PassthroughFailure,
    StepTimeoutError,
    ToolFailureError,
)
from app.orchestrator.plan import PlanStep, RunContext, StepOutcome
from app.orchestrator.session_contract import GOAL_ASK
from app.orchestrator.store import Store
from app.retrieval.index import MaterialIndex
from app.schema import SchemaError
from app.tools import (
    AnswerQuestionSchemaError,
    AnswerQuestionTool,
    ExtractActionsSchemaError,
    ExtractActionsTool,
    GetMaterialTool,
    ListSiblingsTool,
    ReportUsageTool,
    SearchRelatedTool,
)


class StepExecutionMixin:
    """步骤执行能力；宿主需提供 store/log/工具实例/时钟与预算字段。"""

    store: Store
    log: Any
    _now: Callable[[], float]
    max_steps: int
    step_timeout_s: float
    retrieval_enabled: bool
    get_material_tool: GetMaterialTool
    list_siblings_tool: ListSiblingsTool
    extract_actions_tool: ExtractActionsTool
    answer_question_tool: AnswerQuestionTool
    report_usage_tool: ReportUsageTool
    search_related_tool: SearchRelatedTool | None

    # ---------------- step execution ----------------

    def _run_step(self, step: PlanStep, ctx: RunContext) -> None:
        t0 = self._now()
        outcome = StepOutcome()
        failure: Exception | None = None
        error_code: str | None = None
        try:
            outcome = step.run(ctx) or StepOutcome()
        except SchemaError:
            error_code = SCHEMA_INVALID
            failure = SchemaError("artifact schema validation failed")
        except AClientError as exc:
            # P6-Agent 页：A 的业务拒绝（额度/模型/Key）保真透传，其余仍是 TOOL_FAILED/TIMEOUT。
            if exc.code in PASSTHROUGH_CODES:
                error_code = exc.code
                failure = PassthroughFailure(exc.code)
            elif exc.code == TIMEOUT:
                error_code = TIMEOUT
                failure = StepTimeoutError("A call timed out")
            else:
                error_code = TOOL_FAILED
                failure = ToolFailureError()
        except OrchestrationFailure as exc:
            error_code = exc.code
            failure = exc
        except Exception as exc:
            error_code = TOOL_FAILED
            failure = ToolFailureError()
            self.log.warning(
                "step_exception",
                extra={"session_id": ctx.session_id, "tool": step.tool, "error_type": type(exc).__name__},
            )
        elapsed = self._now() - t0
        if error_code is None and elapsed > self.step_timeout_s:
            error_code = TIMEOUT
            failure = StepTimeoutError("step exceeded the time budget")
        latency_ms = max(0, int(round(elapsed * 1000)))
        self.store.add_step(
            ctx.session_id,
            step.no,
            step.tool,
            "failed" if error_code else "succeeded",
            latency_ms,
            max(0, int(outcome.tokens)),
            error_code,
        )
        self.log.info(
            "step_done",
            extra={
                "session_id": ctx.session_id,
                "step_no": step.no,
                "tool": step.tool,
                "status": "failed" if error_code else "succeeded",
                "latency_ms": latency_ms,
                "tokens": max(0, int(outcome.tokens)),
                "error_code": error_code,
            },
        )
        if error_code and step.optional and error_code != SCHEMA_INVALID:
            self.store.set_meta(ctx.session_id, f"{step.tool}_status", error_code)
            self.log.warning(
                "optional_step_skipped",
                extra={"session_id": ctx.session_id, "tool": step.tool, "error_code": error_code},
            )
            return
        if failure is not None:
            raise failure

    # ---------------- default plan（4 个工具，DAG ≤6） ----------------

    def _build_plan(self, ctx: RunContext) -> list[PlanStep]:
        if ctx.goal == GOAL_ASK:
            if not ctx.material_ids:
                # D-381：用户没选材料 → 先按问题检索候选，再走同一套加载/问答
                return [
                    PlanStep(1, "retrieve_materials", (), self._step_retrieve_materials),
                    PlanStep(2, "load_materials", (1,), self._step_load_materials),
                    PlanStep(3, "answer_question", (2,), self._step_answer_question),
                    PlanStep(4, "report_usage", (3,), self._step_report_usage),
                ]
            # P0 多选：读 1..5 条材料（每条一次 A 只读调用）→ 一次带来源的问答 → 记账。
            # 不走 search_related：用户已经明确选了材料，再检索同场景属于扩大范围。
            return [
                PlanStep(1, "load_materials", (), self._step_load_materials),
                PlanStep(2, "answer_question", (1,), self._step_answer_question),
                PlanStep(3, "report_usage", (2,), self._step_report_usage),
            ]
        return [
            PlanStep(1, "get_material", (), self._step_get_material),
            # P6-C2：检索优先；失败/无结果/关闭时该步内部回退 list_siblings。
            # 回退也失败时仍按 C5 语义让该步/会话 failed（不静默）。
            PlanStep(2, "search_related", (1,), self._step_search_related),
            PlanStep(3, "extract_actions", (1, 2), self._step_extract_actions),
            PlanStep(4, "report_usage", (3,), self._step_report_usage),
        ]

    def _step_retrieve_materials(self, ctx: RunContext) -> StepOutcome:
        """D-381：不选材料时按问题检索候选（BM25 over 最近 50 份），无命中则取最近 5 份。"""
        client = getattr(self, "materials_client", None)
        if client is None:
            raise ToolFailureError("materials client unavailable")
        items = self._fetch_all_materials(client, ctx.user_id)
        if not items:
            self._mark_no_materials(ctx)
            return StepOutcome()
        index = MaterialIndex()
        index.build(items)
        by_id = {str(item.get("task_id")): item for item in items}
        question_grams = self._query_grams(ctx.question)

        def matched_ids(hits: list[Any]) -> list[str]:
            candidates = []
            for hit in hits:
                item = by_id.get(str(hit.task_id))
                if item is not None:
                    candidates.append(item)
            if not candidates:
                return []
            selected = self._select_relevant(ctx, candidates)
            if selected is not None:
                return selected  # [] 表示"判定为都不相关"，不再兜底
            # 判定失败（None）时的确定性兜底（至少 2 个问题 2-gram 命中）
            return [
                str(item.get("task_id")) for item in candidates
                if self._material_matches(question_grams, item)
            ][:3]

        ids: list[str] = []
        # D-382：用户选的材料只作"提示"——先在这几条里检索，无命中再全库
        if ctx.hint_material_ids:
            hint_set = {str(value) for value in ctx.hint_material_ids}
            hint_items = [item for item in items if str(item.get("task_id")) in hint_set]
            if hint_items:
                hint_index = MaterialIndex()
                hint_index.build(hint_items)
                ids = matched_ids(hint_index.search(ctx.question, limit=8))
        if not ids:
            ids = matched_ids(index.search(ctx.question, limit=8))
        if not ids:
            # R2：不再用"最近 N 份"兜底，明确说没找到
            self._mark_no_materials(ctx)
            return StepOutcome()
        ctx.material_ids = ids
        # 自动检索会话没有"当前任务"锚点：用命中的第一条材料当锚点（回答工具的 task_id）
        ctx.task_id = ids[0]
        self.log.info(
            "auto_retrieved", extra={"session_id": ctx.session_id, "materials": len(ids)}
        )
        return StepOutcome()

    def _fetch_all_materials(self, client: Any, user_id: str) -> list[dict[str, Any]]:
        """分页拉取当前用户全部 DONE 材料（每页 50，上限 500 份）。"""
        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        offset = 0
        for _ in range(10):
            page = client.get_recent(user_id=user_id, limit=50, offset=offset)
            if not page:
                break
            for item in page:
                key = str(item.get("task_id"))
                if key not in seen:
                    seen.add(key)
                    collected.append(item)
            if len(page) < 50:
                break
            offset += 50
        return collected

    def _select_relevant(
        self, ctx: RunContext, candidates: list[dict[str, Any]]
    ) -> list[str] | None:
        """D-382：用一次小模型调用判断"候选里哪些真的相关"；失败返回空走确定性兜底。"""
        client = getattr(getattr(self, "extract_actions_tool", None), "_client", None)
        if client is None or not candidates:
            return None
        lines = []
        for item in candidates[:8]:
            title = str(item.get("title") or "")[:40]
            summary = str(item.get("summary") or "")[:120]
            lines.append(f"[{item.get('task_id')}] {title}｜{summary}")
        prompt = (
            "判断下面哪些候选材料真的和用户问题相关。保留标准：材料讲的就是问题所指的对象/主题"
            "（即使没直接给出答案也算相关）；只是字面相似、讲别的事情的一律不要。\n"
            f"用户问题：{ctx.question}\n\n候选材料：\n" + "\n".join(lines) +
            "\n\n只输出 JSON：{\"ids\": [相关材料 id] }；没有相关材料就输出 {\"ids\": []}。"
        )
        try:
            reply = client.chat(
                user_id=ctx.user_id,
                task_id=candidates[0].get("task_id"),
                messages=[{"role": "user", "content": prompt}],
                max_tokens=1500,
                temperature=0.0,
            )
            text = str(getattr(reply, "content", "") or "")
            if not text.strip():
                return None
            start, end = text.find("{"), text.rfind("}")
            payload = json.loads(text[start:end + 1]) if start >= 0 and end > start else {}
            allowed = {str(item.get("task_id")) for item in candidates}
            ids = [str(value) for value in (payload.get("ids") or []) if str(value) in allowed]
            return ids[:3]
        except Exception as exc:  # 相关性判定失败：退回确定性闸（记录类型便于排查）
            self.log.warning(
                "relevance_gate_failed",
                extra={"session_id": ctx.session_id, "error": type(exc).__name__},
            )
            return None

    def _mark_no_materials(self, ctx: RunContext) -> None:
        """无命中：不调模型，直接给"没找到"的回答（不带来源、不编内容）。"""
        ctx.material_ids = []
        ctx.materials = []
        ctx.artifact = {
            "summary": "没有找到与这个问题相关的材料。可以换个说法，或在输入框里选 1–5 份材料再问。",
            "action_items": [],
            "notes": [],
            "sources": [],
        }

    @staticmethod
    def _query_grams(question: str) -> set[str]:
        grams: set[str] = set()
        for run in re.findall(r"[\u4e00-\u9fa5]+", question or ""):
            for index in range(len(run) - 1):
                grams.add(run[index:index + 2])
        return grams

    @staticmethod
    def _material_matches(question_grams: set[str], item: dict[str, Any]) -> bool:
        """确定性相关性闸：材料的标题/摘要/要点/待办里至少命中 2 个问题 2-gram。"""
        parts = [str(item.get("title") or ""), str(item.get("summary") or "")]
        for keypoint in item.get("keypoints") or []:
            if isinstance(keypoint, dict):
                parts.append(str(keypoint.get("title") or ""))
                parts.append(str(keypoint.get("detail") or ""))
        for todo in item.get("todos") or []:
            if isinstance(todo, dict):
                parts.append(str(todo.get("action") or ""))
        text = "".join(parts)
        return sum(1 for gram in question_grams if gram in text) >= 2

    def _step_load_materials(self, ctx: RunContext) -> StepOutcome:
        """多选：逐条读材料元数据 + 结构化结果（A 的 result 端点本身不含 transcript）。"""
        if ctx.artifact is not None:  # 检索无命中：跳过材料读取
            return StepOutcome()
        materials: list[dict[str, Any]] = []
        for task_id in ctx.material_ids:
            material = self.get_material_tool.run(task_id, ctx.user_id)
            task = material.get("task") if isinstance(material, dict) else {}
            task = task if isinstance(task, dict) else {}
            status = task.get("status")
            if isinstance(status, str) and status != "DONE":
                self.log.warning(
                    "task_not_done",
                    extra={"session_id": ctx.session_id, "task_id": task_id, "status": status},
                )
                raise ToolFailureError("task is not DONE")
            materials.append(material)
        if not materials:
            raise ToolFailureError("no materials to answer")
        ctx.materials = materials
        return StepOutcome()

    def _step_answer_question(self, ctx: RunContext) -> StepOutcome:
        if ctx.artifact is not None:  # 检索无命中：直接返回"没找到"的产物
            return StepOutcome()
        try:
            result = self.answer_question_tool.run(
                ctx.materials,
                ctx.question,
                user_id=ctx.user_id,
                anchor_task_id=ctx.task_id,
                history=ctx.history,
            )
        except AnswerQuestionSchemaError as exc:
            ctx.llm_calls += exc.llm_calls
            ctx.total_tokens += exc.tokens
            ctx.raw_output = exc.raw_output
            self.store.set_meta(ctx.session_id, "llm_calls", str(ctx.llm_calls))
            self.store.set_meta(ctx.session_id, "total_tokens", str(ctx.total_tokens))
            raise
        ctx.context = result.context
        ctx.raw_output = result.raw_output
        ctx.llm_calls += result.llm_calls
        ctx.total_tokens += result.tokens
        self.store.set_meta(ctx.session_id, "llm_calls", str(ctx.llm_calls))
        self.store.set_meta(ctx.session_id, "total_tokens", str(ctx.total_tokens))
        ctx.artifact = result.artifact
        return StepOutcome(tokens=result.tokens)

    def _step_get_material(self, ctx: RunContext) -> StepOutcome:
        material = self.get_material_tool.run(ctx.task_id, ctx.user_id)
        task = material.get("task") if isinstance(material, dict) else {}
        task = task if isinstance(task, dict) else {}
        status = task.get("status")
        if isinstance(status, str) and status != "DONE":
            self.log.warning("task_not_done", extra={"session_id": ctx.session_id, "status": status})
            raise ToolFailureError("task is not DONE")
        ctx.scene = task.get("scene") if isinstance(task.get("scene"), str) else None
        # D-371：受控读原文——最多读 2 个窗口（≤20 段 / 4KB 每窗），失败只降级不阻塞。
        slices = self._read_slices(ctx.task_id, ctx.user_id)
        if slices:
            material["_slices"] = slices
        ctx.material = material
        return StepOutcome()

    def _read_slices(self, task_id: str, user_id: str) -> list[dict[str, Any]]:
        """读原文片段窗口：from=1 起，最多 2 窗；任何异常返回空（保持旧行为）。"""
        client = getattr(self.get_material_tool, "_client", None)
        fetch = getattr(client, "get_segments", None)
        if not callable(fetch):
            return []
        collected: list[dict[str, Any]] = []
        cursor = 1
        for _ in range(2):
            try:
                page = fetch(task_id, user_id, from_index=cursor, count=20)
            except Exception:  # 读原文是增强项：失败退回"只有结构化字段"
                return collected
            segments = page.get("segments") if isinstance(page, dict) else None
            if not isinstance(segments, list):
                return collected
            for segment in segments:
                if not isinstance(segment, dict):
                    continue
                text = segment.get("text")
                if not isinstance(text, str) or not text.strip():
                    continue
                collected.append(
                    {
                        "line": segment.get("line"),
                        "speaker": segment.get("speaker"),
                        "text": text.strip()[:400],
                    }
                )
            if not page.get("has_more"):
                break
            cursor += len(segments)
        return collected

    def _step_search_related(self, ctx: RunContext) -> StepOutcome:
        """同场景 BM25 检索；不可用/失败/无结果时回退 list_siblings，不阻塞会话。"""
        if self.retrieval_enabled and self.search_related_tool is not None and ctx.scene:
            try:
                related = self.search_related_tool.run(
                    ctx.material or {}, ctx.user_id, ctx.scene
                )
            except Exception as exc:  # 检索是增强项：异常只降级，不把正文写进日志
                self._log_retrieval_fallback(ctx, f"error:{type(exc).__name__}")
            else:
                if related:
                    ctx.siblings = related
                    self.log.info(
                        "retrieval_related",
                        extra={"session_id": ctx.session_id, "related": len(related)},
                    )
                    return StepOutcome()
                self._log_retrieval_fallback(ctx, "no_results")
        else:
            self._log_retrieval_fallback(ctx, self._retrieval_skip_reason(ctx))

        # 回退沿用 P5 的 list_siblings；回退本身失败时仍按原语义终结会话。
        ctx.siblings = self.list_siblings_tool.run(
            ctx.task_id, ctx.user_id, limit=5, scene=ctx.scene
        )
        return StepOutcome()

    def _retrieval_skip_reason(self, ctx: RunContext) -> str:
        if not self.retrieval_enabled:
            return "disabled"
        if self.search_related_tool is None:
            return "no_client"
        if not ctx.scene:
            return "no_scene"
        return "unavailable"

    def _log_retrieval_fallback(self, ctx: RunContext, reason: str) -> None:
        self.log.warning(
            "retrieval_fallback",
            extra={"session_id": ctx.session_id, "reason": reason},
        )

    def _step_list_siblings(self, ctx: RunContext) -> StepOutcome:
        ctx.siblings = self.list_siblings_tool.run(ctx.task_id, ctx.user_id, limit=5, scene=ctx.scene)
        return StepOutcome()

    def _step_extract_actions(self, ctx: RunContext) -> StepOutcome:
        try:
            result = self.extract_actions_tool.run(
                ctx.material or {},
                ctx.siblings,
                ctx.goal,
                user_id=ctx.user_id,
                history=ctx.history,
            )
        except ExtractActionsSchemaError as exc:
            # 调用已经发生：即使产物校验失败，也如实计数后再抛给 _run_step 标 SCHEMA_INVALID
            ctx.llm_calls += exc.llm_calls
            ctx.total_tokens += exc.tokens
            ctx.raw_output = exc.raw_output
            self.store.set_meta(ctx.session_id, "llm_calls", str(ctx.llm_calls))
            self.store.set_meta(ctx.session_id, "total_tokens", str(ctx.total_tokens))
            raise
        ctx.context = result.context
        ctx.raw_output = result.raw_output
        ctx.llm_calls += result.llm_calls
        ctx.total_tokens += result.tokens
        # 先把调用计数落库：即使随后 schema 校验失败，也不会把“已发生的 LLM 调用”记成 0
        self.store.set_meta(ctx.session_id, "llm_calls", str(ctx.llm_calls))
        self.store.set_meta(ctx.session_id, "total_tokens", str(ctx.total_tokens))
        ctx.artifact = result.artifact
        return StepOutcome(tokens=result.tokens)

    def _step_report_usage(self, ctx: RunContext) -> StepOutcome:
        report = self.report_usage_tool.run(
            ctx.session_id,
            llm_calls=ctx.llm_calls,
            total_tokens=ctx.total_tokens,
        )
        self.store.set_meta(ctx.session_id, "total_tokens", str(report.total_tokens))
        self.store.set_meta(ctx.session_id, "llm_calls", str(report.llm_calls))
        self.store.set_meta(ctx.session_id, "usage_report", report.to_dict())
        return StepOutcome()
