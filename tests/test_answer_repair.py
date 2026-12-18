"""D-405：引用核验 + 不过关补全一次。

核验是**确定性**的：quote 必须逐字出现在材料证据里（去空白/标点后比对）；
补全只做一次，仍不过关就把 quote 置空（保留 task_id），绝不编造。
"""

from __future__ import annotations

import json

import pytest

from app.tools.answer import AnswerQuestionTool
from app.a_client import ChatResult

MATERIALS = [
    {
        "task": {"task_id": "951", "user_id": "2", "status": "DONE"},
        "result": {
            "summary": "预算周五前出初稿",
            "keypoints": [{"title": "预算", "detail": "周五前出初稿，抄送张三"}],
            "snippets": [{"text": "张三：预算周五前给出来，先发我看看。"}],
        },
    },
    {
        "task": {"task_id": "952", "user_id": "2", "status": "DONE"},
        "result": {"summary": "客户反馈待整理", "keypoints": [], "snippets": []},
    },
]


class _Client:
    """按顺序返回预设 content；记录每次调用的 messages。"""

    def __init__(self, *contents: str) -> None:
        self.contents = list(contents)
        self.requests: list[dict] = []

    def chat(self, **kwargs) -> ChatResult:
        self.requests.append(kwargs)
        index = min(len(self.requests) - 1, len(self.contents) - 1)
        return ChatResult(content=self.contents[index], model="fake", usage={"total_tokens": 10})


def _answer(sources: list[dict], summary: str = "预算周五前出初稿。") -> str:
    return json.dumps({"summary": summary, "notes": [], "sources": sources}, ensure_ascii=False)


def test_verbatim_quote_passes_without_repair() -> None:
    client = _Client(_answer([{"task_id": 951, "turn": 1, "quote": "预算周五前给出来"}]))

    result = AnswerQuestionTool(client).run(MATERIALS, "预算什么时候给？", user_id="2",
                                            anchor_task_id="951")

    assert result.llm_calls == 1
    assert result.artifact["sources"][0]["quote"] == "预算周五前给出来"


def test_whitespace_and_punctuation_differences_still_pass() -> None:
    client = _Client(_answer([{"task_id": 951, "turn": None, "quote": "预算 周五前，给出来"}]))

    result = AnswerQuestionTool(client).run(MATERIALS, "预算什么时候给？", user_id="2",
                                            anchor_task_id="951")

    assert result.llm_calls == 1
    assert result.artifact["sources"][0]["quote"] == "预算 周五前，给出来"


def test_bad_quote_triggers_one_repair_and_uses_fixed_output() -> None:
    client = _Client(
        _answer([{"task_id": 951, "turn": 1, "quote": "预算下周一给出来"}]),  # 编的
        _answer([{"task_id": 951, "turn": 1, "quote": "预算周五前给出来"}]),  # 修正
    )

    result = AnswerQuestionTool(client).run(MATERIALS, "预算什么时候给？", user_id="2",
                                            anchor_task_id="951")

    assert result.llm_calls == 2
    assert result.tokens == 20
    assert result.artifact["sources"][0]["quote"] == "预算周五前给出来"
    # 第二次调用带上了"哪条引用找不到"的反馈
    repair_prompt = client.requests[1]["messages"][-1]["content"]
    assert "预算下周一给出来" in repair_prompt and "找不到原文" in repair_prompt


def test_repair_failing_again_drops_quote_but_keeps_source() -> None:
    bad = _answer([{"task_id": 951, "turn": 1, "quote": "预算下周一给出来"}])
    client = _Client(bad, bad)

    result = AnswerQuestionTool(client).run(MATERIALS, "预算什么时候给？", user_id="2",
                                            anchor_task_id="951")

    assert result.llm_calls == 2
    source = result.artifact["sources"][0]
    assert source["task_id"] == 951          # 来源保留
    assert source["quote"] is None           # 引用置空，不编造


def test_invalid_json_on_repair_keeps_original_summary_and_drops_bad_quote() -> None:
    client = _Client(
        _answer([{"task_id": 951, "turn": 1, "quote": "预算下周一给出来"}]),
        "这不是 JSON",
    )

    result = AnswerQuestionTool(client).run(MATERIALS, "预算什么时候给？", user_id="2",
                                            anchor_task_id="951")

    assert result.llm_calls == 2
    assert result.artifact["summary"] == "预算周五前出初稿。"
    assert result.artifact["sources"][0]["quote"] is None


def test_short_or_missing_quote_is_not_checked() -> None:
    client = _Client(_answer([
        {"task_id": 951, "turn": 1, "quote": "预算"},
        {"task_id": 952, "turn": None, "quote": None},
    ]))

    result = AnswerQuestionTool(client).run(MATERIALS, "预算什么时候给？", user_id="2",
                                            anchor_task_id="951")

    assert result.llm_calls == 1  # 太短的引用不触发补全


def test_quote_from_another_material_is_rejected() -> None:
    # 951 的引用拿到 952 的材料里找不到
    client = _Client(
        _answer([{"task_id": 952, "turn": None, "quote": "预算周五前给出来"}]),
        _answer([{"task_id": 952, "turn": None, "quote": None}]),
    )

    result = AnswerQuestionTool(client).run(MATERIALS, "客户反馈呢？", user_id="2",
                                            anchor_task_id="951")

    assert result.llm_calls == 2
    assert result.artifact["sources"][0]["quote"] is None


def test_repair_keeps_material_ids_and_field_whitelist() -> None:
    client = _Client(
        _answer([{"task_id": 951, "turn": 1, "quote": "编的引用啊"}]),
        json.dumps({
            "summary": "预算周五前出初稿。",
            "notes": ["仅依据摘要"],
            "sources": [{"task_id": 951, "turn": 1, "quote": "预算周五前出初稿"}],
            "action_items": [{"what": "旧字段应被丢弃"}],
        }, ensure_ascii=False),
    )

    result = AnswerQuestionTool(client).run(MATERIALS, "预算什么时候给？", user_id="2",
                                            anchor_task_id="951")

    assert set(result.artifact) == {"summary", "notes", "sources"}
    assert result.artifact["sources"][0]["quote"] == "预算周五前出初稿"