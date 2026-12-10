"""P5-C4 主干编排：材料 → 计划 → 工具 → 产物 → 校验 → 交付。

状态机（写死）：``queued → running → succeeded/failed``。任何异常路径都会把会话
推进到 ``failed`` 并写明确 ``error_code``，绝不停在 ``running``。

幂等：``(user_id, task_id, goal)`` 已存在时直接返回同一 session（``reused=True``），
不再执行计划、不再调 A chat（step 与 llm_calls 都不增加）。

计划默认 4 步（工具名与 P5-C5 一致），执行器强制 ≤6 步、单步 ≤30s、整会话 ≤120s。
上下文由 ``app.orchestrator.context`` 白名单裁剪，不把材料全文交给模型。
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Callable, Sequence

from app.a_client import AClientError, AInternalClient
from app.log import get_logger
from app.orchestrator.context import build_context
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
from app.orchestrator.prompts import build_messages, is_supported_goal
from app.orchestrator.result import RunResult, load_result, meta_int
from app.orchestrator.store import Store
from app.schema import SchemaError, parse_artifact, revalidate

MAX_STEPS = 6
STEP_TIMEOUT_S = 30.0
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
    ) -> None:
        self.store = store
        self.client = client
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
            # 跨材料是增强项：A 侧暂不可用时只记 WARN/失败步，不拖垮主会话（C5 再收紧）
            PlanStep(2, "list_siblings", (1,), self._step_list_siblings, optional=True),
            PlanStep(3, "extract_actions", (1, 2), self._step_extract_actions),
            PlanStep(4, "report_usage", (3,), self._step_report_usage),
        ]

    def _step_get_material(self, ctx: RunContext) -> StepOutcome:
        material = self.client.get_material(ctx.task_id, ctx.user_id)
        task = material.get("task") if isinstance(material, dict) else {}
        task = task if isinstance(task, dict) else {}
        status = task.get("status")
        if isinstance(status, str) and status != "DONE":
            self.log.warning("task_not_done", extra={"session_id": ctx.session_id, "status": status})
            raise ToolFailureError("task is not DONE")
        ctx.scene = task.get("scene") if isinstance(task.get("scene"), str) else None
        ctx.material = material
        return StepOutcome()

    def _step_list_siblings(self, ctx: RunContext) -> StepOutcome:
        siblings = self.client.list_siblings(ctx.task_id, ctx.user_id, limit=5)
        ctx.siblings = list(siblings)[:5]
        return StepOutcome()

    def _step_extract_actions(self, ctx: RunContext) -> StepOutcome:
        context = build_context(
            task_id=ctx.task_id,
            goal=ctx.goal,
            material=ctx.material,
            siblings=ctx.siblings,
        )
        ctx.context = context
        messages = build_messages(ctx.goal, context)
        response = self.client.chat(user_id=ctx.user_id, task_id=ctx.task_id, messages=messages)
        ctx.llm_calls += 1
        ctx.total_tokens += response.total_tokens
        ctx.raw_output = response.content
        # 先把调用计数落库：即使随后 schema 校验失败，也不会把“已发生的 LLM 调用”记成 0
        self.store.set_meta(ctx.session_id, "llm_calls", str(ctx.llm_calls))
        self.store.set_meta(ctx.session_id, "total_tokens", str(ctx.total_tokens))
        artifact, _dropped = parse_artifact(response.content)
        ctx.artifact = artifact.model_dump()
        return StepOutcome(tokens=response.total_tokens)

    def _step_report_usage(self, ctx: RunContext) -> StepOutcome:
        self.store.set_meta(ctx.session_id, "total_tokens", str(ctx.total_tokens))
        self.store.set_meta(ctx.session_id, "llm_calls", str(ctx.llm_calls))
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