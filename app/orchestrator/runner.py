"""P5-C4 主干编排：材料 → 计划 → 工具 → 产物 → 校验 → 交付。

状态机（写死）：``queued → running → succeeded/failed``。任何异常路径都会把会话
推进到 ``failed`` 并写明确 ``error_code``，绝不停在 ``running``。

幂等：``(user_id, task_id, goal)`` 已存在时直接返回同一 session（``reused=True``），
不再执行计划、不再调 A chat（step 与 llm_calls 都不增加）。

计划默认 4 步，工具实现在 ``app.tools``（MCP 复用同一层），执行器强制 ≤6 步、
单步 ≤60s、整会话 ≤120s；任一步失败 → 该步/会话 ``failed``，不静默。

P6-C2：第 2 步改为 ``search_related``（BM25 同场景检索）。检索失败/无结果/被关闭时
回退到 ``list_siblings``；回退本身仍失败时才按原语义终结会话（TOOL_FAILED/TIMEOUT）。
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable, Sequence

from app.a_client import AClientError, AInternalClient
from app.config import get_settings
from app.log import get_logger
from app.orchestrator.errors import (
    ERROR_REASONS,
    SCHEMA_INVALID,
    STEP_LIMIT,
    TIMEOUT,
    TOOL_FAILED,
    OrchestrationFailure,
    SessionTimeoutError,
    StepLimitError,
    StepTimeoutError,
    ToolFailureError,
)
from app.orchestrator.plan import PlanStep, RunContext, StepOutcome, validate_plan
from app.orchestrator.prompts import is_supported_goal
from app.orchestrator.result import RunResult, load_result, meta_int
from app.orchestrator.store import Store
from app.schema import SchemaError, revalidate
from app.tools import (
    ExtractActionsSchemaError,
    ExtractActionsTool,
    GetMaterialTool,
    ListSiblingsTool,
    ReportUsageTool,
    SearchRelatedTool,
)

MAX_STEPS = 6
STEP_TIMEOUT_S = 60.0
SESSION_TIMEOUT_S = 120.0

class Orchestrator:
    """自研编排器（不引 LangChain/LangGraph）；A 调用全部经 ``AInternalClient``。"""

    def __init__(
        self,
        store: Store,
        client: AInternalClient,
        *,
        now: Callable[[], float] | None = None,
        max_steps: int = MAX_STEPS,
        step_timeout_s: float = STEP_TIMEOUT_S,
        session_timeout_s: float = SESSION_TIMEOUT_S,
        materials_client: Any | None = None,
        retrieval_enabled: bool | None = None,
    ) -> None:
        self.store = store
        # 工具是唯一实现层；编排只负责计划/状态/落库，不再内联 A 调用。
        # P6-C2：materials_client 由调用方注入（CLI 用真 A，测试用 fake）；未注入时
        # search_related 不可用，会自动回退 list_siblings。
        self.get_material_tool = GetMaterialTool(client)
        self.list_siblings_tool = ListSiblingsTool(client)
        self.extract_actions_tool = ExtractActionsTool(client)
        self.report_usage_tool = ReportUsageTool(store)
        self.retrieval_enabled = (
            get_settings().agent_retrieval_enabled
            if retrieval_enabled is None
            else bool(retrieval_enabled)
        )
        self.search_related_tool = (
            SearchRelatedTool(materials_client) if materials_client is not None else None
        )
        self._now = now or time.monotonic
        self.max_steps = max_steps
        self.step_timeout_s = step_timeout_s
        self.session_timeout_s = session_timeout_s
        self.log = get_logger("orchestrator")

    # ---------------- public ----------------

    def run(
        self,
        *,
        user_id: str,
        task_id: str,
        goal: str,
        plan: Sequence[PlanStep] | None = None,
    ) -> RunResult:
        """幂等执行一次会话；返回可交付的结果（不打印、不写正文）。"""
        if not is_supported_goal(goal):
            raise ValueError(f"unsupported goal: {goal}")
        user_id, task_id = str(user_id), str(task_id)

        self.store.init()
        existing = self.store.find_by_key(user_id, task_id, goal)
        if existing is not None:
            return load_result(self.store, existing, reused=True)

        session_id = uuid.uuid4().hex
        session, created = self.store.create_session(session_id, user_id, task_id, goal)
        if not created:
            # 并发同键：另一个进程先插入，直接复用（不再调 A）
            return load_result(self.store, session, reused=True)

        self.store.mark_running(session_id)
        ctx = RunContext(session_id=session_id, user_id=user_id, task_id=task_id, goal=goal)
        start = self._now()
        executed = 0
        try:
            plan_steps = list(plan) if plan is not None else self._build_plan(ctx)
            validate_plan(plan_steps)
            for step in plan_steps:
                if executed >= self.max_steps:
                    raise StepLimitError(f"plan has more than {self.max_steps} steps")
                if (self._now() - start) > self.session_timeout_s:
                    raise SessionTimeoutError("session exceeded the time budget")
                executed += 1
                self._run_step(step, ctx)
            if (self._now() - start) > self.session_timeout_s:
                raise SessionTimeoutError("session exceeded the time budget")
            if ctx.artifact is None:
                raise SchemaError("no artifact produced")
            artifact = revalidate(ctx.artifact)
            ctx.artifact = artifact.model_dump()
        except StepLimitError:
            return self._fail(session_id, STEP_LIMIT)
        except (SessionTimeoutError, StepTimeoutError):
            return self._fail(session_id, TIMEOUT)
        except ToolFailureError:
            return self._fail(session_id, TOOL_FAILED)
        except SchemaError:
            return self._fail(session_id, SCHEMA_INVALID)
        except AClientError as exc:
            return self._fail(session_id, TIMEOUT if exc.code == TIMEOUT else TOOL_FAILED)
        except OrchestrationFailure as exc:
            return self._fail(session_id, exc.code)
        except Exception as exc:  # 兜底：任何意外都必须让会话离开 running
            self.log.error("session_crashed", extra={"session_id": session_id, "error_type": type(exc).__name__})
            return self._fail(session_id, TOOL_FAILED)

        self.store.set_meta(session_id, "artifact", json.dumps(ctx.artifact, ensure_ascii=False))
        self.store.set_meta(session_id, "llm_calls", str(ctx.llm_calls))
        self.store.set_meta(session_id, "total_tokens", str(ctx.total_tokens))
        if ctx.scene:
            self.store.set_meta(session_id, "scene", ctx.scene)
        self.store.finish(session_id, "succeeded")
        self.log.info(
            "session_succeeded",
            extra={
                "session_id": session_id,
                "goal": goal,
                "steps": executed,
                "llm_calls": ctx.llm_calls,
                "tokens": ctx.total_tokens,
                "action_items": len(ctx.artifact.get("action_items", [])),
            },
        )
        return RunResult(
            session_id=session_id,
            status="succeeded",
            reason=None,
            artifact=ctx.artifact,
            reused=False,
            steps=self.store.list_steps(session_id),
            llm_calls=ctx.llm_calls,
            total_tokens=ctx.total_tokens,
        )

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
            error_code = TIMEOUT if exc.code == TIMEOUT else TOOL_FAILED
            failure = StepTimeoutError("A call timed out") if error_code == TIMEOUT else ToolFailureError()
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
        return [
            PlanStep(1, "get_material", (), self._step_get_material),
            # P6-C2：检索优先；失败/无结果/关闭时该步内部回退 list_siblings。
            # 回退也失败时仍按 C5 语义让该步/会话 failed（不静默）。
            PlanStep(2, "search_related", (1,), self._step_search_related),
            PlanStep(3, "extract_actions", (1, 2), self._step_extract_actions),
            PlanStep(4, "report_usage", (3,), self._step_report_usage),
        ]

    def _step_get_material(self, ctx: RunContext) -> StepOutcome:
        material = self.get_material_tool.run(ctx.task_id, ctx.user_id)
        task = material.get("task") if isinstance(material, dict) else {}
        task = task if isinstance(task, dict) else {}
        status = task.get("status")
        if isinstance(status, str) and status != "DONE":
            self.log.warning("task_not_done", extra={"session_id": ctx.session_id, "status": status})
            raise ToolFailureError("task is not DONE")
        ctx.scene = task.get("scene") if isinstance(task.get("scene"), str) else None
        ctx.material = material
        return StepOutcome()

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

    # ---------------- results ----------------

    def _fail(self, session_id: str, error_code: str) -> RunResult:
        self.store.finish(session_id, "failed", error_code)
        self.log.warning("session_failed", extra={"session_id": session_id, "error_code": error_code})
        return RunResult(
            session_id=session_id,
            status="failed",
            error_code=error_code,
            reason=ERROR_REASONS.get(error_code),
            artifact=None,
            reused=False,
            steps=self.store.list_steps(session_id),
            llm_calls=meta_int(self.store, session_id, "llm_calls"),
            total_tokens=meta_int(self.store, session_id, "total_tokens"),
        )