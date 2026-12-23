"""步骤执行层：``runner.py`` 的计划构建与单步执行（只服务「问材料（ask）」）。

职责：ask 的两条计划（选材料 / 不选材料 → 自动检索）的构建、单步计时/落库/异常映射，
以及各步骤本身。``Orchestrator`` 以 mixin 方式继承这些方法，对外入口仍是
``app.orchestrator.runner.Orchestrator``；本模块不持有会话状态，也不改变
``queued → running → succeeded/failed`` 状态机。
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from typing import Any, Callable

from app.a_client import AClientError
from app.retrieval.hybrid import hybrid_rank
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
from app.orchestrator.query_plan import (
    QueryPlan,
    QueryPlanError,
    build_query_plan_messages,
    looks_like_correction,
    parse_llm_query_plan,
    query_plan_mode,
)
from app.orchestrator.store import Store
from app.orchestrator.timefilter import (
    TZ,
    TimeWindow,
    parse_iso_moment,
    parse_time_window,
    strip_time_phrase,
)
from app.retrieval.index import MaterialIndex
from app.schema import SchemaError
from app.tools import (
    AnswerQuestionSchemaError,
    AnswerQuestionTool,
    GetMaterialTool,
    ReportUsageTool,
)

#: D-384 纯寒暄/自我介绍式整句（整句匹配，不做子串判断，避免误挡真实问题）。
_CHAT_ONLY = re.compile(
    r"(你好|您好|hi|hello|嗨|在吗|在不在|谢谢|多谢|感谢|好的|收到|ok|嗯+|哈哈+|拜拜|再见|"
    r"你是谁|你能做什么|你叫什么|早上好|晚上好|辛苦了|吃了吗)"
    r"[!！。.~～\s,，、?？]*",
    re.IGNORECASE,
)

#: 命中这些词基本必然是"查材料/办事"，无需再花一次模型调用。
_TASK_KEYWORDS = (
    "材料", "会议", "纪要", "待办", "结论", "复盘", "周会", "例会", "开会",
    "行动项", "谁负责", "上次", "上个月", "上周", "那份", "这份", "总结",
    "讨论", "安排", "截止", "跟进", "项目", "风险", "deadline",
)

#: 长句基本都在说事（闲聊很少这么长）；只有短且无信号的句子才调模型判定。
_LONG_QUESTION = 15

#: D-390：纯指代提问的识别与"最近会话材料"取几条。
_ANAPHORA_PATTERN = re.compile(r"(那个|那份|那篇|那次|那回|上次|上回|刚才|刚刚|之前那个|这件事|那件事|它)")
_ANAPHORA_RECENT_MATERIALS = 3

#: D-406：问题指向"这一段/这里/这句"，需要取命中处前后连续原文，而不是分散片段。
_WINDOW_PATTERN = re.compile(r"(这段|这一段|这里|这句|这一句|刚才那段|刚才那句|这段录音|这分钟|前面那段|后面那段)")
_WINDOW_WORD = re.compile(r"(这段|这一段|这里|这句|这一句|刚才那段|刚才那句|这段录音|这分钟|前面那段|后面那段|讲了什么|说了什么|什么意思|是什么|讲了啥|说了啥)")
_WINDOW_RADIUS = 3
#: D-411：相关性闸一次最多看多少条候选（语义兜底给 20 条，闸要能看到全部）
GATE_MAX_CANDIDATES = 20


def _looks_like_window_question(question: str) -> bool:
    """问题是否在指"这一段"（决定要不要取连续窗口而不是固定片段）。"""
    return bool(_WINDOW_PATTERN.search(question or ""))


#: D-413：泛化问法——"该怎么办/是什么原因"这类问题没有具体对象，闸按"主题相关"判定。
_GENERAL_PATTERN = re.compile(
    r"(该怎么办|怎么办|怎么处理|如何处理|如何解决|怎么解决|是什么原因|要注意什么|"
    r"有哪些|该怎么|怎么才能|是什么问题)"
)
#: D-420：用户在问"有哪些材料/录音"（列表型问题），不该走内容检索。
_MATERIAL_LIST_PATTERN = re.compile(
    r"^(?:今天|昨天|本周|上周|这个月|上个月|最近)?\s*(?:都|一共|总共)?\s*(?:录了|录过|有)?\s*"
    r"(?:有哪些|有什么|哪些)\s*(?:材料|录音|笔记)[？?。.!！]?$"
)


def is_material_list_question(question: str) -> bool:
    """D-420：是否为"有哪些材料/录音"这类列表型问题。"""
    return bool(_MATERIAL_LIST_PATTERN.match((question or "").strip()))
_GENERAL_GATE_HINT = (
    "补充判定：用户问题本身很泛（没有点明具体对象），此时按「主题相关」判断——"
    "只要材料讨论的对象/领域和问题所指的一致，就保留（不必直接给出答案）。\n"
)


def _looks_general_question(question: str) -> bool:
    """问题是否是"泛化问法"（决定闸要不要放宽到主题相关）。"""
    return bool(_GENERAL_PATTERN.search(question or ""))


#: D-414：问题里直呼材料编号（"927 和 928" / "930 里有没有提到预算"），直接当指定材料。
_EXPLICIT_ID_PATTERNS = (
    re.compile(r"材料\s*#?\s*(\d{2,6})"),
    re.compile(r"(\d{3,6})\s*(?:和|与|跟|、|及)\s*(\d{3,6})"),
    re.compile(r"(\d{3,6})\s*(?:里|中)"),
)

#: D-427：查询理解用的确定性信号；只是识别"需要 LLM"，不在这里替模型下结论。
_PARTIAL_TIME_PATTERN = re.compile(
    r"(上上周|上上个月|上周|本周|这周)?(?:周|星期)[一二三四五六日天]|"
    r"前天|大前天|前阵子|前段时间|前不久|开会那天|那天|上上周|上上个月|"
    r"下周|下个月|明年|明天|后天|去年"
)
_MIXED_PATTERN = re.compile(r"(另外|还有|顺便|以及|同时|然后|先.*再)")
#: 时间线索：解析失败但看起来像时间，需要 LLM 或澄清，不能静默当"没有时间"。
_TIME_HINT_PATTERN = re.compile(
    r"(前阵子|前段时间|前不久|开会那天|那天|前天|大前天|上上周|上上个月|"
    r"下周|下个月|明年|明天|后天|去年|周[一二三四五六日天]|星期[一二三四五六日天])"
)
_AUTO_WINDOW = object()


def _explicit_material_ids(question: str, by_id: dict[str, dict[str, Any]]) -> list[str]:
    """从问题里认出用户点名的材料 id（只认该用户真实存在的材料，最多 5 个）。"""
    found: list[str] = []
    text = question or ""
    for pattern in _EXPLICIT_ID_PATTERNS:
        for match in pattern.finditer(text):
            for value in match.groups():
                if value and value in by_id and value not in found:
                    found.append(value)
    return found[:5]


_EMBEDDER: Any = None  # None=未初始化；False=不可用；否则为 LocalEmbedder


def _get_embedder() -> Any:
    """D-408：进程内单例本地句向量；模型文件不在/加载失败 → None（语义兜底自动跳过）。"""
    global _EMBEDDER
    if _EMBEDDER is None:
        try:
            from app.retrieval.local_embed import LocalEmbedder

            candidate = LocalEmbedder()
            _EMBEDDER = candidate if candidate.available else False
        except Exception:  # pragma: no cover - 环境缺依赖时静默降级
            _EMBEDDER = False
    return None if _EMBEDDER is False else _EMBEDDER

#: "最近一次"式指代（没有实词线索）：直接取最近用过的材料，不再花一次模型判定。
_LATEST_ANAPHORA = re.compile(r"(上次|上回|刚才|刚刚)")
_LATEST_MAX_CHARS = 12

#: 判断"有没有实词线索"时用的关键词（把时间指代词本身排除，否则"上次那个会"永远算有线索）。
_CONTENT_KEYWORDS = tuple(word for word in _TASK_KEYWORDS if word not in ("上次", "上个月", "上周"))


def _looks_anaphoric(question: str) -> bool:
    """问题里是否带指代词（"上次那个会"）。只做粗筛：短句 + 命中指代词即可。"""
    text = (question or "").strip()
    if not text or len(text) > 40:
        return False
    return bool(_ANAPHORA_PATTERN.search(text))


def _is_latest_anaphora(question: str) -> bool:
    """"上次那个会说了什么"这类**没有实词线索**的最近指代：直接按"最近用过的材料"回答。

    带材料关键词（复盘/待办/结论…）或句子偏长时不算——那种要交给相关性闸在候选里挑。
    """
    text = (question or "").strip()
    if not text or len(text) > _LATEST_MAX_CHARS:
        return False
    if any(word in text for word in _CONTENT_KEYWORDS):
        return False
    return bool(_LATEST_ANAPHORA.search(text))


#: P1 长期记忆：全库材料清单很短一段时间内复用，避免每问一次都翻 10 页。
#: 设 0 关闭（当次进程内不缓存）；默认 60 秒——足够覆盖"连问几句"的场景，
#: 又不至于让刚做完的纪要长时间查不到。
_MATERIALS_CACHE_TTL_S = float(os.environ.get("AGENT_MATERIALS_CACHE_TTL_S", "60") or 0)

#: 缓存键包含客户端对象本身（按身份哈希），测试/多实例之间不会互相串数据。
_MATERIALS_CACHE: dict[tuple[int, str], tuple[float, list[dict[str, Any]]]] = {}


class StepExecutionMixin:
    """步骤执行能力；宿主需提供 store/log/工具实例/时钟与预算字段。"""

    store: Store
    log: Any
    _now: Callable[[], float]
    max_steps: int
    step_timeout_s: float
    client: Any
    materials_client: Any
    get_material_tool: GetMaterialTool
    answer_question_tool: AnswerQuestionTool
    report_usage_tool: ReportUsageTool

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

    # ---------------- ask 计划（选材料 / 不选材料两条路径） ----------------

    def _build_plan(self, ctx: RunContext) -> list[PlanStep]:
        if not ctx.material_ids:
            # D-381：用户没选材料 → 先按问题检索候选，再走同一套加载/问答
            return [
                PlanStep(1, "retrieve_materials", (), self._step_retrieve_materials),
                PlanStep(2, "load_materials", (1,), self._step_load_materials),
                PlanStep(3, "answer_question", (2,), self._step_answer_question),
                PlanStep(4, "report_usage", (3,), self._step_report_usage),
            ]
        # P0 多选：读 1..5 条材料（每条一次 A 只读调用）→ 一次带来源的问答 → 记账。
        return [
            PlanStep(1, "load_materials", (), self._step_load_materials),
            PlanStep(2, "answer_question", (1,), self._step_answer_question),
            PlanStep(3, "report_usage", (2,), self._step_report_usage),
        ]

    # ---------------- D-427 查询理解（规则优先 / LLM 兜底） ----------------

    def _rule_query_plan(self, ctx: RunContext) -> QueryPlan:
        """确定性规则先给完整计划；不确定的原因留给 _ensure_query_plan 决定是否调 LLM。"""
        text = (ctx.question or "").strip()
        selected = tuple(str(value) for value in ctx.material_ids)

        if selected:
            has_time = (
                parse_time_window(text) is not None
                or bool(_PARTIAL_TIME_PATTERN.search(text))
                or bool(_TIME_HINT_PATTERN.search(text))
            )
            if has_time:
                label = (parse_time_window(text).label if parse_time_window(text) else "问题里的时间")
                return QueryPlan(
                    intent="clarify",
                    scope_mode="selected",
                    material_ids=selected,
                    rewritten_query="",
                    clarify_question=(
                        f"你勾选了 {len(selected)} 份材料，但问题里带了时间「{label}」。"
                        "要只看勾选的材料，还是按时间筛？"
                    ),
                    source="rule",
                    complete=True,
                    reason="selected_time_conflict",
                )
            if looks_like_correction(text):
                return QueryPlan(
                    intent="answer",
                    scope_mode="selected",
                    material_ids=selected,
                    is_correction=True,
                    rewritten_query=text,
                    source="rule",
                    complete=False,
                    reason="correction",
                )
            return QueryPlan(
                intent="answer",
                scope_mode="selected",
                material_ids=selected,
                rewritten_query=text,
                source="rule",
                complete=True,
            )

        if len(text) < 2:
            return QueryPlan(
                intent="clarify",
                rewritten_query="",
                clarify_question="这句我还没太明白：你是想查材料里的什么吗？说具体点我就能找～",
                source="rule",
                complete=True,
                reason="unclear",
            )
        if _CHAT_ONLY.fullmatch(text):
            return QueryPlan(intent="chat", rewritten_query="", source="rule", complete=True)

        if is_material_list_question(text):
            return QueryPlan(
                intent="list",
                time_window=parse_time_window(text),
                scope_mode="auto",
                rewritten_query=strip_time_phrase(text) or text,
                source="rule",
                complete=True,
            )

        correction = looks_like_correction(text)
        partial_time = bool(_PARTIAL_TIME_PATTERN.search(text))
        window = None if partial_time else parse_time_window(text)
        unknown_time = partial_time or (
            window is None and bool(_TIME_HINT_PATTERN.search(text))
        )
        list_cue = bool(
            re.search(r"(有哪些|哪些|有什么|列出|清单).*(材料|录音|笔记)|(材料|录音|笔记).*(有哪些|哪些|有什么)", text)
        )
        mixed = list_cue and bool(_MIXED_PATTERN.search(text))
        explicit = any(pattern.search(text) for pattern in _EXPLICIT_ID_PATTERNS)
        task_signal = (
            any(word in text for word in _TASK_KEYWORDS)
            or len(text) >= _LONG_QUESTION
            or _looks_anaphoric(text)
            or explicit
        )
        rewritten = strip_time_phrase(text) or text

        if correction:
            return QueryPlan(
                intent="answer",
                time_window=window,
                scope_mode="auto",
                is_correction=True,
                rewritten_query=rewritten,
                source="rule",
                complete=False,
                reason="correction",
            )
        if unknown_time:
            return QueryPlan(
                intent="answer",
                time_window=None,
                scope_mode="auto",
                rewritten_query=rewritten,
                source="rule",
                complete=False,
                reason="time_ambiguous",
            )
        if mixed:
            return QueryPlan(
                intent="answer",
                time_window=window,
                scope_mode="auto",
                rewritten_query=rewritten,
                source="rule",
                complete=False,
                reason="mixed",
            )
        if not task_signal:
            return QueryPlan(
                intent="answer",
                time_window=window,
                scope_mode="auto",
                rewritten_query=rewritten,
                source="rule",
                complete=False,
                reason="short_ambiguous",
            )
        return QueryPlan(
            intent="answer",
            time_window=window,
            scope_mode="auto",
            rewritten_query=rewritten,
            source="rule",
            complete=True,
        )

    def _query_plan_anchor(self, ctx: RunContext, selected: tuple[str, ...]) -> str | None:
        """给 A /chat 找一个归属当前用户的有效任务锚点；找不到就不调模型。"""
        if selected:
            return selected[0]
        client = getattr(self, "materials_client", None)
        if client is None:
            return None
        try:
            items = self._fetch_all_materials(client, ctx.user_id)
        except Exception:
            return None
        for item in items or []:
            if not isinstance(item, dict):
                continue
            task_id = str(item.get("task_id") or "").strip()
            if task_id.isdigit():
                return task_id
        return None

    def _llm_query_plan(self, ctx: RunContext, rule: QueryPlan) -> QueryPlan:
        client = getattr(self, "client", None)
        if client is None:
            raise RuntimeError("no client for query plan")
        selected = tuple(str(value) for value in ctx.material_ids)
        anchor = self._query_plan_anchor(ctx, selected)
        if not anchor:
            raise RuntimeError("no owned task anchor for query plan")
        messages = build_query_plan_messages(
            question=ctx.question,
            now=datetime.now(TZ),
            recent_turns=list(ctx.history or [])[-3:],
            selected_ids=selected,
            reason=rule.reason,
        )
        timeout = float(os.environ.get("AGENT_QUERY_PLAN_TIMEOUT_S", "8") or 8)
        max_tokens = int(os.environ.get("AGENT_QUERY_PLAN_MAX_TOKENS", "600") or 600)
        threshold = float(os.environ.get("AGENT_QUERY_PLAN_MIN_CONFIDENCE", "0.65") or 0.65)
        plan = None
        for attempt in range(2):
            reply = client.chat(
                user_id=ctx.user_id,
                task_id=anchor,
                messages=messages,
                max_tokens=max(1, min(8192, max_tokens)),
                temperature=0.0,
                timeout=max(0.5, timeout),
            )
            ctx.llm_calls += 1
            ctx.total_tokens += reply.total_tokens
            try:
                plan = parse_llm_query_plan(
                    reply.content,
                    question=ctx.question,
                    selected_ids=selected,
                    now=datetime.now(TZ),
                    min_confidence=0.0,
                    rule_is_correction=rule.is_correction,
                )
                break
            except QueryPlanError as exc:
                if attempt == 0:
                    # 仅对结构/解析失败补一次；429/超时等异常在 client.chat 处已抛出，不重试
                    messages = messages + [
                        {"role": "assistant", "content": reply.content[:4000]},
                        {
                            "role": "user",
                            "content": (
                                "上一次输出未通过结构校验（" + str(exc)[:120] + "）。"
                                "请严格按 system 的 JSON 结构重新输出，只输出 JSON。"
                            ),
                        },
                    ]
                    continue
                raise
        if plan is None:
            raise RuntimeError("query plan parse failed")
        if plan.confidence < threshold and plan.intent not in ("clarify", "chat"):
            return QueryPlan(
                intent="clarify",
                scope_mode=plan.scope_mode,
                material_ids=plan.material_ids,
                is_correction=plan.is_correction,
                rewritten_query="",
                confidence=plan.confidence,
                clarify_question="我还没把握完全理解你的问题；你想查哪份材料、哪个时间段，或直接说材料里的什么事？",
                source="llm",
                complete=True,
                reason="low_confidence",
            )
        return plan

    def _fallback_query_plan(self, ctx: RunContext, plan: QueryPlan) -> QueryPlan:
        """LLM 未启用/失败时的确定性兜底；不把不完整计划当已理解。"""
        if plan.complete:
            return plan
        reason = plan.reason
        selected = tuple(str(value) for value in ctx.material_ids)
        if reason == "time_ambiguous":
            return QueryPlan(
                intent="clarify",
                scope_mode=plan.scope_mode,
                material_ids=plan.material_ids,
                is_correction=plan.is_correction,
                clarify_question="你想查哪个时间段？可以说今天/最近一周/上个月，或选全部。",
                source="fallback",
                complete=True,
                reason=reason,
            )
        if reason == "mixed":
            return QueryPlan(
                intent="clarify",
                scope_mode=plan.scope_mode,
                material_ids=plan.material_ids,
                clarify_question="你是想先列材料，还是问材料里的内容？",
                source="fallback",
                complete=True,
                reason=reason,
            )
        if reason == "correction" and not (plan.time_window or selected):
            return QueryPlan(
                intent="clarify",
                scope_mode=plan.scope_mode,
                material_ids=plan.material_ids,
                is_correction=True,
                clarify_question="你想改成查哪一份材料、哪个时间段？说一个具体范围我就重新查。",
                source="fallback",
                complete=True,
                reason=reason,
            )
        # short_ambiguous / correction（有时间或已选材料）：保留答案路径，但不复用旧会话。
        return QueryPlan(
            intent="answer",
            time_window=plan.time_window,
            scope_mode=plan.scope_mode,
            material_ids=plan.material_ids,
            is_correction=plan.is_correction,
            rewritten_query=plan.rewritten_query or (ctx.question or ""),
            source="fallback",
            complete=True,
            reason=reason,
        )

    def _apply_query_plan(self, ctx: RunContext, plan: QueryPlan) -> None:
        if plan.intent == "chat":
            ctx.artifact = {
                "summary": "我呀，只负责从你的材料里找答案～ 想查哪份材料、哪件事，直接说就行。",
                "notes": [],
                "sources": [],
            }
            return
        if plan.intent == "clarify":
            ctx.artifact = {
                "summary": plan.clarify_question or "这句我还没太明白，能再说具体点吗？",
                "notes": [],
                "sources": [],
            }
            return
        if plan.time_window is not None:
            ctx.time_window = plan.time_window.label
        if plan.rewritten_query:
            ctx.question = plan.rewritten_query

    def _ensure_query_plan(self, ctx: RunContext) -> QueryPlan:
        """在检索/回答之前准备 QueryPlan；规则完整时零新增模型调用。"""
        existing = getattr(ctx, "query_plan", None)
        if isinstance(existing, QueryPlan):
            return existing
        original_question = ctx.question or ""
        rule = self._rule_query_plan(ctx)
        plan = rule
        if not rule.complete and query_plan_mode() == "hybrid":
            try:
                plan = self._llm_query_plan(ctx, rule)
            except Exception as exc:  # 查询理解失败不能拖垮已能工作的规则链路
                self.log.warning(
                    "query_plan_llm_failed",
                    extra={
                        "session_id": ctx.session_id,
                        "error": type(exc).__name__,
                        "detail": str(exc)[:200],
                        "reason": rule.reason,
                    },
                )
                plan = rule
        if not plan.complete:
            plan = self._fallback_query_plan(ctx, plan)
        ctx.query_plan = plan
        self._apply_query_plan(ctx, plan)
        trace = plan.to_trace()
        trace["original_question"] = original_question[:200]
        try:
            setter = getattr(getattr(self, "store", None), "set_meta", None)
            if setter is not None:
                setter(ctx.session_id, "query_plan", json.dumps(trace, ensure_ascii=False))
        except Exception:  # pragma: no cover - 观测失败不影响回答
            pass
        try:
            self.log.info("query_plan", extra={"session_id": ctx.session_id, "plan": trace})
        except Exception:
            pass
        return plan

    def _step_retrieve_materials(self, ctx: RunContext) -> StepOutcome:
        """D-381：不选材料时按问题检索候选（BM25 over 最近 50 份），无命中则取最近 5 份。"""
        if ctx.artifact is not None:
            return StepOutcome()
        plan = self._ensure_query_plan(ctx)
        if ctx.artifact is not None:
            return StepOutcome()
        client = getattr(self, "materials_client", None)
        if client is None:
            raise ToolFailureError("materials client unavailable")
        intent = plan.intent
        items = self._fetch_all_materials(client, ctx.user_id)
        if not items:
            self._mark_no_materials(ctx)
            return StepOutcome()
        # D-404：问题里带时间短语（"上个月那个会"）→ 先按材料时间筛，再检索
        filtered, window_label, window_count = self._apply_time_window(
            ctx, items, window=plan.time_window
        )
        if filtered is None:
            return StepOutcome()  # 时间窗内没有材料：已写入说明性产物
        items = filtered
        index = MaterialIndex()
        index.build(items)
        by_id = {str(item.get("task_id")): item for item in items}
        question_grams = self._query_grams(ctx.question)
        # D-407：检索轨迹（意图/时间窗/BM25 命中/闸结果/最终材料），落 run_meta 供排障
        trace: dict[str, Any] = {
            "question": (ctx.question or "")[:200],
            "intent": intent,
            "time_window": window_label,
            "materials_total": len(items),
            "bm25_top": [],
            "gate": None,
            "anaphora": None,
            "semantic_fallback": False,
            "final_ids": [],
        }

        # D-420：列表型问题（"今天有哪些材料"）直接列材料，不做内容检索/不调模型
        if plan.intent == "list" or is_material_list_question(ctx.question):
            listed = self._material_list_artifact(items)
            ctx.artifact = listed["artifact"]
            ctx.material_ids = listed["ids"]
            trace["final_ids"] = list(listed["ids"])
            trace["material_list"] = True
            self._record_trace(ctx, trace)
            self.log.info(
                "material_list_answered",
                extra={"session_id": ctx.session_id, "materials": len(listed["ids"])},
            )
            return StepOutcome()

        def matched_ids(hits: list[Any]) -> list[str]:
            trace["bm25_top"] = [
                {"task_id": str(hit.task_id), "score": round(float(hit.score), 3)}
                for hit in hits[:8]
            ]
            candidates = []
            for hit in hits:
                item = by_id.get(str(hit.task_id))
                if item is not None:
                    candidates.append(item)
            if not candidates:
                return []
            selected = self._select_relevant(ctx, candidates)
            trace["gate"] = "skipped" if selected is None else selected
            if selected is not None:
                return selected  # [] 表示"判定为都不相关"，不再兜底
            # 判定失败（None）时的确定性兜底：只保留 BM25 排名最高、且与问题至少共享
            # 一个 2-gram 的那一条。宁少不多——多给的无关材料会把回答带偏
            # （D-386：旧规则"≥2 个 2-gram"曾把与问题无关的材料 103 选成唯一来源）。
            for item in candidates:
                if self._material_matches(question_grams, item):
                    return [str(item.get("task_id"))]
            return []

        ids: list[str] = []
        # D-414：问题里直呼材料编号（"927 和 928" / "930 里有没有提到预算"）→ 直接指定材料，
        # 不再让 BM25/闸去猜（否则对比题只给一份、否定题会走成"没找到"）。
        explicit_ids = _explicit_material_ids(ctx.question, by_id)
        if explicit_ids:
            ids = explicit_ids
            trace["explicit_ids"] = explicit_ids
            self.log.info(
                "explicit_materials",
                extra={"session_id": ctx.session_id, "materials": len(ids)},
            )
        # D-390：纯指代提问（"上次那个会""刚才那份"）没有可检索的实词，BM25 只会撞到无关
        # 材料。先把「最近几次对话用过的材料」交给同一个相关性闸去指认；闸挑不出来再走全库检索。
        if not ids and _looks_anaphoric(ctx.question):
            recent = self._recent_material_ids(ctx, limit=_ANAPHORA_RECENT_MATERIALS)
            candidates = [by_id[task] for task in recent if task in by_id]
            if candidates:
                if _is_latest_anaphora(ctx.question):
                    # "上次那个会说了什么"：没有实词可检索，最贴近用户直觉的就是最近一次
                    ids = [str(candidates[0].get("task_id"))]
                    trace["anaphora"] = "latest"
                    self.log.info(
                        "anaphora_latest",
                        extra={"session_id": ctx.session_id, "material": ids[0]},
                    )
                else:
                    picked = self._select_relevant(ctx, candidates)
                    if picked:
                        ids = picked
                        trace["anaphora"] = "gate"
                        self.log.info(
                            "anaphora_resolved",
                            extra={"session_id": ctx.session_id, "materials": len(ids)},
                        )
        if not ids:
            ids = matched_ids(index.search(ctx.question, limit=8))
        if not ids:
            # D-408/D-411：BM25 零命中、或 BM25 候选被闸全否时，用本地向量再召回一次；
            # 语义候选从 8 提到 20，并与 BM25 前 8 合并后一起交给闸（B 方案）。
            bm25_candidates = [
                by_id[str(hit.task_id)] for hit in index.search(ctx.question, limit=8)
                if str(hit.task_id) in by_id
            ]
            ids = self._semantic_fallback(
                ctx, index, items, trace, extra_candidates=bm25_candidates
            )
        if not ids:
            trace["final_ids"] = []
            self._record_trace(ctx, trace)
            # R2：不再用"最近 N 份"兜底，明确说没找到；带时间窗时说明"筛了多少份"
            if window_label:
                self._mark_no_match_in_window(ctx, window_label, window_count)
            else:
                self._mark_no_materials(ctx)
            return StepOutcome()
        ctx.material_ids = ids
        trace["final_ids"] = list(ids)
        self._record_trace(ctx, trace)
        # 自动检索会话没有"当前任务"锚点：用命中的第一条材料当锚点（回答工具的 task_id）
        ctx.task_id = ids[0]
        # D-390：把这次实际用到的材料记进 session 元数据，下一轮"上次那个会"才有得指认
        self._remember_materials(ctx, ids)
        self.log.info(
            "auto_retrieved", extra={"session_id": ctx.session_id, "materials": len(ids)}
        )
        return StepOutcome()

    def _material_list_artifact(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        """D-420：列表型问题 → 直接列材料（最多 10 份），不检索、不调模型。"""
        ordered = sorted(
            items,
            key=lambda item: str(item.get("created_at") or item.get("updated_at") or ""),
            reverse=True,
        )[:10]
        lines: list[str] = []
        ids: list[str] = []
        for item in ordered:
            task_id = str(item.get("task_id"))
            ids.append(task_id)
            moment = parse_iso_moment(item.get("created_at")) or parse_iso_moment(
                item.get("updated_at")
            )
            when = moment.strftime("%m月%d日 %H:%M") if moment else "时间未知"
            title = str(item.get("title") or f"材料 #{task_id}")
            snippet = str(item.get("summary") or "").strip()
            if len(snippet) > 60:
                snippet = snippet[:60] + "…"
            line = f"- {when} 材料 #{task_id}《{title}》"
            lines.append(line + (f"——{snippet}" if snippet else ""))
        total = len(items)
        summary = f"共 {total} 份材料" + (
            "（按时间倒序，最多列 10 份）：\n" + "\n".join(lines) if lines else "。"
        )
        artifact = {
            "summary": summary,
            "notes": [],
            "sources": [{"task_id": task_id, "turn": None, "quote": None} for task_id in ids],
        }
        return {"artifact": artifact, "ids": ids}

    def _record_trace(self, ctx: RunContext, trace: dict[str, Any]) -> None:
        """D-407：检索轨迹落 run_meta + 日志（只读排查用，不含正文）。"""
        try:
            self.log.info(
                "retrieval_trace",
                extra={"session_id": ctx.session_id, "trace": trace},
            )
        except Exception:  # pragma: no cover - 日志失败不影响主链路
            pass
        setter = getattr(getattr(self, "store", None), "set_meta", None)
        if setter is None:
            return
        try:
            setter(ctx.session_id, "retrieval_trace", json.dumps(trace, ensure_ascii=False))
        except Exception:  # pragma: no cover
            pass

    def _semantic_fallback(
        self,
        ctx: RunContext,
        index: MaterialIndex,
        items: list[dict[str, Any]],
        trace: dict[str, Any],
        *,
        extra_candidates: list[dict[str, Any]] | None = None,
    ) -> list[str]:
        """D-408/D-411：BM25 没给出结果时，用本地向量再召回一次（B 方案）。

        触发条件：BM25 零命中，**或** BM25 候选被相关性闸全否（原来只在零命中时跑）。
        候选：语义前 20 ∪ 传入的 BM25 前 8（去重、保序、总上限 20），一起交给闸；
        代价是一次本地推理（有 LRU 缓存）；模型不可用/异常一律跳过，不影响原逻辑。
        """
        embedder = _get_embedder()
        if embedder is None or not items:
            return []
        try:
            hits = index.search(ctx.question, limit=max(1, len(items)))
            # D-412：闸已否掉 BM25 候选时，BM25 分数没有信息量 → 纯语义排序；
            # 零命中触发时保持原来的混合权重。
            weights = (
                {"bm25_weight": 0.0, "vector_weight": 1.0}
                if extra_candidates
                else {}
            )
            result = hybrid_rank(
                question=ctx.question,
                items=items,
                hits=hits,
                embedder=embedder,
                **weights,
            )
        except Exception as exc:  # pragma: no cover - 防御：检索不能因为向量而挂
            self.log.warning(
                "semantic_fallback_failed",
                extra={"session_id": ctx.session_id, "error": type(exc).__name__},
            )
            return []
        candidates: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in list(result.candidates or [])[:20] + list(extra_candidates or []):
            if not isinstance(item, dict):
                continue
            key = str(item.get("task_id"))
            if key in seen:
                continue
            seen.add(key)
            candidates.append(item)
            if len(candidates) >= 20:
                break
        if not candidates:
            return []
        picked = self._select_relevant(ctx, candidates)
        trace["semantic_fallback"] = True
        trace["semantic_trigger"] = "gate_rejected" if extra_candidates else "zero_hit"
        trace["semantic_candidates"] = [str(item.get("task_id")) for item in candidates]
        # 兜底这一轮的闸结果单独记（trace["gate"] 是第一轮 BM25 候选的判定，容易看混）
        trace["semantic_gate"] = picked if picked is not None else "skipped"
        if not picked:
            return []
        self.log.info(
            "semantic_fallback_used",
            extra={"session_id": ctx.session_id, "materials": len(picked)},
        )
        return picked

    def _remember_materials(self, ctx: RunContext, ids: list[str]) -> None:
        """把本次实际检索到的材料 id 写入会话元数据（供 D-390 的跨会话指代使用）。"""
        store = getattr(self, "store", None)
        setter = getattr(store, "set_meta", None)
        if setter is None:
            return
        try:
            setter(ctx.session_id, "material_ids", json.dumps([str(value) for value in ids]))
        except Exception:  # pragma: no cover - 写元数据失败不影响本轮回答
            pass

    def _apply_time_window(
        self,
        ctx: RunContext,
        items: list[dict[str, Any]],
        window: TimeWindow | None | object = _AUTO_WINDOW,
    ) -> tuple[list[dict[str, Any]] | None, str | None, int]:
        """D-404：问题里有时间短语（"上个月那个会"）就按材料时间筛一遍。

        返回 ``(筛后的材料, 时间窗标签, 筛出条数)``；材料为 ``None`` 表示"时间窗内没有材料"，
        此时已把说明性产物写进 ctx
        （不让下游当成"没找到任何材料"的通用文案，用户能看出是时间条件的问题）。
        没有时间短语 / 解析不出 → 原样返回且标签为 ``None``，不影响原有检索。
        """
        if window is _AUTO_WINDOW:
            window = parse_time_window(ctx.question)
        if window is None:
            return items, None, len(items)

        kept: list[dict[str, Any]] = []
        newest: datetime | None = None
        for item in items:
            moment = parse_iso_moment(item.get("created_at")) or parse_iso_moment(
                item.get("updated_at")
            )
            if moment is None:
                continue
            if newest is None or moment > newest:
                newest = moment
            if window.contains(moment):
                kept.append(item)

        self.log.info(
            "time_filter_applied",
            extra={
                "session_id": ctx.session_id,
                "window": window.label,
                "total": len(items),
                "kept": len(kept),
            },
        )
        ctx.time_window = window.label
        if kept:
            return kept, window.label, len(kept)

        hint = ""
        if newest is not None:
            hint = f"你最近一条材料是 {newest.strftime('%Y-%m-%d')}。"
        ctx.material_ids = []
        ctx.materials = []
        ctx.artifact = {
            "summary": (
                f"按「{window.label}」筛了一遍，这段时间里没有材料。{hint}"
                "换个时间说法（比如「最近一周」），或者直接说材料里的事。"
            ),
            "notes": [],
            "sources": [],
        }
        return None, window.label, 0

    def _recent_material_ids(self, ctx: RunContext, *, limit: int = 3) -> list[str]:
        """D-390：该用户最近几次对话用过的材料 id（按会话时间倒序，去重，≤limit）。

        只读 B 自己的会话元数据（``run_meta.material_ids``），不碰正文、不调模型；
        任何异常都返回空列表——这是"锦上添花"的软提示，失败不该拖垮检索。
        """
        # D-427：有当前会话历史时，只认当前会话最近用过的材料，不跨会话翻 20 个旧会话。
        if ctx.history:
            from_history: list[str] = []
            for entry in reversed(ctx.history):
                if not isinstance(entry, dict):
                    continue
                for value in entry.get("material_ids") or []:
                    key = str(value)
                    if key and key not in from_history:
                        from_history.append(key)
                if len(from_history) >= limit:
                    break
            return from_history[:limit]
        store = getattr(self, "store", None)
        if store is None:
            return []
        try:
            rows = store.list_sessions(ctx.user_id, limit=20)
        except Exception:  # pragma: no cover - 存储异常不影响主链路
            return []
        collected: list[str] = []
        for row in rows or []:
            # session 表的主键列名是 id（不是 session_id）；兼容两种取值便于测试与未来改名。
            session_id = str(row.get("id") or row.get("session_id") or "")
            if not session_id or session_id == ctx.session_id:
                continue
            try:
                raw = store.get_meta(session_id, "material_ids")
            except Exception:  # pragma: no cover
                continue
            if not raw:
                continue
            try:
                values = json.loads(raw)
            except (TypeError, ValueError):
                continue
            for value in values or []:
                key = str(value)
                if key and key not in collected:
                    collected.append(key)
            if len(collected) >= limit:
                break
        return collected[:limit]

    def _classify_intent(self, ctx: RunContext) -> str:
        """D-384：闲聊 / 办事 / 不明 三分流。

        先走确定性快速判断（寒暄、材料关键词、长句），只有"短且无信号"的句子才花一次
        小模型调用——避免每个问题都多一次模型往返。判断失败一律按 ``task`` 处理，
        宁可多检索一次，也不误挡真问题。
        """
        text = (ctx.question or "").strip()
        if len(text) < 2:
            return "unclear"
        if _CHAT_ONLY.fullmatch(text):
            return "chat"
        if any(word in text for word in _TASK_KEYWORDS):
            return "task"
        if len(text) >= _LONG_QUESTION:
            return "task"
        client = getattr(self, "client", None)
        if client is None:
            return "task"
        prompt = (
            "判断用户这句话属于哪类：\n"
            "- task：想查材料内容、办事、问某份材料/某件事；\n"
            "- chat：纯闲聊、寒暄、与材料无关的一般聊天；\n"
            "- unclear：太短或指代不明，无法判断要查什么。\n"
            f"用户这句话：{text}\n"
            '只输出 JSON：{"intent":"task|chat|unclear"}。'
        )
        try:
            anchor = ctx.task_id
            if not str(anchor).isdigit():
                anchor = 0
            reply = client.chat(
                user_id=ctx.user_id, task_id=anchor,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=800, temperature=0.0,
            )
            text = str(getattr(reply, "content", "") or "")
            start, end = text.find("{"), text.rfind("}")
            payload = json.loads(text[start:end + 1]) if start >= 0 and end > start else {}
            intent = str(payload.get("intent") or "").strip().lower()
            return intent if intent in ("task", "chat", "unclear") else "task"
        except Exception:
            return "task"

    def _fetch_all_materials(self, client: Any, user_id: str) -> list[dict[str, Any]]:
        """分页拉取当前用户全部 DONE 材料（每页 50，上限 500 份）。

        P1：清单在 ``_MATERIALS_CACHE_TTL_S`` 秒内复用（键含客户端身份 + user_id），
        连问几句时只翻一次页；返回的是浅拷贝，调用方改 list 不会污染缓存。
        """
        key = (id(client), str(user_id))
        now = time.monotonic()
        if _MATERIALS_CACHE_TTL_S > 0:
            cached = _MATERIALS_CACHE.get(key)
            if cached is not None and now - cached[0] < _MATERIALS_CACHE_TTL_S:
                return list(cached[1])
        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        offset = 0
        for _ in range(10):  # 上限 500 份（50×10）；更多材料不在本次检索范围
            page = client.get_recent(user_id=user_id, limit=50, offset=offset)
            if not page:
                break
            for item in page:
                key_task = str(item.get("task_id"))
                if key_task not in seen:
                    seen.add(key_task)
                    collected.append(item)
            if len(page) < 50:
                break
            offset += 50
        if _MATERIALS_CACHE_TTL_S > 0:
            _MATERIALS_CACHE[key] = (now, list(collected))
        return collected

    def _select_relevant(
        self, ctx: RunContext, candidates: list[dict[str, Any]]
    ) -> list[str] | None:
        """D-382：用一次小模型调用判断"候选里哪些真的相关"；失败返回空走确定性兜底。"""
        client = getattr(self, "client", None)
        if client is None or not candidates:
            return None
        lines = []
        # D-411：语义兜底最多给 20 条；这里原来硬截前 8 条，导致"8→20"实际没生效
        for item in candidates[:GATE_MAX_CANDIDATES]:
            title = str(item.get("title") or "")[:40]
            summary = str(item.get("summary") or "")[:120]
            lines.append(f"[{item.get('task_id')}] {title}｜{summary}")
        prompt = "".join(
            [
                "判断下面哪些候选材料真的和用户问题相关。保留标准：材料讲的就是问题所指的对象/主题"
                "（即使没直接给出答案也算相关）；只是字面相似、讲别的事情的一律不要。\n",
                # D-413：泛化问法（"该怎么办/是什么原因"）按主题相关判定，否则永远被判"不具体"
                _GENERAL_GATE_HINT if _looks_general_question(ctx.question) else "",
                f"用户问题：{ctx.question}\n\n候选材料：\n",
                "\n".join(lines),
                "\n\n只输出 JSON：{\"ids\": [相关材料 id] }；没有相关材料就输出 {\"ids\": []}。",
            ]
        )
        allowed = {str(item.get("task_id")) for item in candidates}
        last_error = "unknown"
        # A 侧偶发空回答（实测约 1/3，见 D-386），空/解析失败都值得立刻重试一次；
        # 两次都失败才退回确定性闸，避免"偶发空包"直接决定检索结果。
        for _ in range(2):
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
                    last_error = "empty_reply"
                    continue
                start, end = text.find("{"), text.rfind("}")
                payload = json.loads(text[start:end + 1]) if start >= 0 and end > start else {}
                ids = [str(value) for value in (payload.get("ids") or []) if str(value) in allowed]
                return ids[:3]
            except Exception as exc:  # 相关性判定失败：重试一次后仍失败才退回确定性闸
                last_error = type(exc).__name__
                continue
        self.log.warning(
            "relevance_gate_failed",
            extra={"session_id": ctx.session_id, "error": last_error},
        )
        return None

    def _mark_no_materials(self, ctx: RunContext) -> None:
        """无命中：不调模型，直接给"没找到"的回答（不带来源、不编内容）。"""
        ctx.material_ids = []
        ctx.materials = []
        ctx.artifact = {
            "summary": "没有找到与这个问题相关的材料。可以换个说法，或在输入框里选 1–5 份材料再问。",
            "notes": [],
            "sources": [],
        }

    def _mark_no_match_in_window(self, ctx: RunContext, window: str, count: int) -> None:
        """D-404：时间窗内有材料、但和问题对不上时，明说"按时间筛了多少份"。"""
        ctx.material_ids = []
        ctx.materials = []
        ctx.artifact = {
            "summary": (
                f"按「{window}」筛出 {count} 份材料，但没有找到和这个问题相关的。"
                "可以说得更具体一点，或者换个时间说法。"
            ),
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
        """确定性兜底：材料的标题/摘要/要点/待办里至少命中 1 个问题 2-gram。

        只做"是不是同一件事"的最低门槛——多材料取舍由 BM25 排名 + 模型闸负责；
        这里放宽到 1 是因为中文 2-gram 里"联调"这种唯一关键信号往往只命中一次。
        """
        parts = [str(item.get("title") or ""), str(item.get("summary") or "")]
        for keypoint in item.get("keypoints") or []:
            if isinstance(keypoint, dict):
                parts.append(str(keypoint.get("title") or ""))
                parts.append(str(keypoint.get("detail") or ""))
        text = "".join(parts)
        return any(gram in text for gram in question_grams)

    def _step_load_materials(self, ctx: RunContext) -> StepOutcome:
        """多选：逐条读材料元数据 + 结构化结果（A 的 result 端点本身不含 transcript）。"""
        if ctx.artifact is not None:  # 检索无命中：跳过材料读取
            return StepOutcome()
        materials: list[dict[str, Any]] = []
        window_question = _looks_like_window_question(ctx.question)
        for task_id in ctx.material_ids:
            # D-406：问题指向"这段/这里"时，第一份材料多取几段，供窗口裁剪
            limit = 20 if (window_question and str(task_id) == str(ctx.material_ids[0])) else 8
            material = self._load_material(task_id, ctx.user_id, limit)
            task = material.get("task") if isinstance(material, dict) else {}
            task = task if isinstance(task, dict) else {}
            status = task.get("status")
            if isinstance(status, str) and status != "DONE":
                self.log.warning(
                    "task_not_done",
                    extra={"session_id": ctx.session_id, "task_id": task_id, "status": status},
                )
                raise ToolFailureError("task is not DONE")
            if window_question and str(task_id) == str(ctx.material_ids[0]):
                span = self._pick_window_span(ctx.question, material)
                if span is not None:
                    ctx.window_task_id = str(task_id)
                    ctx.window_span = span
                    self.log.info(
                        "window_mode_applied",
                        extra={"session_id": ctx.session_id, "task_id": str(task_id),
                               "span": span},
                    )
            materials.append(material)
        if not materials:
            raise ToolFailureError("no materials to answer")
        ctx.materials = materials
        return StepOutcome()

    def _load_material(self, task_id: Any, user_id: Any, snippet_limit: int) -> dict[str, Any]:
        """优先用支持片段数参数的客户端；测试/旧注入的假工具只接受两个参数。"""
        try:
            return self.get_material_tool.run(task_id, user_id, snippet_limit=snippet_limit)
        except TypeError:
            return self.get_material_tool.run(task_id, user_id)

    def _pick_window_span(self, question: str, material: dict[str, Any]) -> tuple[int, int] | None:
        """在材料片段里找与问题最相近的一段，返回它前后各 3 段的窗口（1 起，含端点）。"""
        result = material.get("result") if isinstance(material, dict) else None
        result = result if isinstance(result, dict) else {}
        snippets = [s for s in (result.get("snippets") or []) if isinstance(s, dict)]
        if not snippets:
            return None
        anchors = _WINDOW_WORD.sub("", question or "").strip()
        grams = self._query_grams(anchors)
        if not grams:
            return None
        best_index, best_score = None, 0
        for index, snippet in enumerate(snippets):
            text = str(snippet.get("text") or "")
            score = sum(1 for gram in grams if gram in text)
            if score > best_score:
                best_index, best_score = index, score
        if best_index is None:
            return None
        center = best_index + 1  # 1 起
        start = max(1, center - _WINDOW_RADIUS)
        end = min(len(snippets), center + _WINDOW_RADIUS)
        return start, end

    def _step_answer_question(self, ctx: RunContext) -> StepOutcome:
        if ctx.artifact is not None:  # 检索无命中：直接返回"没找到"的产物
            return StepOutcome()
        try:
            # D-404：时间短语已在检索阶段消化；递进模型的问题去掉它，
            # 否则模型会对着已筛过的材料反复说"材料里没有上个月的内容"。
            answer_question = (
                strip_time_phrase(ctx.question) if ctx.time_window else ctx.question
            )
            result = self.answer_question_tool.run(
                ctx.materials,
                answer_question,
                user_id=ctx.user_id,
                anchor_task_id=ctx.task_id,
                history=ctx.history,
                time_window=ctx.time_window,
                window=(
                    (ctx.window_task_id, ctx.window_span[0], ctx.window_span[1])
                    if ctx.window_task_id and ctx.window_span
                    else None
                ),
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
        ctx.artifact = self._with_selection_notice(ctx, result.artifact)
        return StepOutcome(tokens=result.tokens)

    @staticmethod
    def _with_selection_notice(ctx: RunContext, artifact: dict[str, Any]) -> dict[str, Any]:
        """D-415：勾选材料是硬过滤，回答开头注明"仅基于你勾选的 N 份"。

        用确定性前缀而不是靠模型自觉（模型经常漏）；只改 summary，来源不动。
        """
        if not ctx.selected_by_user:
            return artifact
        summary = str((artifact or {}).get("summary") or "").strip()
        if not summary:
            return artifact
        notice = f"（以下仅基于你勾选的 {len(ctx.material_ids)} 份材料）"
        if summary.startswith(notice):
            return artifact
        updated = dict(artifact)
        updated["summary"] = f"{notice}{summary}"
        return updated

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
