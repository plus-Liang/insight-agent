"""US-U10 跨材料：两条同 scene 任务，第二次输出带入第一次未完成 todo。"""

from __future__ import annotations

import json

from fakes import TRANSCRIPT, TwoTaskFakeA

from app.orchestrator.runner import Orchestrator
from app.orchestrator.store import Store


def test_second_task_carries_prior_unfinished_todo_with_source_task_id(tmp_path) -> None:
    store = Store(tmp_path / "agent.db")
    fake = TwoTaskFakeA()
    orchestrator = Orchestrator(store, fake)

    first = orchestrator.run(user_id="2", task_id="1", goal="action_items")
    second = orchestrator.run(user_id="2", task_id="2", goal="action_items")

    assert first.status == "succeeded"
    assert second.status == "succeeded"
    assert first.session_id != second.session_id
    assert fake.chat_calls == 2

    # 第一次自己的未完成 todo：带 source_turn
    first_whats = {item["what"] for item in first.artifact["action_items"]}
    assert {"补发上周纪要", "确认预算"} <= first_whats
    assert "已完成的历史事项" not in first_whats

    # 第二次带入第一次未完成 todo：A 形状 owner/deadline → who/when；who/what 与原文一致，且带 source_task_id=1
    carried = [item for item in second.artifact["action_items"] if item["source_task_id"] == "1"]
    assert {item["what"] for item in carried} == {"补发上周纪要", "确认预算"}
    carried_todo = next(item for item in carried if item["what"] == "补发上周纪要")
    assert (carried_todo["who"], carried_todo["when"]) == ("李四", "周一")
    assert carried_todo["source_turn"] is None
    assert all(item["source_turn"] is not None or item["source_task_id"] is not None
               for item in second.artifact["action_items"])

    # 已完成的历史 todo 不带入第二次产物，也不进上下文
    second_serialized = json.dumps(second.artifact, ensure_ascii=False)
    assert "已完成的历史事项" not in second_serialized
    context = json.loads(fake.chat_requests[1]["messages"][1]["content"])
    related_actions = [todo["action"] for item in context["related"] for todo in item["todos"]]
    assert related_actions == ["补发上周纪要", "确认预算"]
    assert all(todo["source_task_id"] == "1" for item in context["related"] for todo in item["todos"])

    # 两条任务各自的 step 都完整；任一步骤失败即会话失败（此处全成功）
    assert [step["tool"] for step in second.steps] == [
        "get_material",
        "search_related",
        "extract_actions",
        "report_usage",
    ]
    assert all(step["status"] == "succeeded" for step in second.steps)

    # 全文不进上下文/产物/数据库
    assert TRANSCRIPT not in second_serialized
    assert TRANSCRIPT not in fake.chat_requests[1]["messages"][1]["content"]
    db_bytes = (tmp_path / "agent.db").read_bytes().decode("utf-8", errors="ignore")
    assert "CROSS_TRANSCRIPT_MARKER" not in db_bytes