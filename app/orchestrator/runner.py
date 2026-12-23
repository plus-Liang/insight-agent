"""主干编排：问题/材料 → 计划 → 工具 → 产物 → 校验 → 交付（只服务「问材料（ask）」）。

状态机（写死）：``queued → running → succeeded/failed``。任何异常路径都会把会话
推进到 ``failed`` 并写明确 ``error_code``，绝不停在 ``running``。

幂等：同一个「材料 id 列表 + 问题指纹」已存在时直接返回同一 session（``reused=True``），
不再执行计划、不再调 A chat（step 与 llm_calls 都不增加）。

计划由 ``StepExecutionMixin._build_plan`` 按「选材料 / 不选材料」两条路径生成，
工具实现在 ``app.tools``（MCP 复用同一层），执行器强制 ≤6 步、单步 ≤60s、
整会话 ≤120s；任一步失败 → 该步/会话 ``failed``，不静默。

P6-C3：步骤执行层拆到 ``app.orchestrator.steps.StepExecutionMixin``（本类继承），
本模块只保留会话生命周期（幂等/状态机/预算/错误码映射/结果汇总），行为不变。
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable, Sequence

from app.a_client import AClientError, AInternalClient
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
from app.orchestrator.result import RunResult, load_result, meta_int
from app.orchestrator.session_contract import (
    GOAL_ASK,
    auto_key,
    material_key,
    parse_material_ids,
)
from app.orchestrator.steps import StepExecutionMixin, is_material_list_question
from app.orchestrator.query_plan import looks_like_correction
from app.orchestrator.store import TERMINAL_STATUSES, Store
from app.schema import SchemaError, revalidate_answer
from app.tools import AnswerQuestionTool, GetMaterialTool, ReportUsageTool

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
    ) -> None:
        self.store = store
        self.client = client
        self.materials_client = materials_client
        # 工具是唯一实现层；编排只负责计划/状态/落库，不再内联 A 调用。
        # D-381：materials_client 由调用方注入（CLI 用真 A，测试用 fake），
        # 未注入时「不选材料」的自动检索不可用。
        self.get_material_tool = GetMaterialTool(client)
        # P0 多选：一次问答（1..5 条材料的结构化上下文）。
        self.answer_question_tool = AnswerQuestionTool(client)
        self.report_usage_tool = ReportUsageTool(store)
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
        question: str,
        material_ids: Sequence[int | str] | None = None,
        plan: Sequence[PlanStep] | None = None,
        attempt: int = 1,
        conversation_id: str | None = None,
    ) -> RunResult:
        """幂等执行一次「问材料」会话；返回可交付的结果（不打印、不写正文）。

        幂等键 = 材料 id 列表 + 问题指纹（或自动检索键）+ ``attempt``。
        ``material_ids`` 为空表示按问题自动检索材料。
        """
        ids = [str(value) for value in (material_ids or [])]
        text = (question or "").strip()
        if not text:
            raise ValueError("question is required")
        user_id = str(user_id)
        key = (
            material_key([int(value) for value in ids], text, conversation_id)
            if ids
            else auto_key(text, conversation_id=conversation_id)
        )
        # D-420：列表型问题每次都重新算（材料集合随时会变），不复用旧会话
        if not ids and is_material_list_question(text):
            key = key + ":list:" + uuid.uuid4().hex[:8]
        if looks_like_correction(text):
            key = key + ":corr:" + uuid.uuid4().hex[:8]
        task_id = ids[0] if ids else ""

        self.store.init()
        existing = self.store.find_by_key(user_id, key, GOAL_ASK, attempt=attempt)
        if existing is not None:
            self._touch_reused(existing)
            return load_result(self.store, existing, reused=True)

        session_id = uuid.uuid4().hex
        session, created = self.store.create_session(
            session_id, user_id, key, GOAL_ASK, attempt=attempt
        )
        if not created:
            # 并发同键：另一个进程先插入，直接复用（不再调 A）
            self._touch_reused(session)
            return load_result(self.store, session, reused=True)
        self.store.set_meta(session_id, "question", text)
        if ids:
            self.store.set_meta(session_id, "material_ids", json.dumps(ids))
        history = self._register_conversation(session_id, user_id, conversation_id)
        return self._execute(
            session_id=session_id,
            user_id=user_id,
            task_id=task_id,
            goal=GOAL_ASK,
            plan=plan,
            material_ids=ids,
            question=text,
            history=history,
        )

    def _touch_reused(self, session: dict[str, Any]) -> None:
        """D-414：复用会话时刷新 last_used_at，让"上次那个会"取到最近真正用过的材料。"""
        touch = getattr(self.store, "touch_last_used", None)
        if touch is None:
            return
        try:
            touch(str(session.get("id") or ""))
        except Exception:  # pragma: no cover - 软提示，失败不影响回答
            pass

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
            entry = {
                "question": (self.store.get_meta(session["id"], "question") or "")[:200],
                "summary": summary,
                "material_ids": list(parse_material_ids(session.get("task_id"))),
            }
            size = len(entry["question"]) + len(summary)
            if size > budget and items:
                break
            budget -= size
            items.append(entry)
            if len(items) >= 8:
                break
        items.reverse()  # 时间正序，便于模型读懂"先问什么后问什么"
        client = getattr(self, "client", None)
        summary = _roll_conversation_summary(
            self.store, client, older_sessions, user_id, session_id
        )
        if summary:
            items.insert(
                0,
                {
                    "question": "（更早的对话摘要）",
                    "summary": summary,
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
            self._touch_reused(session)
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
    ) -> RunResult:
        self.store.mark_running(session_id)
        ctx = RunContext(session_id=session_id, user_id=user_id, task_id=task_id, goal=goal)
        ctx.material_ids = [str(value) for value in (material_ids or [])]
        # D-415：勾选材料 = 硬过滤（只读这几份）；回答里要注明边界
        ctx.selected_by_user = bool(ctx.material_ids)
        ctx.question = question
        ctx.history = list(history or [])
        start = self._now()
        executed = 0
        try:
            # D-427：查询理解在计划构建/检索之前完成；规则完整时不调模型。
            self._ensure_query_plan(ctx)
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
            ctx.artifact = revalidate_answer(ctx.artifact).model_dump()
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
        self.store.finish(session_id, "succeeded")
        self.log.info(
            "session_succeeded",
            extra={
                "session_id": session_id,
                "goal": goal,
                "steps": executed,
                "llm_calls": ctx.llm_calls,
                "tokens": ctx.total_tokens,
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
