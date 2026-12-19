"""编排主干：ask 计划、产物契约（summary/notes/sources）、幂等、上下文无全文。"""

from __future__ import annotations

import json
import re
import sqlite3

import pytest

from app.orchestrator.fake_a import FULL_TRANSCRIPT, FakeAClient
from app.orchestrator.plan import PlanStep, StepOutcome
from app.orchestrator.runner import Orchestrator
from app.orchestrator.store import Store

ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
QUESTION = "这份材料的结论是什么？"


@pytest.fixture()
def store(tmp_path) -> Store:
    return Store(tmp_path / "agent.db")


def test_success_state_machine_and_three_steps(store: Store) -> None:
    fake = FakeAClient()
    result = Orchestrator(store, fake).run(
        user_id="2", question=QUESTION, material_ids=[9]
    )

    assert result.status == "succeeded"
    assert result.reused is False
    assert result.llm_calls == 1
    assert result.total_tokens == 321
    assert fake.chat_calls == 1
    assert fake.material_calls == 1

    session = store.get_session(result.session_id)
    assert session["status"] == "succeeded"
    assert ISO_UTC.match(session["created_at"])
    assert ISO_UTC.match(session["started_at"])
    assert ISO_UTC.match(session["finished_at"])
    assert session["error_code"] is None

    steps = store.list_steps(session["id"])
    assert [step["tool"] for step in steps] == [
        "load_materials",
        "answer_question",
        "report_usage",
    ]
    assert [step["step_no"] for step in steps] == [1, 2, 3]
    assert all(step["status"] == "succeeded" for step in steps)
    assert steps[1]["tokens"] == 321
    assert store.get_meta(session["id"], "llm_calls") == "1"
    assert store.get_meta(session["id"], "total_tokens") == "321"


def test_artifact_contract_is_summary_notes_sources(store: Store) -> None:
    result = Orchestrator(store, FakeAClient()).run(
        user_id="2", question=QUESTION, material_ids=[9]
    )
    artifact = result.artifact

    assert set(artifact) == {"summary", "notes", "sources"}
    # D-415：勾选材料是硬过滤，回答开头会加"仅基于你勾选的 N 份"前缀
    assert artifact["summary"].startswith("（以下仅基于你勾选的 1 份材料）")
    assert "两条材料的共同点" in artifact["summary"]
    assert artifact["notes"] == ["fake A ask scenario"]
    [source] = artifact["sources"]
    assert source["task_id"] == 9
    assert source["turn"] == 1
    assert "action_items" not in artifact


def test_context_and_database_never_contain_full_text(store: Store, tmp_path) -> None:
    fake = FakeAClient()
    Orchestrator(store, fake).run(user_id="2", question=QUESTION, material_ids=[9])

    sent = fake.chat_requests[0]["messages"][1]["content"]
    assert FULL_TRANSCRIPT not in sent
    request_context = json.loads(sent)
    assert set(request_context) == {"question", "materials"}
    assert len(request_context["materials"]) == 1
    assert "transcript" not in json.dumps(request_context)
    assert sum(len(message["content"]) for message in fake.chat_requests[0]["messages"]) < 16000

    db_bytes = (tmp_path / "agent.db").read_bytes().decode("utf-8", errors="ignore")
    assert "FULL_TRANSCRIPT_MARKER" not in db_bytes
    assert FULL_TRANSCRIPT not in db_bytes
    with sqlite3.connect(tmp_path / "agent.db") as conn:
        counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("session", "step", "run_meta")
        }
    assert counts["session"] == 1 and counts["step"] == 3 and counts["run_meta"] >= 3


def test_second_run_same_key_reuses_session_without_new_llm_call(store: Store) -> None:
    fake = FakeAClient()
    orchestrator = Orchestrator(store, fake)
    first = orchestrator.run(user_id="2", question=QUESTION, material_ids=[9])
    steps_after_first = store.list_steps(first.session_id)

    second = orchestrator.run(user_id="2", question=QUESTION, material_ids=[9])

    assert second.session_id == first.session_id
    assert second.reused is True
    assert second.status == "succeeded"
    assert second.artifact == first.artifact
    assert second.llm_calls == 1
    assert fake.chat_calls == 1
    assert fake.material_calls == 1
    assert len(store.list_steps(first.session_id)) == len(steps_after_first) == 3
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM session").fetchone()[0] == 1


def test_question_is_part_of_idempotency_key(store: Store) -> None:
    fake = FakeAClient()
    orchestrator = Orchestrator(store, fake)
    first = orchestrator.run(user_id="2", question=QUESTION, material_ids=[9])
    second = orchestrator.run(user_id="2", question="另一条问题？", material_ids=[9])

    assert first.session_id != second.session_id
    assert fake.chat_calls == 2


def test_session_is_running_while_steps_execute(store: Store) -> None:
    observed: dict[str, str] = {}

    def probe(ctx) -> StepOutcome:
        row = store.get_session(ctx.session_id)
        observed["status"] = row["status"]
        observed["started_at"] = row["started_at"]
        ctx.artifact = {"summary": "s", "notes": [], "sources": []}
        return StepOutcome()

    result = Orchestrator(store, FakeAClient()).run(
        user_id="2",
        question=QUESTION,
        material_ids=[9],
        plan=[PlanStep(1, "probe", (), probe)],
    )

    assert observed["status"] == "running"
    assert ISO_UTC.match(observed["started_at"])
    assert result.status == "succeeded"
    assert store.get_session(result.session_id)["status"] == "succeeded"


def test_empty_question_is_rejected_before_creating_a_session(store: Store, tmp_path) -> None:
    with pytest.raises(ValueError):
        Orchestrator(store, FakeAClient()).run(user_id="2", question="   ", material_ids=[9])
    assert not (tmp_path / "agent.db").exists()
