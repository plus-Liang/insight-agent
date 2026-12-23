"""查询理解（Query Understanding）的数据结构、校验与 LLM 提示词构建。

这里的结论是**结构化的**，不是让模型直接回答：
- 规则规划器（StepExecutionMixin._rule_query_plan）产出 QueryPlan；
- 规则未命中时才调用 A 的内部模型代理，LLM 只输出槽位；
- 本模块只做解析/校验/时间区间换算，不直接访问材料正文或数据库。

注意：``confidence`` 是模型自报值，不能当成校准后的概率；只用于分流，
阈值需用真实问法集调。默认关闭 LLM 路径，通过 ``AGENT_QUERY_PLAN_MODE=hybrid`` 打开。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from app.orchestrator.timefilter import TZ, TimeWindow, parse_iso_moment, parse_time_window

INTENTS = ("answer", "list", "chat", "clarify")
SCOPE_MODES = ("auto", "selected", "explicit")
TIME_KINDS = (
    "today",
    "yesterday",
    "this_week",
    "last_week",
    "this_month",
    "last_month",
    "recent_days",
    "recent_weeks",
    "recent_months",
    "explicit",
)
MAX_REWRITE_CHARS = 500
MAX_CLARIFY_CHARS = 200


_CORRECTION_RE = re.compile(
    r"(不对|不是(?:这个|那个)?|我说的是|说错了|更正|换个|换一个|刚才.*不对)"
)


def looks_like_correction(text: str) -> bool:
    """改口信号：只用于会话不复用/提示，不单独决定检索范围。"""
    return bool(_CORRECTION_RE.search(text or ""))


def time_kind_from_label(label: str | None) -> str | None:
    """把 TimeWindow.label 归到稳定类别，供 trace/评测使用（不参与执行）。"""
    if not label:
        return None
    if label.startswith("最近"):
        if "天" in label:
            return "recent_days"
        if "周" in label:
            return "recent_weeks"
        if "月" in label:
            return "recent_months"
    return {
        "今天": "today",
        "昨天": "yesterday",
        "本周": "this_week",
        "上周": "last_week",
        "本月": "this_month",
        "上个月": "last_month",
    }.get(label, "explicit")


class QueryPlanError(ValueError):
    """LLM 输出无法校验为合法 QueryPlan。"""


@dataclass(frozen=True)
class QueryPlan:
    """一次问题的确定性执行计划。时间由代码解析，模型只给候选槽位。"""

    intent: str
    time_window: TimeWindow | None = None
    scope_mode: str = "auto"
    material_ids: tuple[str, ...] = ()
    is_correction: bool = False
    rewritten_query: str = ""
    confidence: float = 1.0
    clarify_question: str | None = None
    source: str = "rule"  # rule | llm | fallback
    complete: bool = True
    reason: str | None = None

    def to_trace(self) -> dict[str, Any]:
        window = self.time_window
        return {
            "intent": self.intent,
            "time_kind": time_kind_from_label(window.label) if window else None,
            "time_label": window.label if window else None,
            "time_start": window.start.isoformat() if window else None,
            "time_end": window.end.isoformat() if window else None,
            "scope_mode": self.scope_mode,
            "material_ids": list(self.material_ids),
            "is_correction": self.is_correction,
            "rewritten_query": self.rewritten_query,
            "confidence": round(float(self.confidence), 3),
            "source": self.source,
            "complete": self.complete,
            "reason": self.reason,
        }


def query_plan_mode() -> str:
    """off（未接入时的旧路径由外部保持）/ rules / hybrid。

    为稳妥默认 ``rules``：先不产生额外模型调用；上线验证后再显式设 hybrid。
    """
    value = os.environ.get("AGENT_QUERY_PLAN_MODE", "rules").strip().lower()
    return value if value in ("rules", "hybrid") else "rules"


def _extract_json(text: str) -> Any:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
        raw = re.sub(r"\s*```$", "", raw)
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise QueryPlanError("LLM did not return a JSON object")
    try:
        return json.loads(raw[start:end + 1])
    except (TypeError, ValueError) as exc:
        raise QueryPlanError("LLM returned invalid JSON") from exc


def _date_boundary(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise QueryPlanError(f"explicit time range missing {label}")
    text = value.strip()
    try:
        if len(text) == 10:
            day = date.fromisoformat(text)
            return datetime(day.year, day.month, day.day, tzinfo=TZ)
        parsed = parse_iso_moment(text)
        if parsed is None:
            raise ValueError(text)
        return parsed
    except ValueError as exc:
        raise QueryPlanError(f"invalid explicit time {label}") from exc


def resolve_time_spec(spec: Any, now: datetime | None = None) -> TimeWindow | None:
    """把 LLM 的时间槽位换算成与 timefilter 一致的 TimeWindow。"""
    if spec is None:
        return None
    if not isinstance(spec, dict):
        raise QueryPlanError("time_range must be an object or null")
    kind = spec.get("kind")
    if kind not in TIME_KINDS:
        raise QueryPlanError("unsupported time_range.kind")
    current = (now or datetime.now(TZ)).astimezone(TZ)
    if kind == "explicit":
        start = _date_boundary(spec.get("start"), "start")
        end = _date_boundary(spec.get("end"), "end")
        if start >= end:
            raise QueryPlanError("explicit time range must satisfy start < end")
        label = str(spec.get("label") or "指定时间").strip()[:40] or "指定时间"
        return TimeWindow(start, end, label)
    if kind in ("recent_days", "recent_weeks", "recent_months"):
        value = spec.get("value")
        if isinstance(value, bool) or not isinstance(value, int):
            raise QueryPlanError("recent time range requires an integer value")
        unit = {"recent_days": "天", "recent_weeks": "周", "recent_months": "个月"}[kind]
        phrase = f"最近{value}{unit}"
    else:
        phrase = {
            "today": "今天",
            "yesterday": "昨天",
            "this_week": "本周",
            "last_week": "上周",
            "this_month": "本月",
            "last_month": "上个月",
        }[kind]
    window = parse_time_window(phrase, now=current)
    if window is None:
        raise QueryPlanError("could not resolve time_range")
    return window


def parse_llm_query_plan(
    content: str,
    *,
    question: str,
    selected_ids: tuple[str, ...] = (),
    now: datetime | None = None,
    min_confidence: float = 0.0,
    rule_is_correction: bool = False,
) -> QueryPlan:
    """解析并严格校验 LLM 的 QueryPlan。任何越界都抛 QueryPlanError，由调用方回退。"""
    payload = _extract_json(content)
    if not isinstance(payload, dict):
        raise QueryPlanError("query plan must be an object")

    intent = payload.get("intent")
    if intent not in INTENTS:
        raise QueryPlanError("invalid intent")

    confidence = payload.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise QueryPlanError("confidence must be a number")
    confidence = float(confidence)
    if not (0.0 <= confidence <= 1.0):
        raise QueryPlanError("confidence must be 0..1")
    if confidence < min_confidence:
        raise QueryPlanError("confidence below threshold")

    time_window = resolve_time_spec(payload.get("time_range"), now=now)

    scope_raw = payload.get("scope")
    if scope_raw is None:
        scope_raw = {"mode": "selected" if selected_ids else "auto"}
    if not isinstance(scope_raw, dict):
        raise QueryPlanError("scope must be an object")
    mode = scope_raw.get("mode")
    if mode not in SCOPE_MODES:
        raise QueryPlanError("invalid scope.mode")
    raw_ids = scope_raw.get("material_ids") or []
    if not isinstance(raw_ids, list) or any(not isinstance(value, (str, int)) for value in raw_ids):
        raise QueryPlanError("scope.material_ids must be an array")
    ids = tuple(str(value) for value in raw_ids)

    if selected_ids:
        # 选中材料是硬过滤：模型不得扩范围/改成别的模式
        if mode == "explicit" or any(value not in selected_ids for value in ids):
            raise QueryPlanError("LLM scope escaped selected materials")
        scope_mode = "selected"
        material_ids = selected_ids
    else:
        if mode != "auto" or ids:
            raise QueryPlanError("LLM scope must be auto without selected materials")
        scope_mode = "auto"
        material_ids = ()

    is_correction = bool(payload.get("is_correction")) or bool(rule_is_correction)

    rewritten = payload.get("rewritten_query")
    if rewritten is None:
        rewritten = ""
    if not isinstance(rewritten, str):
        raise QueryPlanError("rewritten_query must be a string")
    rewritten = rewritten.strip()
    if len(rewritten) > MAX_REWRITE_CHARS:
        raise QueryPlanError("rewritten_query too long")
    if intent in ("answer", "list") and not rewritten:
        raise QueryPlanError("rewritten_query required for answer/list")

    clarify = payload.get("clarify_question")
    if clarify is not None and not isinstance(clarify, str):
        raise QueryPlanError("clarify_question must be a string or null")
    clarify = (clarify or "").strip() or None
    if clarify is not None:
        clarify = clarify[:MAX_CLARIFY_CHARS]
    if intent == "clarify" and not clarify:
        raise QueryPlanError("clarify_question required for clarify")

    # 选中材料 + 时间短语：按产品决定先澄清，不偷偷改变硬过滤范围
    if selected_ids and time_window is not None and intent != "clarify":
        return QueryPlan(
            intent="clarify",
            time_window=None,
            scope_mode="selected",
            material_ids=selected_ids,
            is_correction=False,
            rewritten_query="",
            confidence=confidence,
            clarify_question=(
                f"你勾选了 {len(selected_ids)} 份材料，但问题里带了时间「{time_window.label}」。"
                "要只看勾选的材料，还是按时间筛？"
            ),
            source="llm",
            complete=True,
            reason="selected_time_conflict",
        )

    return QueryPlan(
        intent=intent,
        time_window=time_window,
        scope_mode=scope_mode,
        material_ids=material_ids,
        is_correction=is_correction,
        rewritten_query=rewritten,
        confidence=confidence,
        clarify_question=clarify,
        source="llm",
        complete=True,
        reason=None,
    )


def build_query_plan_messages(
    *,
    question: str,
    now: datetime | None = None,
    recent_turns: list[dict[str, Any]] | None = None,
    selected_ids: tuple[str, ...] = (),
    reason: str | None = None,
) -> list[dict[str, str]]:
    """查询理解提示词：只给问题/最近轮次摘要/范围，不给材料正文。"""
    current = (now or datetime.now(TZ)).astimezone(TZ)
    recent = []
    for item in (recent_turns or [])[-3:]:
        if not isinstance(item, dict):
            continue
        recent.append({
            "question": str(item.get("question") or "")[:200],
            "summary": str(item.get("summary") or "")[:200],
            "material_ids": [str(v) for v in (item.get("material_ids") or [])][:5],
        })
    system = """你是会议材料问答的【查询理解器】，不是回答器。不要回答问题，只输出一个 JSON 对象。
任务：把用户这一句解析成可执行的查询计划，供确定性代码做时间筛选/材料检索/回答。
只允许：
- intent: answer（问材料内容）/ list（问有哪些材料）/ chat（纯寒暄）/ clarify（必须追问）
- time_range: null 或 {kind, value?, start?, end?, label?}
  kind 只能是 today|yesterday|this_week|last_week|this_month|last_month|recent_days|recent_weeks|recent_months|explicit
  explicit 用半开区间 start<end，日期/时间按 Asia/Shanghai；"上周三"要转成具体某一天，不要筛整周。
  "前阵子/开会那天/上次那个"等无法唯一确定时，不要猜，intent=clarify。
- scope: {mode, material_ids}
  有已选材料时必须 mode=selected，material_ids 原样使用；否则 mode=auto 且 material_ids=[]。
  不允许选择/猜测其他材料 id。
- is_correction: 用户是否在改口/更正（不对、不是、我说的是、换一个、刚才说错）→ true
- rewritten_query: 去掉时间短语/改口词后的检索/回答问法；intent=chat/clarify 可为空
- confidence: 0..1（自评，只用于分流）
- clarify_question: 仅 intent=clarify 时填写一句中文追问
规则：
- **默认 intent=answer**：只要用户在问材料内容/事实/建议，即使问题很泛、没点名材料、没有证据，也选 answer；检索/回答层会在没找到时说清楚，不需要你在这里追问。
- 只有问题本身确实无法执行时才 clarify：时间/对象模糊（前阵子、开会那天）、混合意图、选中材料+时间冲突、无意义输入。不要因为“不知道是哪份材料”或“材料里可能没有答案”而 clarify。
- 只有纯问候/自我介绍（你好/谢谢/你是谁/在吗）才是 chat；问知识、买什么、怎么办这类通用问题仍选 answer。
- 混合意图（如“先列材料再问预算会”）先 clarify，不要猜一个。
- 已有选中材料 + 时间短语：如果该时间是“按材料时间筛选哪些材料”（如“上个月那个会”），intent=clarify，问清“只看勾选还是按时间筛”；如果只是材料内容里的截止日期/计划日期（如“本周五前必须完成”“下周要发群”），不设 time_range，intent=answer（保留选中材料）。
- 口语列表：“今天都录了啥/有哪些录音”是 list（时间=today），不是 answer。
- 时间粒度：“上周三那个会”优先 explicit 的周三日期，不要筛整周；若无法确定是哪一场，可 clarify 并保留 explicit time_range。
- “前阵子/开会那天/那个会”无法唯一确定时间或对象时，intent=clarify，不要编造日期。
- time_range 只表示“按材料时间筛选哪些材料”，**不是**材料内容里的截止日期/计划日期。像“下周要发群的两件事”“本周五前必须完成什么”是在问内容，不要设 time_range（null），也不要用它筛材料。
- 改口：“不对/我说的是/换一个”要设 is_correction=true，并重写为新的问题。
- 只输出 JSON，不要 markdown，不要解释。字段只能来自上述定义。"""
    user = {
        "question": (question or "")[:500],
        "now": current.isoformat(),
        "timezone": "Asia/Shanghai",
        "selected_material_ids": list(selected_ids),
        "recent_turns": recent,
        "missing_reason": reason,
    }
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
    ]
