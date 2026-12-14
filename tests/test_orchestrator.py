"""编排主干：成功状态机、4 步计划、产物契约、幂等、上下文无全文。"""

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


@pytest.fixture()
def store(tmp_path) -> Store:
    return Store(tmp_path / "agent.db")


def test_success_state_machine_and_four_steps(store: Store) -> None:
    fake = FakeAClient()
    result = Orchestrator(store, fake).run(user_id="2", task_id="9", goal="action_items")

    assert result.status == "succeeded"
    assert result.reused is False
    assert result.llm_calls == 1
    assert result.total_tokens == 321
    assert fake.chat_calls == 1

    session = store.find_by_key("2", "9", "action_items")
    assert session["status"] == "succeeded"
    assert ISO_UTC.match(session["created_at"])
    assert ISO_UTC.match(session["started_at"])
    assert ISO_UTC.match(session["finished_at"])
    assert session["error_code"] is None

    steps = store.list_steps(session["id"])
    assert [step["tool"] for step in steps] == [
        "get_material",
        "search_related",
        "extract_actions",
        "report_usage",
    ]
    assert [step["step_no"] for step in steps] == [1, 2, 3, 4]
    assert all(step["status"] == "succeeded" for step in steps)
    assert steps[2]["tokens"] == 321
    assert store.get_meta(session["id"], "llm_calls") == "1"
    assert store.get_meta(session["id"], "total_tokens") == "321"


def test_artifact_contract_and_deterministic_reuse_fields(store: Store) -> None:
    """P6：action_items 来自 A 的 todos（原样）+ 最多 1 条跨材料；LLM 只保 summary/notes。"""
    result = Orchestrator(store, FakeAClient()).run(user_id="2", task_id="9", goal="action_items")
    artifact = result.artifact

    assert set(artifact) == {"summary", "action_items", "notes"}
    items = artifact["action_items"]
    assert [item["what"] for item in items] == ["提交预算初稿", "整理客户反馈清单", "补发上次纪要"]
    assert [item["source_task_id"] for item in items] == ["9", "9", "7"]
    for item in items:
        assert set(item) == {
            "id",
            "who",
            "what",
            "when",
            "source_turn",
            "source_task_id",
            "confidence",
            "evidence",
            "time_position",
            "owner_status",
            "priority",
            "dependency",
            "risk",
            "confirmation",
        }
        assert item["source_turn"] is None  # 确定性复用不带 turn
        assert item["source_task_id"] is not None
        assert item["confidence"] == 1.0
        assert item["confirmation"] == "pending"
    first, second, carried = items
    assert first["who"] == "张三" and first["when"] == "周五"
    assert second["who"] is None and second["when"] is None
    assert carried["source_task_id"] == "7"
    # P1b：负责人状态按材料原文判定；没有原文证据时证据/时间位置保持 null。
    assert first["owner_status"] == "explicit"
    assert second["owner_status"] == "unconfirmed"
    assert carried["owner_status"] == "unconfirmed"
    assert first["evidence"] is None or isinstance(first["evidence"], str)
    assert all(item["time_position"] is None for item in items)
    # LLM 的 summary/notes 保留，其 action_items 不再采用
    assert artifact["summary"] == "本周周会梳理出预算与客户反馈两条行动项。"
    assert artifact["notes"] == ["仅依据结构化摘要与待办"]
    assert "extra_field" not in first
    assert "model_comment" not in artifact


def test_context_and_database_never_contain_full_text(store: Store, tmp_path) -> None:
    fake = FakeAClient()
    Orchestrator(store, fake).run(user_id="2", task_id="9", goal="action_items")

    assert FULL_TRANSCRIPT not in fake.chat_requests[0]["messages"][1]["content"]
    request_context = json.loads(fake.chat_requests[0]["messages"][1]["content"])
    assert len(request_context["snippets"]) == 3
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
    assert counts["session"] == 1 and counts["step"] == 4 and counts["run_meta"] >= 3


def test_second_run_same_key_reuses_session_without_new_llm_call(store: Store) -> None:
    fake = FakeAClient()
    orchestrator = Orchestrator(store, fake)
    first = orchestrator.run(user_id="2", task_id="9", goal="action_items")
    steps_after_first = store.list_steps(first.session_id)

    second = orchestrator.run(user_id="2", task_id="9", goal="action_items")

    assert second.session_id == first.session_id
    assert second.reused is True
    assert second.status == "succeeded"
    assert second.artifact == first.artifact
    assert second.llm_calls == 1
    assert fake.chat_calls == 1
    assert fake.material_calls == 1
    assert len(store.list_steps(first.session_id)) == len(steps_after_first) == 4
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM session").fetchone()[0] == 1


def test_goal_is_part_of_idempotency_key(store: Store) -> None:
    fake = FakeAClient()
    orchestrator = Orchestrator(store, fake)
    first = orchestrator.run(user_id="2", task_id="9", goal="action_items")
    second = orchestrator.run(user_id="2", task_id="9", goal="weekly")

    assert first.session_id != second.session_id
    assert fake.chat_calls == 2
    assert fake.chat_requests[0]["messages"][0]["content"] != fake.chat_requests[1]["messages"][0]["content"]
    assert "weekly-review writer" in fake.chat_requests[1]["messages"][0]["content"]


def test_session_is_running_while_steps_execute(store: Store) -> None:
    observed: dict[str, str] = {}

    def probe(ctx) -> StepOutcome:
        row = store.get_session(ctx.session_id)
        observed["status"] = row["status"]
        observed["started_at"] = row["started_at"]
        ctx.artifact = {"summary": "s", "action_items": [], "notes": []}
        return StepOutcome()

    result = Orchestrator(store, FakeAClient()).run(
        user_id="2",
        task_id="9",
        goal="action_items",
        plan=[PlanStep(1, "probe", (), probe)],
    )

    assert observed["status"] == "running"
    assert ISO_UTC.match(observed["started_at"])
    assert result.status == "succeeded"
    assert store.get_session(result.session_id)["status"] == "succeeded"


def test_unknown_goal_fails_before_creating_a_session(store: Store, tmp_path) -> None:
    with pytest.raises(ValueError):
        Orchestrator(store, FakeAClient()).run(user_id="2", task_id="9", goal="unknown")
    assert not (tmp_path / "agent.db").exists()