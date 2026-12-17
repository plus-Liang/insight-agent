"""P5-C4 主干编排：材料 → 计划 → 工具 → 产物 → 校验 → 交付。

状态机（写死）：``queued → running → succeeded/failed``。任何异常路径都会把会话
推进到 ``failed`` 并写明确 ``error_code``，绝不停在 ``running``。

幂等：``(user_id, task_id, goal)`` 已存在时直接返回同一 session（``reused=True``），
不再执行计划、不再调 A chat（step 与 llm_calls 都不增加）。

计划默认 4 步，工具实现在 ``app.tools``（MCP 复用同一层），执行器强制 ≤6 步、
单步 ≤60s、整会话 ≤120s；任一步失败 → 该步/会话 ``failed``，不静默。

P6-C2：第 2 步改为 ``search_related``（BM25 同场景检索）。检索失败/无结果/被关闭时
回退到 ``list_siblings``；回退本身仍失败时才按原语义终结会话（TOOL_FAILED/TIMEOUT）。

P6-C3：步骤执行层拆到 ``app.orchestrator.steps.StepExecutionMixin``（本类继承），
本模块只保留会话生命周期（幂等/状态机/预算/错误码映射/结果汇总），行为不变。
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
from app.orchestrator.plan import PlanStep, RunContext, validate_plan
from app.orchestrator.prompts import is_supported_goal
from app.orchestrator.result import RunResult, load_result, meta_int
from app.orchestrator.session_contract import GOAL_ASK, parse_material_ids
from app.orchestrator.steps import StepExecutionMixin
from app.orchestrator.store import TERMINAL_STATUSES, Store
from app.schema import SchemaError, revalidate, revalidate_answer
from app.tools import (
    AnswerQuestionTool,
    ExtractActionsTool,
    GetMaterialTool,
    ListSiblingsTool,
    ReportUsageTool,
    SearchRelatedTool,
)

MAX_STEPS = 6
STEP_TIMEOUT_S = 60.0
SESSION_TIMEOUT_S = 120.0

class Orchestrator(StepExecutionMixin):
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
        self.materials_client = materials_client
        # 工具是唯一实现层；编排只负责计划/状态/落库，不再内联 A 调用。
        # P6-C2：materials_client 由调用方注入（CLI 用真 A，测试用 fake）；未注入时
        # search_related 不可用，会自动回退 list_siblings。
        self.get_material_tool = GetMaterialTool(client)
        self.list_siblings_tool = ListSiblingsTool(client)
        self.extract_actions_tool = ExtractActionsTool(client)
        # P0 多选：一次问答（1..5 条材料的结构化上下文），与单材料工具并存、互不覆盖。
        self.answer_question_tool = AnswerQuestionTool(client)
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
        attempt: int = 1,
        conversation_id: str | None = None,
    ) -> RunResult:
        """幂等执行一次会话；返回可交付的结果（不打印、不写正文）。

        幂等键 = ``(user_id, task_id, goal, attempt)``（P6-Agent 页由 ``attempt`` 支持
        失败后重试；CLI 默认 attempt=1，行为与 P5 完全一致）。
        """
        if not is_supported_goal(goal):
            raise ValueError(f"unsupported goal: {goal}")
        user_id, task_id = str(user_id), str(task_id)

        self.store.init()
        existing = self.store.find_by_key(user_id, task_id, goal, attempt=attempt)
        if existing is not None:
            return load_result(self.store, existing, reused=True)

        session_id = uuid.uuid4().hex
        session, created = self.store.create_session(
            session_id, user_id, task_id, goal, attempt=attempt
        )
        if not created:
            # 并发同键：另一个进程先插入，直接复用（不再调 A）
            return load_result(self.store, session, reused=True)
        history = self._register_conversation(session_id, user_id, conversation_id)
        return self._execute(session_id=session_id, user_id=user_id, task_id=task_id,
                             goal=goal, plan=plan, history=history)

    def _register_conversation(
        self, session_id: str, user_id: str, conversation_id: str | None
    ) -> list[dict[str, Any]]:
        """D-376：落 conversation_id 并读取该会话历史（≤8 轮、≤6000 字，不含正文）。"""
        if not conversation_id:
            return []
        self.store.set_meta(session_id, "conversation_id", str(conversation_id))
        return self._load_history(str(conversation_id), str(user_id), session_id)

    def _load_history(
        self, conversation_id: str, user_id: str, session_id: str | None = None
    ) -> list[dict[str, Any]]:
        try:
            # 多取一些：最近 8 轮原样保留，更老的压成滚动摘要（D-379）
            sessions = self.store.recent_conversation_sessions(conversation_id, limit=32)
        except Exception:  # 历史是增强项：读不到就当没有
            return []
        sessions = [s for s in sessions if str(s.get("user_id")) == str(user_id)]
        recent_sessions, older_sessions = sessions[:8], sessions[8:]
        items: list[dict[str, Any]] = []
        budget = 6000
        for session in recent_sessions:
            artifact_raw = self.store.get_meta(session["id"], "artifact") or "{}"
            try:
                artifact = json.loads(artifact_raw)
            except Exception:
                artifact = {}
            summary = str(artifact.get("summary") or "")[:200]
            actions = []
            for action in (artifact.get("action_items") or [])[:5]:
                if not isinstance(action, dict):
                    continue
                actions.append(
                    {
                        "who": action.get("who"),
                        "what": action.get("what"),
                        "when": action.get("when"),
                        "source_task_id": action.get("source_task_id"),
                    }
                )
            entry = {
                "question": (self.store.get_meta(session["id"], "question") or "")[:200],
                "summary": summary,
                "action_items": actions,
                "material_ids": list(parse_material_ids(session.get("task_id"))),
            }
            size = len(entry["question"]) + len(summary) + sum(
                len(str(item.get("what") or "")) for item in actions
            )
            if size > budget and items:
                break
            budget -= size
            items.append(entry)
            if len(items) >= 8:
                break
        items.reverse()  # 时间正序，便于模型读懂"先问什么后问什么"
        client = getattr(getattr(self, "extract_actions_tool", None), "_client", None)
        summary = _roll_conversation_summary(
            self.store, client, older_sessions, user_id, session_id
        )
        if summary:
            items.insert(
                0,
                {
                    "question": "（更早的对话摘要）",
                    "summary": summary,
                    "action_items": [],
                    "material_ids": [],
                },
            )
        return items

    def execute_session(
        self, session_id: str, *, plan: Sequence[PlanStep] | None = None
    ) -> RunResult:
        """执行**已落库**的 queued 会话（P6-Agent 页：HTTP 先 202，后台线程跑这里）。

        已终态的会话直接按复用返回（不重复花钱）；不存在 → ``ValueError``。

        P0 多选（goal=ask）：材料 id 列表从会话行的 ``task_id`` 列解析，问题从 ``run_meta.question``
        读取——两者都是创建会话时写入的，重试时原样复用（不重新问用户）。
        """
        session = self.store.get_session(session_id)
        if session is None:
            raise ValueError(f"unknown session: {session_id}")
        if session["status"] in TERMINAL_STATUSES:
            return load_result(self.store, session, reused=True)
        goal = str(session["goal"])
        task_id = str(session["task_id"])
        material_ids: list[str] = []
        question = ""
        if goal == GOAL_ASK:
            material_ids = [str(value) for value in parse_material_ids(session["task_id"])]
            question = self.store.get_meta(session["id"], "question") or ""
            if not question:
                raise ValueError("ask session is missing question")
            if material_ids:  # 多选：1..5 条材料；为空 = D-381 自动检索会话
                task_id = material_ids[0]
        conversation_id = self.store.get_meta(session["id"], "conversation_id")
        hint_ids: list[str] = []
        if goal == GOAL_ASK:
            raw_hints = self.store.get_meta(session["id"], "hint_material_ids") or ""
            if raw_hints:
                try:
                    hint_ids = [str(value) for value in json.loads(raw_hints)]
                except ValueError:
                    hint_ids = []
        history = (
            self._load_history(conversation_id, str(session["user_id"]), session["id"])
            if conversation_id
            else []
        )
        return self._execute(
            session_id=session["id"],
            user_id=str(session["user_id"]),
            task_id=task_id,
            goal=goal,
            plan=plan,
            material_ids=material_ids,
            question=question,
            history=history,
            hint_material_ids=hint_ids,
        )

    # ---------------- execution ----------------

    def _execute(
        self,
        *,
        session_id: str,
        user_id: str,
        task_id: str,
        goal: str,
        plan: Sequence[PlanStep] | None,
        material_ids: Sequence[str] | None = None,
        question: str = "",
        history: list[dict[str, Any]] | None = None,
        hint_material_ids: Sequence[str] | None = None,
    ) -> RunResult:
        self.store.mark_running(session_id)
        ctx = RunContext(session_id=session_id, user_id=user_id, task_id=task_id, goal=goal)
        ctx.material_ids = [str(value) for value in (material_ids or [])]
        ctx.question = question
        ctx.history = list(history or [])
        ctx.hint_material_ids = [str(value) for value in (hint_material_ids or [])]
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
            if goal == GOAL_ASK:
                # 多选产物多一个 sources；用独立模型校验，单材料路径的 Artifact 形状不变
                ctx.artifact = revalidate_answer(ctx.artifact).model_dump()
            else:
                ctx.artifact = revalidate(ctx.artifact).model_dump()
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


def _roll_conversation_summary(store, client, older_sessions, user_id, session_id):
    """D-379：>8 轮时把更老轮次压成 <=300 字滚动摘要（LLM 一次；失败则不压缩）。"""
    if not older_sessions or client is None:
        return ""
    lines = []
    for session in older_sessions[:12]:
        question = (store.get_meta(session["id"], "question") or "").strip()
        artifact_raw = store.get_meta(session["id"], "artifact") or "{}"
        try:
            artifact = json.loads(artifact_raw)
        except Exception:
            artifact = {}
        summary = str(artifact.get("summary") or "").strip()
        if question or summary:
            lines.append("问：" + question[:80] + "\n答：" + summary[:120])
    if not lines:
        return ""
    prompt = (
        "把下面这些更早的对话压成不超过 300 字的中文摘要，保留：用户问过什么、"
        "涉及哪些材料 task_id、得出了什么结论、还有什么没确定。不要编造，不要加解释。\n\n"
        + "\n\n".join(lines)
    )
    try:
        anchor = older_sessions[0].get("task_id")
        parsed = parse_material_ids(anchor)
        if parsed:
            anchor = parsed[0]
        reply = client.chat(
            user_id=user_id,
            task_id=anchor,
            messages=[{"role": "user", "content": prompt}],
        )
        text = str(getattr(reply, "content", "") or "").strip()[:400]
    except Exception:
        return ""
    if text and session_id:
        store.set_meta(session_id, "conversation_summary", text)
    return text
