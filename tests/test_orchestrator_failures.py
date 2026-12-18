"""失败路径：STEP_LIMIT / TIMEOUT / TOOL_FAILED / SCHEMA_INVALID 都必须终结为 failed。"""

from __future__ import annotations

import json

import pytest

from app.a_client import AByokUnavailableError, AModelUnavailableError, AQuotaError
from app.orchestrator.fake_a import FakeAClient
from app.orchestrator.plan import PlanStep, StepOutcome
from app.orchestrator.runner import SESSION_TIMEOUT_S, STEP_TIMEOUT_S, Orchestrator
from app.orchestrator.session_contract import material_key
from app.orchestrator.store import Store

QUESTION = "这份材料的结论是什么？"


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


@pytest.fixture()
def store(tmp_path) -> Store:
    return Store(tmp_path / "agent.db")


def _noop_plan(count: int) -> list[PlanStep]:
    return [PlanStep(no, f"noop_{no}", (), lambda ctx: StepOutcome()) for no in range(1, count + 1)]


def _queued(store: Store, sid: str = "s1", *, attempt: int = 1) -> str:
    store.init()
    store.create_session(sid, "2", material_key([9], QUESTION), "ask", attempt=attempt)
    store.set_meta(sid, "question", QUESTION)
    store.set_meta(sid, "material_ids", json.dumps(["9"]))
    return sid


def test_more_than_six_steps_fails_with_step_limit(store: Store) -> None:
    result = Orchestrator(store, FakeAClient()).run(
        user_id="2", question=QUESTION, material_ids=[9], plan=_noop_plan(7)
    )

    assert result.status == "failed"
    assert result.error_code == "STEP_LIMIT"
    assert result.reason
    session = store.get_session(result.session_id)
    assert session["status"] == "failed"
    assert session["finished_at"] is not None
    assert len(store.list_steps(result.session_id)) == 6  # 第 7 步没有执行


def test_session_timeout_fails_terminal(store: Store) -> None:
    clock = FakeClock()

    def slow_step(ctx) -> StepOutcome:
        clock.advance(121)
        ctx.artifact = {"summary": "s", "notes": [], "sources": []}
        return StepOutcome()

    result = Orchestrator(store, FakeAClient(), now=clock, step_timeout_s=1000).run(
        user_id="2", question=QUESTION, material_ids=[9],
        plan=[PlanStep(1, "slow", (), slow_step)],
    )

    assert (result.status, result.error_code) == ("failed", "TIMEOUT")
    assert store.get_session(result.session_id)["status"] == "failed"
    assert store.list_steps(result.session_id)[0]["latency_ms"] == 121_000


def test_runtime_budgets_are_60s_step_and_120s_session() -> None:
    """P5-C7 放宽：单步 60s；整会话仍 120s（不会被单步放宽到超过会话预算）。"""
    assert STEP_TIMEOUT_S == 60.0
    assert SESSION_TIMEOUT_S == 120.0


def test_step_at_60s_boundary_still_succeeds(store: Store) -> None:
    clock = FakeClock()

    def boundary_step(ctx) -> StepOutcome:
        clock.advance(60)
        ctx.artifact = {"summary": "s", "notes": [], "sources": []}
        return StepOutcome()

    result = Orchestrator(store, FakeAClient(), now=clock).run(
        user_id="2", question=QUESTION, material_ids=[9],
        plan=[PlanStep(1, "boundary", (), boundary_step)],
    )

    assert result.status == "succeeded"
    assert store.list_steps(result.session_id)[0]["latency_ms"] == 60_000


def test_step_timeout_is_recorded_on_the_step(store: Store) -> None:
    clock = FakeClock()

    def slow_step(ctx) -> StepOutcome:
        clock.advance(61)
        return StepOutcome()

    result = Orchestrator(store, FakeAClient(), now=clock).run(
        user_id="2", question=QUESTION, material_ids=[9],
        plan=[PlanStep(1, "slow", (), slow_step)],
    )

    assert (result.status, result.error_code) == ("failed", "TIMEOUT")
    step = store.list_steps(result.session_id)[0]
    assert (step["status"], step["error_code"]) == ("failed", "TIMEOUT")
    assert step["latency_ms"] == 61_000


def test_schema_invalid_fails_and_never_persists_artifact(store: Store) -> None:
    fake = FakeAClient(scenario="schema_invalid")
    orchestrator = Orchestrator(store, fake)
    result = orchestrator.run(user_id="2", question=QUESTION, material_ids=[9])

    assert (result.status, result.error_code) == ("failed", "SCHEMA_INVALID")
    assert result.artifact is None
    session = store.get_session(result.session_id)
    assert session["status"] == "failed"
    assert store.get_meta(result.session_id, "artifact") is None
    assert store.get_meta(result.session_id, "llm_calls") == "1"  # 失败也要如实记 1 次调用
    answer = [step for step in store.list_steps(result.session_id) if step["tool"] == "answer_question"]
    assert (answer[0]["status"], answer[0]["error_code"]) == ("failed", "SCHEMA_INVALID")

    second = orchestrator.run(user_id="2", question=QUESTION, material_ids=[9])
    assert second.session_id == result.session_id
    assert second.reused is True
    assert fake.chat_calls == 1  # 失败会话同样幂等，不重复花钱


def test_chat_tool_failure_is_tool_failed(store: Store) -> None:
    result = Orchestrator(store, FakeAClient(scenario="tool_failed")).run(
        user_id="2", question=QUESTION, material_ids=[9]
    )
    assert (result.status, result.error_code) == ("failed", "TOOL_FAILED")
    assert store.get_session(result.session_id)["status"] == "failed"


def test_material_tool_failure_is_tool_failed(store: Store) -> None:
    result = Orchestrator(store, FakeAClient(scenario="material_failed")).run(
        user_id="2", question=QUESTION, material_ids=[9]
    )
    assert (result.status, result.error_code) == ("failed", "TOOL_FAILED")
    steps = store.list_steps(result.session_id)
    assert len(steps) == 1
    assert (steps[0]["tool"], steps[0]["status"], steps[0]["error_code"]) == (
        "load_materials",
        "failed",
        "TOOL_FAILED",
    )


def test_non_done_task_is_rejected(store: Store) -> None:
    result = Orchestrator(store, FakeAClient(scenario="task_not_done")).run(
        user_id="2", question=QUESTION, material_ids=[9]
    )
    assert (result.status, result.error_code) == ("failed", "TOOL_FAILED")


@pytest.mark.parametrize(
    ("scenario", "failed_tool"),
    [
        ("material_timeout", "load_materials"),
        ("chat_timeout", "answer_question"),
    ],
)
def test_tool_timeout_fails_step_and_session_with_timeout_code(
    store: Store, scenario: str, failed_tool: str
) -> None:
    result = Orchestrator(store, FakeAClient(scenario=scenario)).run(
        user_id="2", question=QUESTION, material_ids=[9]
    )

    assert (result.status, result.error_code) == ("failed", "TIMEOUT")
    assert result.reason == "session or step exceeded the time budget"
    assert store.get_session(result.session_id)["status"] == "failed"
    steps = {step["tool"]: step for step in store.list_steps(result.session_id)}
    assert (steps[failed_tool]["status"], steps[failed_tool]["error_code"]) == ("failed", "TIMEOUT")


def test_auto_retrieval_without_materials_client_fails(store: Store) -> None:
    """不选材料却没有材料客户端：检索步骤失败，不静默继续。"""
    result = Orchestrator(store, FakeAClient()).run(user_id="2", question=QUESTION)
    assert (result.status, result.error_code) == ("failed", "TOOL_FAILED")
    assert [step["tool"] for step in store.list_steps(result.session_id)] == ["retrieve_materials"]


# ---------------------------------------------------------------- P6-Agent 页：错误保真


class _RejectingChatFakeA(FakeAClient):
    """材料正常、chat 抛指定 A 业务错误（额度/模型/Key）。"""

    def __init__(self, error: Exception) -> None:
        super().__init__("ok")
        self._error = error

    def chat(self, **_kwargs) -> None:  # type: ignore[override]
        self.chat_calls += 1
        raise self._error


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (AQuotaError("quota"), "AGENT_QUOTA_EXCEEDED"),
        (AModelUnavailableError("model"), "MODEL_UNAVAILABLE"),
        (AByokUnavailableError("byok"), "BYOK_UNAVAILABLE"),
    ],
)
def test_a_business_rejections_are_passed_through_as_session_error_codes(
    store: Store, error: Exception, expected_code: str
) -> None:
    """契约 §5.2：不能再把额度/模型/Key 拒绝显示成"读取材料失败"。"""
    fake = _RejectingChatFakeA(error)
    result = Orchestrator(store, fake).run(user_id="2", question=QUESTION, material_ids=[9])

    assert (result.status, result.error_code) == ("failed", expected_code)
    assert result.artifact is None
    session = store.get_session(result.session_id)
    assert (session["status"], session["error_code"]) == ("failed", expected_code)
    step = {s["tool"]: s for s in store.list_steps(result.session_id)}["answer_question"]
    assert (step["status"], step["error_code"]) == ("failed", expected_code)
    # 额度/模型/Key 拒绝发生在模型调用之前：B 如实记 0 次（A 侧也未写 usage）
    assert store.get_meta(result.session_id, "llm_calls") in (None, "0")


# ---------------------------------------------------------------- P6-Agent 页：execute_session


def test_execute_session_runs_a_queued_row_and_keeps_attempt(store: Store) -> None:
    _queued(store, "s1", attempt=2)
    fake = FakeAClient()

    result = Orchestrator(store, fake).execute_session("s1")

    assert result.status == "succeeded"
    assert fake.chat_calls == 1
    row = store.get_session("s1")
    assert (row["status"], row["attempt"]) == ("succeeded", 2)
    assert store.list_steps("s1")

    # 已终态再执行 → 直接复用，不再调 A
    again = Orchestrator(store, fake).execute_session("s1")
    assert again.reused is True and again.status == "succeeded"
    assert fake.chat_calls == 1


def test_execute_session_rejects_unknown_id(store: Store) -> None:
    store.init()
    with pytest.raises(ValueError):
        Orchestrator(store, FakeAClient()).execute_session("deadbeef" * 4)


def test_failed_attempt_and_retry_attempt_are_separate_rows(store: Store) -> None:
    """失败会话保留；attempt=2 用新 session，互不覆盖（审计）。"""
    orchestrator = Orchestrator(store, FakeAClient(scenario="schema_invalid"))
    failed = orchestrator.run(user_id="2", question=QUESTION, material_ids=[9])
    assert (failed.status, failed.error_code) == ("failed", "SCHEMA_INVALID")

    _queued(store, "retry1", attempt=2)
    retried = Orchestrator(store, FakeAClient()).execute_session("retry1")

    key = material_key([9], QUESTION)
    assert retried.status == "succeeded"
    assert store.get_session(failed.session_id)["status"] == "failed"
    assert store.get_session("retry1")["status"] == "succeeded"
    assert store.find_by_key("2", key, "ask")["id"] == failed.session_id
    assert store.latest_by_key("2", key, "ask")["id"] == "retry1"