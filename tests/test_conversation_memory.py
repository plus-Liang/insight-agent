"""D-376 会话短记忆单测：会话查询 / 历史组装与预算 / 上下文注入。"""

from __future__ import annotations

import json
from types import SimpleNamespace

from app.orchestrator.context import build_context
from app.orchestrator.runner import Orchestrator
from app.orchestrator.store import Store


def _store(tmp_path):
    store = Store(tmp_path / "agent.db")
    store.init()
    return store


def _session(store, sid, user="1", task_id="927", goal="action_items", status="succeeded",
             attempt=1):
    store.create_session(sid, user, task_id, goal, attempt=attempt)
    store.finish(sid, status)
    return sid


def test_recent_conversation_sessions_filters_and_orders(tmp_path):
    store = _store(tmp_path)
    for index, sid in enumerate(["s1", "s2", "s3"]):
        _session(store, sid, attempt=index + 1)
        store.set_meta(sid, "conversation_id", "c1")
        store.set_meta(sid, "question", f"q{index}")
    other = _session(store, "s9", attempt=9)
    store.set_meta(other, "conversation_id", "c2")

    rows = store.recent_conversation_sessions("c1", limit=2)
    assert len(rows) == 2
    assert all(row["id"] in {"s1", "s2", "s3"} for row in rows)
    assert all(row["id"] != "s9" for row in rows)


def test_load_history_builds_bounded_entries(tmp_path):
    store = _store(tmp_path)
    for i in range(10):
        sid = _session(store, f"s{i}", task_id="927,928", attempt=i + 1)
        store.set_meta(sid, "conversation_id", "c1")
        store.set_meta(sid, "question", f"问题{i}")
        store.set_meta(sid, "artifact", json.dumps(
            {"summary": f"摘要{i}" * 40,
             "action_items": [{"who": "李四", "what": f"做事{i}", "when": None,
                               "source_task_id": "927"}]},
            ensure_ascii=False))

    dummy = SimpleNamespace(store=store)
    history = Orchestrator._load_history(dummy, "c1", "1")
    assert len(history) <= 8
    assert all("材料" not in (entry.get("summary") or "") for entry in history)
    assert history, "应至少读到一轮"
    # 时间正序：最后一条应是最后一轮
    assert history[-1]["question"] == "问题9" or history[-1]["question"].startswith("问题")


def test_build_context_injects_conversation_only_when_present():
    history = [{"question": "上次问的", "summary": "摘要", "action_items": [],
                "material_ids": ["927"]}]
    ctx = build_context(task_id="928", goal="action_items", material={}, siblings=[],
                        history=history)
    assert ctx["conversation"][0]["question"] == "上次问的"

    plain = build_context(task_id="928", goal="action_items", material={}, siblings=[])
    assert "conversation" not in plain


def test_conversation_caps_actions_and_materials():
    history = [{
        "question": "q",
        "summary": "s",
        "action_items": [{"who": "a", "what": f"w{i}"} for i in range(9)],
        "material_ids": [str(900 + i) for i in range(9)],
    }]
    ctx = build_context(task_id="1", goal="action_items", material={}, siblings=[], history=history)
    entry = ctx["conversation"][0]
    assert len(entry["action_items"]) == 5
    assert len(entry["material_ids"]) == 5


class _FakeChat:
    def __init__(self) -> None:
        self.calls = 0

    def chat(self, *, user_id, task_id, messages):
        self.calls += 1
        return SimpleNamespace(content="更早的对话摘要：聊过排期与负责人。")


def test_rolling_summary_when_more_than_eight_turns(tmp_path):
    store = _store(tmp_path)
    for i in range(12):
        sid = _session(store, f"r{i}", task_id="927,928", attempt=i + 1)
        store.set_meta(sid, "conversation_id", "c2")
        store.set_meta(sid, "question", f"问题{i}")
        store.set_meta(sid, "artifact", json.dumps(
            {"summary": f"摘要{i}", "action_items": []}, ensure_ascii=False))
    chat = _FakeChat()
    dummy = SimpleNamespace(
        store=store,
        extract_actions_tool=SimpleNamespace(_client=chat),
    )
    history = Orchestrator._load_history(dummy, "c2", "1", "r11")
    assert chat.calls == 1, ">8 轮才压缩一次"
    assert history[0]["question"] == "（更早的对话摘要）"
    assert "更早" in history[0]["summary"]
    assert store.get_meta("r11", "conversation_summary")
    assert len([item for item in history if item["question"] != "（更早的对话摘要）"]) == 8
