"""P6-C3b 语义判定单测：不联网、不调真 LLM（httpx.MockTransport 注入）。"""

from __future__ import annotations

import json

import httpx
import pytest

from eval.p6 import semantic
from eval.p6.semantic import (
    JUDGE_PROMPT_VERSION,
    ActionView,
    InternalChatClient,
    JudgeCache,
    JudgeError,
    JudgeParseError,
    SemanticJudge,
    SimulatedJudge,
    judge_cost,
    match_actions,
    parse_judge_content,
    parse_judge_verdict,
    shortlist,
    similarity,
    who_equal,
)


def _client(handler) -> InternalChatClient:
    return InternalChatClient("http://a.invalid", "token-x", transport=httpx.MockTransport(handler))


def _reply(equivalent: bool, *, reason: str = "reason") -> httpx.Response:
    content = json.dumps({"equivalent": equivalent, "reason": reason}, ensure_ascii=False)
    return httpx.Response(
        200,
        json={
            "content": content,
            "model": "deepseek-flash",
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        },
    )


def _view(item_id: str, who, what: str, when=None, source=None) -> ActionView:
    return ActionView(item_id, who, what, when, source)


def test_normalized_exact_match_keeps_chinese_and_drops_punctuation() -> None:
    expected = [_view("s#a1", "张三", "周五前提交预算初稿！", "周五")]
    outputs = [_view("o1", "张三", "周五前 提交预算初稿", "周五")]
    outcome = match_actions(expected, outputs, None, task_id=1)
    assert (outcome.tp, outcome.fp, outcome.fn) == (1, 0, 0)
    assert outcome.exact_pairs == 1

    expected = [_view("s#a1", None, "Submit-PR 说明", None)]
    outputs = [_view("o1", "", "submit pr 说明", None)]
    assert match_actions(expected, outputs, None, task_id=1).tp == 1


def test_who_must_match_and_null_equals_empty() -> None:
    expected = [_view("s#a1", "张三", "同一件事")]
    outputs = [_view("o1", "李四", "同一件事")]
    outcome = match_actions(expected, outputs, None, task_id=1)
    assert (outcome.tp, outcome.fp, outcome.fn) == (0, 1, 1)
    assert who_equal(None, "") is True
    assert who_equal(None, "张三") is False
    assert who_equal("张三", " 张三 ") is True


def test_shortlist_top3_excludes_who_mismatch() -> None:
    expected = _view("s#a1", "张三", "周五前提交预算初稿")
    outputs = [
        _view("o0", "张三", "提交预算初稿"),
        _view("o1", "张三", "预算初稿周五交"),
        _view("o2", "张三", "周五前交预算初稿"),
        _view("o3", "张三", "整理客户反馈清单"),
        _view("o4", "李四", "周五前提交预算初稿"),
    ]
    indexes = shortlist(expected, outputs, list(range(len(outputs))), top_k=3)
    assert len(indexes) == 3
    assert 4 not in indexes
    assert 0 in indexes and 2 in indexes
    assert similarity("周五前提交预算初稿", "周五前交预算初稿") > 0.5


def test_judge_semantic_match_contract_and_cost() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.update(body)
        assert request.headers["X-Agent-Token"] == "token-x"
        assert request.headers["X-User-Id"] == "1"
        return _reply(True, reason="同义")

    judge = SemanticJudge(_client(handler), model="deepseek-flash")
    expected = [_view("s#a1", "张三", "周五前提交预算初稿", "周五")]
    outputs = [_view("o1", "张三", "本周五之前交出预算初稿", "本周五")]
    outcome = match_actions(expected, outputs, judge, task_id=101)

    assert (outcome.tp, outcome.fp, outcome.fn) == (1, 0, 0)
    assert outcome.semantic_pairs == 1
    assert seen["max_tokens"] == 1024
    assert seen["temperature"] == 0
    assert seen["task_id"] == 101
    assert seen["user_id"] == 1
    assert [message["role"] for message in seen["messages"]] == ["system", "user"]
    assert judge.stats.calls == 1
    assert judge.stats.prompt_tokens == 11
    assert judge.stats.completion_tokens == 7
    assert judge.stats.cost_cny == pytest.approx(11 / 1e6 * 0.3 + 7 / 1e6 * 1.2)


def test_strict_judge_missing_deadline_and_extra_action_are_not_matched() -> None:
    """收紧契约接线：缺截止日 / 多动作时 judge 返回 false 且带条件字段，不得命中。"""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payload = json.loads(body["messages"][1]["content"])
        expected, output = payload["expected"], payload["output"]
        if expected["when"] and not output["when"]:
            content = {
                "equivalent": False,
                "action_same": True,
                "deadline_same": False,
                "reason": "output missing deadline",
            }
        else:
            content = {
                "equivalent": False,
                "action_same": False,
                "deadline_same": True,
                "reason": "output adds an independent action",
            }
        return httpx.Response(
            200,
            json={
                "content": json.dumps(content, ensure_ascii=False),
                "usage": {"prompt_tokens": 9, "completion_tokens": 4},
            },
        )

    judge = SemanticJudge(_client(handler), model="deepseek-flash")
    missing_deadline = judge.judge(
        _view("s#a1", "张三", "完成退货原因透视表", "周日前"),
        _view("o1", "张三", "完成透视表"),
        task_id=101,
    )
    assert missing_deadline.equivalent is False
    assert missing_deadline.source == "judge"

    extra_action = judge.judge(
        _view("s#a2", "张三", "筛分用户反馈并同步产品组", "周三前"),
        _view("o2", "张三", "筛选用户反馈，其余按客服口径回复", "周三前"),
        task_id=101,
    )
    assert extra_action.equivalent is False
    assert extra_action.source == "judge"
    assert judge.stats.calls == 2
    assert judge.stats.prompt_tokens == 18


def test_judge_cache_key_expected_id_plus_output_hash(tmp_path) -> None:
    cache = JudgeCache(tmp_path / "cache.json", model="deepseek-flash")
    output = _view("o1", "张三", "本周五之前交出预算初稿")
    first = cache.key("s#a1", output)
    assert cache.key("s#a1", output) == first
    assert cache.key("s#a2", output) != first
    assert cache.key("s#a1", _view("o1", "张三", "另一种说法")) != first


def test_judge_cache_hit_avoids_second_call(tmp_path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _reply(True)

    cache = JudgeCache(tmp_path / "cache.json", model="deepseek-flash")
    expected = _view("s#a1", "张三", "周五前提交预算初稿")
    output = _view("o1", "张三", "本周五之前交出预算初稿")
    judge = SemanticJudge(_client(handler), model="deepseek-flash", cache=cache)
    assert judge.judge(expected, output, task_id=101).equivalent is True
    judge.flush()
    assert calls["n"] == 1

    def boom(request: httpx.Request) -> httpx.Response:
        raise AssertionError("缓存命中时不应再调用模型")

    reloaded = JudgeCache(tmp_path / "cache.json", model="deepseek-flash")
    judge2 = SemanticJudge(_client(boom), model="deepseek-flash", cache=reloaded)
    decision = judge2.judge(expected, output, task_id=101)
    assert decision.equivalent is True
    assert decision.source == "cache"
    assert judge2.stats.calls == 0
    assert judge2.stats.cache_hits == 1


def test_judge_failure_falls_back_to_not_matched_and_is_recorded() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"code": "MODEL_UNAVAILABLE"})

    judge = SemanticJudge(_client(handler), model="deepseek-flash")
    expected = [_view("s#a1", "张三", "周五前提交预算初稿")]
    outputs = [_view("o1", "张三", "本周五之前交出预算初稿")]
    outcome = match_actions(expected, outputs, judge, task_id=101)

    assert (outcome.tp, outcome.fp, outcome.fn) == (0, 1, 1)
    assert judge.stats.failures == 1
    assert judge.records[-1].source == "error"
    assert "HTTP 503" in judge.records[-1].error


def test_judge_invalid_json_falls_back_to_not_matched() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "content": "I think they match.",
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        )

    judge = SemanticJudge(_client(handler), model="deepseek-flash")
    decision = judge.judge(
        _view("s#a1", "张三", "周五前提交预算初稿"),
        _view("o1", "张三", "本周五之前交出预算初稿"),
        task_id=101,
    )
    assert decision.equivalent is False
    assert decision.source == "error"
    assert judge.stats.calls == 1
    assert judge.stats.failures == 1
    # 解析失败也消耗了模型 token，成本必须计入 judge 侧。
    assert judge.stats.prompt_tokens == 100
    assert judge.stats.completion_tokens == 20


def test_judge_circuit_opens_after_consecutive_failures() -> None:
    class FailingClient:
        calls = 0

        def chat(self, **_kwargs):
            FailingClient.calls += 1
            raise JudgeError("boom")

    judge = SemanticJudge(FailingClient(), model="m", max_consecutive_failures=2)
    expected, output = _view("s#a", "张三", "甲"), _view("o", "张三", "乙")
    assert judge.judge(expected, output, task_id=1).equivalent is False
    assert judge.judge(expected, output, task_id=1).equivalent is False
    third = judge.judge(expected, output, task_id=1)
    assert third.source == "circuit"
    assert FailingClient.calls == 2
    assert judge.stats.calls == 2
    assert judge.stats.failures == 2
    assert judge.stats.circuit_skips == 1


def test_parse_judge_content_accepts_fenced_json_rejects_prose() -> None:
    assert parse_judge_content('```json\n{"equivalent": false, "reason": "x"}\n```') == (False, "x")
    with pytest.raises(JudgeParseError):
        parse_judge_content('{"equivalent": "yes"}')
    with pytest.raises(JudgeParseError):
        parse_judge_content("they are equivalent")


def test_judge_prompt_encodes_three_conditions_and_no_leniency() -> None:
    """prompt 文本级契约：三条件写死、缺截止日 false、禁止向 true 的默认措辞。"""
    prompt = semantic._JUDGE_SYSTEM
    assert "same concrete action AND the same object" in prompt
    assert "deadline normalized equal" in prompt
    assert "same actor (pre-validated)" in prompt
    assert "if the expected side has a deadline and the output side has none" in prompt
    assert "both sides null is equal" in prompt
    assert "adds an independent action" in prompt
    assert "merged or split" in prompt
    assert "Do not ignore qualifiers or sub-actions" in prompt
    assert '"action_same": true|false' in prompt
    assert '"deadline_same": true|false' in prompt
    for banned in ("non-essential", "clearly different", "only false when"):
        assert banned not in prompt
    assert JUDGE_PROMPT_VERSION.startswith("v2:")


def test_parse_judge_verdict_accepts_optional_condition_fields() -> None:
    verdict = parse_judge_verdict(
        '{"equivalent": true, "action_same": true, "deadline_same": true, "reason": "ok"}'
    )
    assert verdict == semantic.JudgeVerdict(True, "ok", True, True)
    legacy = parse_judge_verdict('{"equivalent": false, "reason": "different"}')
    assert legacy.equivalent is False
    assert legacy.action_same is None and legacy.deadline_same is None
    # 省略条件字段仍然兼容
    assert parse_judge_content('{"equivalent": true}') == (True, "")


def test_parse_judge_verdict_rejects_inconsistent_condition_fields() -> None:
    with pytest.raises(JudgeParseError):
        parse_judge_verdict('{"equivalent": true, "action_same": false, "deadline_same": true}')
    with pytest.raises(JudgeParseError):
        parse_judge_verdict('{"equivalent": true, "action_same": true, "deadline_same": false}')
    with pytest.raises(JudgeParseError):
        parse_judge_verdict('{"equivalent": false, "action_same": true, "deadline_same": true}')
    with pytest.raises(JudgeParseError):
        parse_judge_verdict('{"equivalent": false, "action_same": "no"}')


def test_judge_cache_prompt_version_isolates_and_invalidates_old_entries(tmp_path) -> None:
    output = _view("o1", "张三", "本周五之前交出预算初稿")
    path = tmp_path / "cache.json"
    old_version = "p6-judge-v1-old"
    old_cache = JudgeCache(path, model="deepseek-flash", prompt_version=old_version)
    key = old_cache.key("s#a1", output)
    old_cache.put(key, equivalent=True, reason="旧口径", expected_id="s#a1")
    old_cache.save()

    reloaded = JudgeCache(path, model="deepseek-flash", prompt_version=old_version)
    assert reloaded.get(key) is not None
    assert reloaded.get(key).equivalent is True

    new_version = "p6-judge-v2-tightened"
    tightened = JudgeCache(path, model="deepseek-flash", prompt_version=new_version)
    assert tightened.key("s#a1", output) != key
    assert tightened.get(key) is None  # 旧键读不到
    assert tightened._entries == {}  # 旧条目加载时直接丢弃


def test_judge_cache_default_prompt_version_follows_prompt_hash(tmp_path) -> None:
    cache = JudgeCache(tmp_path / "cache.json", model="deepseek-flash")
    assert cache.prompt_version == JUDGE_PROMPT_VERSION
    assert JUDGE_PROMPT_VERSION.startswith("v2:")


def test_judge_cache_ignores_entries_without_prompt_version(tmp_path) -> None:
    path = tmp_path / "cache.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "model": "deepseek-flash",
                "entries": {
                    "legacy-key": {
                        "model": "deepseek-flash",
                        "equivalent": True,
                        "reason": "无 prompt_version 的旧条目",
                        "expected_id": "s#a1",
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    cache = JudgeCache(path, model="deepseek-flash")
    assert cache._entries == {}
    assert cache.get("legacy-key") is None


def test_judge_cost_uses_catalog_prices() -> None:
    assert judge_cost(0, 0) == 0.0
    assert judge_cost(1_000_000, 0) == pytest.approx(0.3)
    assert judge_cost(0, 1_000_000) == pytest.approx(1.2)
    assert judge_cost(-5, -5) == 0.0


def test_simulated_judge_is_deterministic_and_counted() -> None:
    judge = SimulatedJudge(threshold=0.4)
    decision = judge.judge(
        _view("s#a1", "张三", "周五前提交预算初稿"),
        _view("o1", "张三", "周五前提交预算初稿"),
        task_id=1,
    )
    assert decision.equivalent is True
    assert decision.source == "simulated"
    assert judge.stats.calls == 0
    assert len(judge.records) == 1


def test_internal_chat_client_requires_token() -> None:
    with pytest.raises(JudgeError):
        InternalChatClient("http://a.invalid", "  ")