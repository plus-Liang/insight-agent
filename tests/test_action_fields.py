"""P1b：行动项可验证字段（证据/时间位置/负责人状态/优先级/依赖/风险/确认状态）。

口径：证据只能来自材料原文（summary/keypoint/snippet），匹配不到就 null；
owner_status 按原文是否点名判定；priority/dependency/risk 只在原文明确时给；
confirmation 恒为 pending（模型/旧数据传 confirmed 也不采信）。
"""

from __future__ import annotations

import json
from typing import Any

from app.a_client import ChatResult
from app.tools.action_fields import enrich_action_items
from app.tools.actions import ExtractActionsTool


def material(
    *,
    summary: str = "摘要",
    keypoints: list[dict[str, Any]] | None = None,
    snippets: list[Any] | None = None,
    todos: list[dict[str, Any]] | None = None,
    task_id: int = 951,
) -> dict[str, Any]:
    return {
        "task": {"task_id": task_id, "user_id": "1", "status": "DONE", "scene": "meeting"},
        "result": {
            "task_id": task_id,
            "scene": "meeting",
            "summary": summary,
            "keypoints": keypoints or [],
            "snippets": snippets or [],
            "todos": todos or [],
        },
    }


def item(what: str, who: str | None = None, *, source: str = "951") -> dict[str, Any]:
    return {
        "id": "act-1",
        "who": who,
        "what": what,
        "when": None,
        "source_turn": None,
        "source_task_id": source,
        "confidence": 1.0,
    }


def test_951_evidence_owner_status_and_explicit_risk_are_extracted() -> None:
    data = material(
        summary="周会敲定方案、附件、直播预告文案和渠道拆分四项任务。",
        keypoints=[
            {"title": "渠道拆分节奏", "detail": "赵六补充渠道拆分按周三周四推进；原文明确了推进节奏，但未点名具体负责人。"},
            {"title": "附件整理分工", "detail": "李四负责整理附件；原文未给出截止时间。"},
            {"title": "方案提交节点", "detail": "张三需在明天下午三点前把方案发到群里；应优先安排。"},
        ],
        todos=[
            {"action": "推进渠道拆分", "who": "周会", "when": "周三周四", "done": False},
            {"action": "整理附件", "who": "李四", "when": None, "done": False},
            {"action": "把方案发到群里", "who": "张三", "when": "明天下午三点前", "done": False},
        ],
    )
    items = enrich_action_items(
        [
            item("推进渠道拆分", "周会"),
            item("整理附件", "李四"),
            item("把方案发到群里", "张三"),
        ],
        [data],
    )

    assert items[0]["evidence"] == "赵六补充渠道拆分按周三周四推进"
    assert "未点名" in items[0]["risk"]
    assert items[0]["owner_status"] == "ai_suggested"
    assert items[0]["time_position"] is None

    assert items[1]["evidence"] == "李四负责整理附件"
    assert "未给出" in items[1]["risk"]

    assert items[2]["evidence"] == "张三需在明天下午三点前把方案发到群里"
    assert items[2]["priority"] == "medium"  # 原文明确“优先”
    assert all(row["confirmation"] == "pending" for row in items)


def test_evidence_must_be_a_verbatim_source_sentence() -> None:
    data = material(
        keypoints=[{"title": "预算", "detail": "张三需在周五前提交预算初稿；这是明确的交付节点。"}],
        todos=[{"action": "提交预算初稿", "who": "张三", "when": "周五", "done": False}],
    )
    [row] = enrich_action_items([item("提交预算初稿", "张三")], [data])
    sources = [data["result"]["summary"], *[k["detail"] for k in data["result"]["keypoints"]]]
    assert row["evidence"] is not None
    assert any(row["evidence"] in source for source in sources), "evidence 必须是原文子串，不能改写"


def test_no_source_match_means_null_evidence_instead_of_fabrication() -> None:
    data = material(
        summary="这周只讨论了排期。",
        keypoints=[{"title": "排期", "detail": "排期下周再确认。"}],
        todos=[{"action": "联系投资人追加融资", "who": None, "when": None, "done": False}],
    )
    [row] = enrich_action_items([item("联系投资人追加融资")], [data])
    assert row["evidence"] is None
    assert row["time_position"] is None
    assert row["owner_status"] == "unconfirmed"
    assert row["priority"] is None
    assert row["dependency"] is None
    assert row["risk"] is None
    assert row["confirmation"] == "pending"


def test_time_position_uses_segment_start_or_line_never_invented() -> None:
    data = material(
        snippets=[
            {"text": "客户提到延迟，需要本周内给方案", "start": 12.4, "end": 16.0},
            {"text": "李四整理附件清单", "speaker": "李四", "line": 7},
        ],
        todos=[
            {"action": "给方案", "who": None, "when": None, "done": False},
            {"action": "整理附件清单", "who": "李四", "when": None, "done": False},
        ],
    )
    items = enrich_action_items([item("给方案"), item("整理附件清单", "李四")], [data])
    assert items[0]["time_position"] == "00:12"
    assert items[0]["evidence"] == "需要本周内给方案"
    assert items[1]["time_position"] == "第 7 行"
    assert items[1]["evidence"] == "李四整理附件清单"


def test_priority_only_from_explicit_keywords() -> None:
    cases = [
        ("提交材料：周五前必须完成，紧急", "high"),
        ("提交材料很重要，周五前完成", "medium"),
        ("优先提交材料，周五前完成", "medium"),
        ("提交材料不着急，低优先，下周再说", "low"),
        ("提交材料周五前完成即可", None),
    ]
    for text, expected in cases:
        data = material(
            keypoints=[{"title": "提交", "detail": text}],
            todos=[{"action": "提交材料", "who": "张三", "when": None, "done": False}],
        )
        [row] = enrich_action_items([item("提交材料", "张三")], [data])
        assert row["priority"] == expected, (text, row)


def test_dependency_and_risk_only_when_explicit_and_not_negated() -> None:
    data = material(
        keypoints=[
            {"title": "上线", "detail": "推进上线依赖合同签署完成；存在供应商延迟风险。"},
            {"title": "附件", "detail": "整理附件时未说明依赖关系，也没有风险描述。"},
        ],
        todos=[
            {"action": "推进上线", "who": "张三", "when": None, "done": False},
            {"action": "整理附件", "who": "李四", "when": None, "done": False},
        ],
    )
    items = enrich_action_items([item("推进上线", "张三"), item("整理附件", "李四")], [data])
    assert "依赖合同签署" in items[0]["dependency"]
    assert "供应商延迟风险" in items[0]["risk"]
    assert items[1]["dependency"] is None  # “未说明依赖”不是依赖
    assert items[1]["risk"] is None


def test_owner_status_ai_suggested_when_model_name_not_in_material() -> None:
    data = material(
        keypoints=[{"title": "预算", "detail": "周五前提交预算初稿。"}],
        todos=[{"action": "提交预算初稿", "who": None, "when": "周五", "done": False}],
    )
    [row] = enrich_action_items([item("提交预算初稿", "王五")], [data])
    assert row["owner_status"] == "ai_suggested"


def test_confirmation_is_always_pending_even_if_input_says_confirmed() -> None:
    data = material(todos=[{"action": "提交预算初稿", "who": "张三", "when": "周五", "done": False}])
    rows = enrich_action_items(
        [dict(item("提交预算初稿", "张三"), confirmation="confirmed")], [data]
    )
    assert rows[0]["confirmation"] == "pending"


class _ArtifactClient:
    def __init__(self, artifact: dict[str, Any]) -> None:
        self.artifact = artifact

    def chat(self, **_kwargs: Any) -> ChatResult:
        return ChatResult(
            content=json.dumps(self.artifact, ensure_ascii=False),
            model="fake",
            usage={"total_tokens": 10},
        )


def test_extract_actions_replaces_llm_fields_with_material_grounded_values() -> None:
    """模型自带的 evidence/owner_status 不可信：以材料原文重算，避免编证据。"""
    data = material(
        summary="周会明确：张三周五前提交预算初稿。",
        keypoints=[{"title": "预算", "detail": "张三需在周五前提交预算初稿。"}],
        todos=[{"action": "提交预算初稿", "who": "张三", "when": "周五", "done": False}],
    )
    llm = {
        "summary": "摘要",
        "action_items": [
            {
                "id": "llm-1",
                "who": "张三",
                "what": "提交预算初稿",
                "when": "周五",
                "source_turn": 1,
                "source_task_id": None,
                "confidence": 0.9,
                "evidence": "模型编的证据",
                "owner_status": "explicit",
                "confirmation": "confirmed",
            }
        ],
        "notes": [],
    }
    result = ExtractActionsTool(_ArtifactClient(llm)).run(data, [], "action_items", user_id="1")
    [row] = result.artifact["action_items"]
    assert row["evidence"] == "张三需在周五前提交预算初稿"
    assert row["confirmation"] == "pending"
    assert row["owner_status"] == "explicit"