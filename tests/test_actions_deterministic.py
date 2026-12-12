"""P6 确定性 action_items：A 已清洗 todos 原样复用，LLM 只保 summary/notes。

口径（写死）：
- 当前材料未完成 todo → ``what=action``、``who/when`` 原样、``source_task_id=当前``、
  ``source_turn=None``、``confidence=1.0``。
- 来源归属：当前 todo 与 related 未完成 todo 是同一件事（归一化 action 相同，或中文
  2-gram Jaccard ≥ 0.6，且 who 一致）→ ``source_task_id`` 改指 related、
  ``source_turn`` 有就沿用、``carried_over=True``；what/who/when 保留当前值。
  一条 related 只归属一次；当前 todo 本身不删除。
- 总数上限 5；跨材料最多追加 1 条未被归属的未完成项（source 指向该 sibling）。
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


def _sibling(task_id: str, todos: list[dict[str, Any]]) -> dict[str, Any]:
    return {"task_id": task_id, "scene": "meeting", "summary": f"历史材料 {task_id}", "todos": todos}


def test_p5_002_shape_repeated_tail_payment_todo_is_attributed_to_origin_material() -> None:
    """p5-002 形状：947 复述 946 的“尾款工单”→ source=946，what/who/when 保留当前值。"""

    todos = [
        {"action": "按批注改完图文初稿", "owner": "王五", "deadline": "周三前", "done": False},
        {
            "action": "盯尾款工单至本周五，未关闭升级给张三",
            "owner": "李四",
            "deadline": "本周五",
            "done": False,
        },
        {"action": "按原计划周三周四推进渠道拆分", "owner": "赵六", "deadline": "周三周四", "done": False},
    ]
    siblings = [
        _sibling(
            "946",
            [
                {"action": "提交短视频脚本", "who": "王五", "when": "周四", "done": False, "source_task_id": "946"},
                {
                    "action": "盯尾款工单至本周五，未关闭升级给张三",
                    "who": "李四",
                    "when": "这周内",
                    "done": False,
                    "source_task_id": "946",
                    "source_turn": 4,
                },
            ],
        )
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(947, todos), siblings, "weekly")

    items = result.artifact["action_items"]
    carried = [item for item in items if item["what"] == "盯尾款工单至本周五，未关闭升级给张三"]
    assert len(carried) == 1  # 归属后不会再作为追加项重复出现
    assert carried[0]["source_task_id"] == "946"
    assert carried[0]["source_turn"] == 4  # related 有 source_turn 就沿用
    assert carried[0]["carried_over"] is True
    # what/who/when 保留当前材料：when 是 947 的“本周五”，不是 946 的“这周内”
    assert (carried[0]["who"], carried[0]["when"]) == ("李四", "本周五")
    # 当前 todo 不删除：未命中的仍归当前任务，且不带 carried_over
    assert items[0]["what"] == "按批注改完图文初稿"
    assert items[0]["source_task_id"] == "947"
    assert "carried_over" not in items[0]


def test_p5_001_shape_repeated_template_todo_is_attributed_to_origin_material() -> None:
    """p5-001 形状：945 复述 944 已建待办“提交新短信模板审核”→ source=944。"""

    todos = [
        {"action": "整理补发记录存档，供以后审计", "owner": "王五", "deadline": None, "done": False},
        {"action": "提交新短信模板审核", "owner": "王五", "deadline": None, "done": False},
    ]
    siblings = [
        _sibling(
            "944",
            [{"action": "提交新短信模板审核", "who": "王五", "when": None, "done": False}],
        )
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(945, todos), siblings, "action_items")

    items = result.artifact["action_items"]
    assert [item["source_task_id"] for item in items] == ["945", "944"]
    assert items[1]["carried_over"] is True
    assert items[0]["what"] == "整理补发记录存档，供以后审计"


def test_near_identical_action_is_attributed_by_chinese_bigram_similarity() -> None:
    """不是逐字相同，但中文 2-gram Jaccard ≥ 0.6 且 who 一致 → 仍归属。"""

    todos = [
        {
            "action": "安排两人写联调报告并带退避间隔对比数据",
            "owner": "李四",
            "deadline": "周五",
            "done": False,
        }
    ]
    siblings = [
        _sibling(
            "944",
            [
                {
                    "action": "安排两人写联调报告、带退避间隔对比数据",
                    "who": "李四",
                    "when": None,
                    "done": False,
                }
            ],
        )
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(945, todos), siblings, "action_items")

    item = result.artifact["action_items"][0]
    assert item["source_task_id"] == "944"
    assert item["carried_over"] is True
    assert item["what"] == "安排两人写联调报告并带退避间隔对比数据"  # 文本不被改写


def test_below_threshold_paraphrase_keeps_current_source() -> None:
    """相似但没到阈值（真实 p5-002 的“直播预告文案”≈0.42）→ 不归属，保持 current。"""

    todos = [
        {"action": "周五前提交直播预告文案", "owner": "王五", "deadline": "周五之前", "done": False}
    ]
    siblings = [
        _sibling("946", [{"action": "定稿直播预告文案", "who": "王五", "when": "周五", "done": False}])
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(947, todos), siblings, "action_items")

    current_item = result.artifact["action_items"][0]
    assert current_item["source_task_id"] == "947"
    assert "carried_over" not in current_item


def test_dissimilar_action_is_never_attributed() -> None:
    todos = [{"action": "确认预算", "owner": "王五", "deadline": None, "done": False}]
    siblings = [
        _sibling("946", [{"action": "提交短视频脚本", "who": "王五", "when": "周四", "done": False}])
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(947, todos), siblings, "action_items")

    assert result.artifact["action_items"][0]["source_task_id"] == "947"


def test_who_mismatch_is_never_attributed() -> None:
    """action 相同但 who 不同 → 不是同一件事，保持 current。"""

    todos = [{"action": "提交新短信模板审核", "owner": "王五", "deadline": None, "done": False}]
    siblings = [
        _sibling("944", [{"action": "提交新短信模板审核", "who": "李四", "when": None, "done": False}])
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(945, todos), siblings, "action_items")

    current_item = result.artifact["action_items"][0]
    assert current_item["source_task_id"] == "945"
    assert "carried_over" not in current_item


def test_one_side_null_who_is_never_attributed() -> None:
    todos = [{"action": "确认预算", "owner": "王五", "deadline": None, "done": False}]
    siblings = [
        _sibling("946", [{"action": "确认预算", "who": None, "when": None, "done": False}])
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(947, todos), siblings, "action_items")

    assert result.artifact["action_items"][0]["source_task_id"] == "947"


def test_both_null_who_still_attributes_by_action() -> None:
    todos = [{"action": "确认预算", "owner": None, "deadline": None, "done": False}]
    siblings = [
        _sibling("946", [{"action": "确认预算", "who": None, "when": None, "done": False}])
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(947, todos), siblings, "action_items")

    item = result.artifact["action_items"][0]
    assert item["source_task_id"] == "946"
    assert item["carried_over"] is True


def test_same_related_todo_is_attributed_only_once() -> None:
    """一条 related todo 只归属一次：第二条相似当前项保持 current。"""

    todos = [
        {"action": "整理补发记录存档，供以后审计", "owner": "王五", "deadline": None, "done": False},
        {"action": "整理补发记录存档供以后审计", "owner": "王五", "deadline": None, "done": False},
    ]
    siblings = [
        _sibling("944", [{"action": "整理补发记录存档，供以后审计", "who": "王五", "when": None, "done": False}])
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(945, todos), siblings, "action_items")

    items = result.artifact["action_items"]
    assert [item["source_task_id"] for item in items] == ["944", "945"]
    assert items[0]["carried_over"] is True
    assert "carried_over" not in items[1]


def test_attributed_related_todo_is_not_appended_again() -> None:
    """归属用掉的 related todo 不再作为追加项出现；追加下一条不同的未完成项。"""

    todos = [
        {"action": "事项1", "owner": "负责人1", "deadline": "周1", "done": False},
        {"action": "盯尾款工单至本周五，未关闭升级给张三", "owner": "李四", "deadline": "本周五", "done": False},
        {"action": "事项3", "owner": "负责人3", "deadline": "周3", "done": False},
        {"action": "事项4", "owner": "负责人4", "deadline": "周4", "done": False},
    ]
    siblings = [
        _sibling(
            "946",
            [
                {"action": "盯尾款工单至本周五，未关闭升级给张三", "who": "李四", "when": "本周五", "done": False},
                {"action": "提交短视频脚本", "who": "王五", "when": "周四", "done": False},
            ],
        )
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(947, todos), siblings, "weekly")

    items = result.artifact["action_items"]
    assert len(items) == 5
    assert [item["what"] for item in items].count("盯尾款工单至本周五，未关闭升级给张三") == 1
    appended = [item for item in items if item["what"] == "提交短视频脚本"]
    assert len(appended) == 1
    assert appended[0]["source_task_id"] == "946"


def test_multiple_attributions_stay_within_five_actions() -> None:
    todos = [
        {"action": "提交新短信模板审核", "owner": "王五", "deadline": None, "done": False},
        {"action": "确认预算", "owner": "王五", "deadline": None, "done": False},
        {"action": "整理补发记录存档，供以后审计", "owner": "王五", "deadline": None, "done": False},
        {"action": "事项4", "owner": "负责人4", "deadline": "周4", "done": False},
        {"action": "事项5", "owner": "负责人5", "deadline": "周5", "done": False},
        {"action": "事项6", "owner": "负责人6", "deadline": "周6", "done": False},
        {"action": "事项7", "owner": "负责人7", "deadline": "周7", "done": False},
    ]
    siblings = [
        _sibling(
            "944",
            [
                {"action": "提交新短信模板审核", "who": "王五", "when": None, "done": False},
                {"action": "整理补发记录存档，供以后审计", "who": "王五", "when": None, "done": False},
                {"action": "编写短信降级方案并发群", "who": "王五", "when": "周五前", "done": False},
            ],
        )
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(945, todos), siblings, "action_items")

    items = result.artifact["action_items"]
    assert len(items) == 5
    assert [item["source_task_id"] for item in items].count("944") == 3  # 2 条归属 + 1 条追加
    assert [item["id"] for item in items] == ["act-1", "act-2", "act-3", "act-4", "act-5"]


def test_without_siblings_every_action_stays_current() -> None:
    todos = [
        {"action": "盯尾款工单至本周五，未关闭升级给张三", "owner": "李四", "deadline": "本周五", "done": False},
        {"action": "确认预算", "owner": None, "deadline": None, "done": False},
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(947, todos), [], "weekly")

    items = result.artifact["action_items"]
    assert [item["source_task_id"] for item in items] == ["947", "947"]
    assert all("carried_over" not in item for item in items)


def test_sibling_todo_sourced_from_current_task_is_not_attributed() -> None:
    """脏数据：sibling 里带着 source_task_id=当前 task 的旧 todo → 不归属到当前任务。"""

    todos = [{"action": "确认预算", "owner": "王五", "deadline": None, "done": False}]
    siblings = [
        _sibling(
            "M9",
            [{"action": "确认预算", "who": "王五", "when": None, "done": False, "source_task_id": "947"}],
        )
    ]
    result = ExtractActionsTool(ArtifactClient()).run(_material(947, todos), siblings, "weekly")

    item = result.artifact["action_items"][0]
    assert item["source_task_id"] == "947"
    assert "carried_over" not in item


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