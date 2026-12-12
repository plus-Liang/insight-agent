"""P6 确定性 action_items：A 已清洗 todos 原样复用，LLM 只保 summary/notes。

口径（写死）：
- 当前材料未完成 todo → ``what=action``、``who/when`` 原样、``source_task_id=当前``、
  ``source_turn=None``、``confidence=1.0``。
- 总数上限 5；跨材料最多追加 1 条未完成项（source 指向该 sibling）。
- 去重键 ``(action, who, source_task_id)``；``done is True`` 不产出。
- 当前材料没有可用未完成 todo → 保留 LLM 的 action_items（兜底）。
"""

from __future__ import annotations

import json
from typing import Any

from app.a_client import ChatResult
from app.tools.actions import ExtractActionsTool

LLM_ARTIFACT = {
    "summary": "LLM 摘要必须保留",
    "action_items": [
        {
            "id": "llm-1",
            "who": "改写的人",
            "what": "LLM 改写后的行动项",
            "when": "某天",
            "source_turn": 2,
            "source_task_id": None,
            "confidence": 0.4,
        }
    ],
    "notes": ["LLM 备注必须保留"],
}


class ArtifactClient:
    """只回固定 JSON 的 A 代理替身；不联网、不跑模型。"""

    def __init__(self, artifact: dict[str, Any] | None = None) -> None:
        self.artifact = artifact or LLM_ARTIFACT
        self.chat_requests: list[dict[str, Any]] = []

    def chat(self, **kwargs) -> ChatResult:
        self.chat_requests.append(kwargs)
        return ChatResult(
            content=json.dumps(self.artifact, ensure_ascii=False),
            model="fake",
            usage={"total_tokens": 20},
        )


def _material(task_id: int | str, todos: list[dict[str, Any]], *, summary: str = "摘要") -> dict[str, Any]:
    return {
        "task": {"task_id": task_id, "user_id": "2", "status": "DONE", "scene": "meeting"},
        "result": {"task_id": task_id, "scene": "meeting", "summary": summary, "todos": todos},
    }


def _todos(count: int, *, prefix: str = "事项") -> list[dict[str, Any]]:
    return [
        {"action": f"{prefix}{index}", "owner": f"负责人{index}", "deadline": f"周{index}", "done": False}
        for index in range(1, count + 1)
    ]


def test_four_todos_are_reused_verbatim_with_current_source_task_id() -> None:
    """task 945 形状（4 条干净 todos）：原样输出、来源=当前任务、不覆盖 who/when。"""

    todos = [
        {"action": "安排两人写调度器联调报告并带退避间隔对比数据", "owner": "李四", "deadline": "周五晚之前", "done": False},
        {"action": "整理验证码补发记录存档供审计", "owner": "王五", "deadline": None, "done": False},
        {"action": "王五：直播预告文案周五之前肯定给，别拖到下周。", "owner": None, "deadline": None, "done": False},
        {"action": "确认预算", "owner": None, "deadline": None, "done": False},
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(945, todos), [], "action_items", user_id="2")

    items = result.artifact["action_items"]
    assert [item["what"] for item in items] == [
        "安排两人写调度器联调报告并带退避间隔对比数据",
        "整理验证码补发记录存档供审计",
        "直播预告文案周五之前肯定给，别拖到下周。",  # 只剥说话人前缀，正文原样
        "确认预算",
    ]
    assert [(item["who"], item["when"]) for item in items] == [
        ("李四", "周五晚之前"),
        ("王五", None),
        ("王五", None),
        (None, None),
    ]
    for index, item in enumerate(items, start=1):
        assert item["id"] == f"act-{index}"
        assert item["source_task_id"] == "945"
        assert item["source_turn"] is None
        assert item["confidence"] == 1.0
    # LLM 只保 summary/notes；其改写过的 action_items 被替换
    assert result.artifact["summary"] == "LLM 摘要必须保留"
    assert result.artifact["notes"] == ["LLM 备注必须保留"]
    assert all(item["what"] != "LLM 改写后的行动项" for item in items)


def test_nine_todos_are_capped_to_five_in_original_order() -> None:
    """task 947 形状（9 条 todos）：按原顺序取前 5 条，不重排、不摘要。"""

    result = ExtractActionsTool(ArtifactClient()).run(_material(947, _todos(9)), [], "action_items")

    items = result.artifact["action_items"]
    assert [item["what"] for item in items] == [f"事项{index}" for index in range(1, 6)]
    assert [item["source_task_id"] for item in items] == ["947"] * 5
    assert [item["confidence"] for item in items] == [1.0] * 5


def test_nine_todos_reserve_one_slot_for_one_related_pending_item() -> None:
    """9 条当前 todos + 跨材料未完成项：当前取 4 条，追加 1 条 source=M1。"""

    siblings = [
        {
            "task_id": "M1",
            "scene": "meeting",
            "summary": "上一次会",
            "todos": [
                {"action": "补发上周纪要", "who": "李四", "when": "周一", "done": False, "source_task_id": "M1"},
                {"action": "确认预算", "who": "王五", "when": None, "done": False, "source_task_id": "M1"},
            ],
        }
    ]
    result = ExtractActionsTool(ArtifactClient()).run(
        _material(947, _todos(9)), siblings, "action_items"
    )

    items = result.artifact["action_items"]
    assert len(items) == 5
    assert [item["what"] for item in items] == ["事项1", "事项2", "事项3", "事项4", "补发上周纪要"]
    assert [item["source_task_id"] for item in items] == ["947", "947", "947", "947", "M1"]
    carried = items[-1]
    assert (carried["who"], carried["when"], carried["source_turn"]) == ("李四", "周一", None)
    assert carried["confidence"] == 1.0


def test_no_related_todos_lets_current_todos_fill_all_five_slots() -> None:
    result = ExtractActionsTool(ArtifactClient()).run(_material(947, _todos(9)), [], "action_items")
    assert len(result.artifact["action_items"]) == 5
    assert {item["source_task_id"] for item in result.artifact["action_items"]} == {"947"}


def test_related_item_is_skipped_when_source_is_current_task() -> None:
    """siblings 里混入当前 task 的 todo（脏数据/同 task）时不重复追加。"""

    siblings = [
        {
            "task_id": "9",
            "todos": [
                {"action": "事项1", "who": "负责人1", "when": "周1", "done": False, "source_task_id": "9"}
            ],
        },
        {
            "task_id": "M1",
            "todos": [
                {"action": "补发上周纪要", "who": "李四", "when": "周一", "done": False, "source_task_id": "M1"}
            ],
        },
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(9, _todos(2)), siblings, "action_items")

    source_ids = [item["source_task_id"] for item in result.artifact["action_items"]]
    assert source_ids == ["9", "9", "M1"]


def test_duplicate_action_who_source_is_kept_once() -> None:
    todos = [
        {"action": "准备周报", "owner": "张三", "deadline": "周五", "done": False},
        {"action": "准备周报", "owner": "张三", "deadline": "周五", "done": False},
        {"action": "整理客户反馈清单", "owner": None, "deadline": None, "done": False},
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(9, todos), [], "action_items")

    items = result.artifact["action_items"]
    assert [item["what"] for item in items] == ["准备周报", "整理客户反馈清单"]
    assert [item["id"] for item in items] == ["act-1", "act-2"]


def test_done_todos_never_become_action_items() -> None:
    todos = [
        {"action": "未完成事项", "owner": "张三", "deadline": "周五", "done": False},
        {"action": "已完成的历史事项", "owner": "王五", "deadline": None, "done": True},
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(9, todos), [], "action_items")

    assert [item["what"] for item in result.artifact["action_items"]] == ["未完成事项"]


def test_no_todos_keeps_llm_action_items_as_fallback() -> None:
    """当前材料与 siblings 都没有可用 todo → 保留 LLM 的 action_items。"""

    result = ExtractActionsTool(ArtifactClient()).run(_material(9, []), [], "action_items")

    assert result.artifact["action_items"] == [
        {
            "id": "llm-1",
            "who": "改写的人",
            "what": "LLM 改写后的行动项",
            "when": "某天",
            "source_turn": 2,
            "source_task_id": None,
            "confidence": 0.4,
        }
    ]


def test_all_todos_done_keeps_llm_action_items() -> None:
    todos = [{"action": "已完成事项", "owner": "张三", "deadline": None, "done": True}]
    result = ExtractActionsTool(ArtifactClient()).run(_material(9, todos), [], "action_items")
    assert [item["id"] for item in result.artifact["action_items"]] == ["llm-1"]


def test_context_still_never_contains_transcript_or_related_transcript() -> None:
    material = _material(9, _todos(1))
    material["result"]["transcript"] = "LEAK_TRANSCRIPT"
    siblings = [
        {
            "task_id": "M1",
            "summary": "历史",
            "todos": [
                {"action": "历史未完成", "who": "李四", "when": None, "done": False, "source_task_id": "M1"}
            ],
            "transcript": "RELATED_LEAK_TRANSCRIPT",
        }
    ]
    client = ArtifactClient()
    result = ExtractActionsTool(client).run(material, siblings, "action_items")

    sent = client.chat_requests[0]["messages"][1]["content"]
    assert "LEAK_TRANSCRIPT" not in sent
    assert "RELATED_LEAK_TRANSCRIPT" not in sent
    assert json.loads(sent)["material"]["todos"][0]["action"] == "事项1"
    assert len(result.artifact["action_items"]) == 2