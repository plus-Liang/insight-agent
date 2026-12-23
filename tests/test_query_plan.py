"""D-427：规则 QueryPlan / 校验 / LLM 兜底的行为测试。"""
from __future__ import annotations

import json

import pytest

from app.a_client import AQuotaError, ChatResult
from app.orchestrator import steps as steps_module
from app.orchestrator.plan import RunContext
from app.orchestrator.query_plan import QueryPlanError, parse_llm_query_plan
from app.orchestrator.session_contract import auto_key, material_key
from app.orchestrator.steps import StepExecutionMixin
from app.orchestrator.timefilter import TZ


class _Log:
    def __init__(self):
        self.events = []

    def info(self, event, **kwargs):
        self.events.append((event, kwargs))

    def warning(self, event, **kwargs):
        self.events.append((event, kwargs))


class _Store:
    def __init__(self):
        self.meta = {}

    def set_meta(self, session_id, key, value):
        self.meta[f"{session_id}:{key}"] = value


class _Materials:
    def __init__(self, items):
        self.items = items

    def get_recent(self, *, user_id, limit=50, offset=0):
        return self.items[offset:offset + limit]


class _Client:
    def __init__(self, content="", error=None):
        self.content = content
        self.error = error
        self.calls = []

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return ChatResult(content=self.content, model="fake", usage={"total_tokens": 12})


class _Stub(StepExecutionMixin):
    def __init__(self, *, client=None, items=None):
        self.client = client
        self.materials_client = _Materials(items or [])
        self.store = _Store()
        self.log = _Log()

    def _select_relevant(self, ctx, candidates):  # type: ignore[override]
        raise AssertionError("query plan tests must not hit relevance gate")


def _ctx(question, *, material_ids=()):
    return RunContext(
        session_id="s-plan",
        user_id="7",
        task_id=material_ids[0] if material_ids else "",
        goal="ask",
        question=question,
        material_ids=list(material_ids),
    )


def _item(task_id="1022", created="2026-12-17T03:00:00+08:00"):
    return {
        "task_id": task_id,
        "title": "预算会",
        "summary": "预算会材料",
        "created_at": created,
        "updated_at": created,
    }


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE", {})
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE_TTL_S", 0.0)
    monkeypatch.setenv("AGENT_QUERY_PLAN_MODE", "rules")


def test_list_is_rule_complete_without_model():
    stub = _Stub()
    plan = stub._rule_query_plan(_ctx("今天有哪些材料？"))
    assert plan.intent == "list"
    assert plan.complete is True
    assert plan.source == "rule"


def test_chat_and_short_unclear_are_rule_complete():
    stub = _Stub()
    assert stub._rule_query_plan(_ctx("你好")).intent == "chat"
    plan = stub._rule_query_plan(_ctx("嗯"))
    assert plan.intent == "clarify"
    assert "没太明白" in plan.clarify_question


def test_unknown_time_needs_llm_but_rules_fallback_asks():
    stub = _Stub(client=_Client(), items=[_item()])
    ctx = _ctx("前阵子那个预算会定了什么？")
    plan = stub._rule_query_plan(ctx)
    assert plan.complete is False
    assert plan.reason == "time_ambiguous"
    stub._ensure_query_plan(ctx)
    assert ctx.artifact is not None
    assert "时间段" in ctx.artifact["summary"]


def test_partial_weekday_is_not_silently_treated_as_last_week():
    stub = _Stub(client=_Client(), items=[_item()])
    ctx = _ctx("上周三那个会说了什么？")
    plan = stub._rule_query_plan(ctx)
    assert plan.complete is False
    assert plan.time_window is None
    stub._ensure_query_plan(ctx)
    assert "时间段" in ctx.artifact["summary"]


def test_selected_material_with_time_asks_instead_of_filtering():
    stub = _Stub()
    ctx = _ctx("上个月那个会说了什么？", material_ids=["1022"])
    plan = stub._rule_query_plan(ctx)
    assert plan.intent == "clarify"
    assert plan.scope_mode == "selected"
    assert plan.material_ids == ("1022",)
    assert "勾选了 1 份材料" in plan.clarify_question


def test_explicit_material_id_is_rule_answer():
    stub = _Stub()
    plan = stub._rule_query_plan(_ctx("937 和 930 有什么区别？"))
    assert plan.intent == "answer"
    assert plan.complete is True
    assert plan.scope_mode == "explicit"
    assert plan.rewritten_query == "937 和 930 有什么区别？"


def test_selected_no_time_is_rule_answer():
    stub = _Stub()
    plan = stub._rule_query_plan(_ctx("预算定在多少？", material_ids=["1022"]))
    assert plan.intent == "answer"
    assert plan.scope_mode == "selected"
    assert plan.complete is True


def test_hybrid_llm_plan_is_used_when_rule_incomplete(monkeypatch):
    monkeypatch.setenv("AGENT_QUERY_PLAN_MODE", "hybrid")
    content = json.dumps({
        "intent": "answer",
        "time_range": {"kind": "recent_days", "value": 7},
        "scope": {"mode": "auto", "material_ids": []},
        "is_correction": False,
        "rewritten_query": "预算会定了什么",
        "confidence": 0.9,
    }, ensure_ascii=False)
    client = _Client(content)
    stub = _Stub(client=client, items=[_item()])
    ctx = _ctx("前阵子那个预算会定了什么？")
    plan = stub._ensure_query_plan(ctx)
    assert plan.intent == "answer"
    assert plan.source == "llm"
    assert plan.time_window is not None
    assert plan.time_window.label == "最近7天"
    assert ctx.question == "预算会定了什么"
    assert ctx.llm_calls == 1
    assert ctx.total_tokens == 12
    assert client.calls[0]["task_id"] == "1022"  # 有效锚点，不是 0
    assert client.calls[0]["temperature"] == 0.0


def test_llm_error_falls_back_to_rule_and_does_not_raise(monkeypatch):
    monkeypatch.setenv("AGENT_QUERY_PLAN_MODE", "hybrid")
    client = _Client(error=AQuotaError("quota"))
    stub = _Stub(client=client, items=[_item()])
    ctx = _ctx("前阵子那个预算会定了什么？")
    stub._ensure_query_plan(ctx)
    assert ctx.artifact is not None
    assert "时间段" in ctx.artifact["summary"]
    assert ctx.query_plan.source == "fallback"


def test_llm_bad_json_falls_back(monkeypatch):
    monkeypatch.setenv("AGENT_QUERY_PLAN_MODE", "hybrid")
    stub = _Stub(client=_Client("not json"), items=[_item()])
    ctx = _ctx("前阵子那个预算会定了什么？")
    stub._ensure_query_plan(ctx)
    assert ctx.artifact is not None
    assert ctx.query_plan.source == "fallback"


def test_llm_scope_cannot_escape_selected_materials():
    content = json.dumps({
        "intent": "answer",
        "time_range": None,
        "scope": {"mode": "selected", "material_ids": ["999"]},
        "is_correction": False,
        "rewritten_query": "预算定在多少",
        "confidence": 0.9,
    }, ensure_ascii=False)
    with pytest.raises(QueryPlanError):
        parse_llm_query_plan(content, question="预算定在多少", selected_ids=("1022",))


def test_explicit_time_range_is_validated():
    content = json.dumps({
        "intent": "answer",
        "time_range": {"kind": "explicit", "start": "2026-12-16", "end": "2026-12-17", "label": "上周三"},
        "scope": {"mode": "auto", "material_ids": []},
        "is_correction": False,
        "rewritten_query": "那个会说了什么",
        "confidence": 0.9,
    }, ensure_ascii=False)
    plan = parse_llm_query_plan(content, question="上周三那个会说了什么")
    assert plan.time_window is not None
    assert plan.time_window.start.isoformat().startswith("2026-12-16T00:00:00")
    assert plan.time_window.end.isoformat().startswith("2026-12-17T00:00:00")
    assert plan.time_window.label == "上周三"


def test_llm_confidence_below_threshold_asks(monkeypatch):
    monkeypatch.setenv("AGENT_QUERY_PLAN_MODE", "hybrid")
    monkeypatch.setenv("AGENT_QUERY_PLAN_MIN_CONFIDENCE", "0.9")
    content = json.dumps({
        "intent": "answer",
        "time_range": None,
        "scope": {"mode": "auto", "material_ids": []},
        "is_correction": False,
        "rewritten_query": "预算会定了什么",
        "confidence": 0.4,
    }, ensure_ascii=False)
    stub = _Stub(client=_Client(content), items=[_item()])
    ctx = _ctx("前阵子那个预算会定了什么？")
    plan = stub._ensure_query_plan(ctx)
    assert plan.intent == "clarify"
    assert ctx.artifact is not None


def test_correction_marks_new_session_flag():
    stub = _Stub()
    ctx = _ctx("不对，我说的是上周那个预算会", material_ids=["1022"])
    plan = stub._rule_query_plan(ctx)
    # 选中 + 时间冲突先澄清；选中+改口但不带时间时标记 is_correction
    ctx2 = _ctx("不对，换一个会", material_ids=["1022"])
    plan2 = stub._rule_query_plan(ctx2)
    assert plan.intent == "clarify"
    assert plan2.is_correction is True


def test_conversation_id_is_part_of_idempotency_key():
    assert auto_key("预算会定了什么", conversation_id="c1") != auto_key(
        "预算会定了什么", conversation_id="c2"
    )
    assert auto_key("预算会定了什么", conversation_id="c1") == auto_key(
        "预算会定了什么", conversation_id="c1"
    )
    assert material_key([1022], "预算会定了什么", conversation_id="c1") != material_key(
        [1022], "预算会定了什么", conversation_id="c2"
    )
