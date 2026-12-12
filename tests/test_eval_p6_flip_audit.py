"""P6 judge 翻转审计单测：fake judge，不联网、不调真 LLM、不读真实 artifacts。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from eval.p6 import flip_audit
from eval.p6.semantic import ActionView, ChatReply, JudgeError, shortlist

REPO_ROOT = Path(__file__).resolve().parents[1]
OLD = flip_audit.PromptSource("old", "git:9077326:eval/p6/semantic.py", "OLD-SYSTEM-PROMPT")
NEW = flip_audit.PromptSource("new", "file:eval/p6/semantic.py", "NEW-SYSTEM-PROMPT")


def _view(
    item_id: str, who: str | None, what: str, when: str | None = None, source: str = "945"
) -> ActionView:
    return ActionView(item_id, who, what, when, source)


def _sample(
    sample_id: str,
    *,
    expected: list[ActionView],
    outputs: list[ActionView],
    task_id: int = 945,
) -> flip_audit.SampleAuditInput:
    exact = flip_audit._exact_pairs(expected, outputs)
    return flip_audit.SampleAuditInput(
        sample_id=sample_id,
        task_id=task_id,
        expected=tuple(expected),
        outputs=tuple(outputs),
        exact_pairs=exact,
    )


def _reply(equivalent: bool, reason: str) -> ChatReply:
    return ChatReply(
        content=json.dumps({"equivalent": equivalent, "reason": reason}, ensure_ascii=False),
        model="fake-judge",
        prompt_tokens=5,
        completion_tokens=3,
    )


class FakeChat:
    """按 system prompt 区分 old/new，按 expected.what 返回脚本化结果。"""

    def __init__(self, decide):
        self.decide = decide
        self.calls: list[dict] = []

    def chat(self, *, task_id, messages, max_tokens=1024, temperature=0.0):
        self.calls.append(
            {
                "task_id": task_id,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
        )
        result = self.decide(messages, task_id)
        if isinstance(result, Exception):
            raise result
        return result


def _prompt_judges(chat: FakeChat) -> dict:
    return {
        "judge_old": flip_audit.PromptJudge(chat, model="deepseek-v4.1-flash"),
        "judge_new": flip_audit.PromptJudge(chat, model="deepseek-v4.1-flash"),
        "old_prompt": OLD,
        "new_prompt": NEW,
    }


def _bundle(
    samples: list[flip_audit.SampleAuditInput],
    pairs: list[flip_audit.CandidatePair],
    runs: list[flip_audit.PairRun],
    *,
    limit: int | None = None,
    repeat: int = 1,
) -> flip_audit.AuditBundle:
    return flip_audit.AuditBundle(
        eval_path=Path("p6-50-eval.json"),
        eval_sha256="eval-sha",
        eval_total_samples=50,
        artifacts_db=Path("p6-eval-agent-183423.db"),
        artifacts_sha256="db-sha",
        sessions=50,
        artifacts_count=49,
        samples=samples,
        pairs=pairs,
        runs=runs,
        old_prompt=OLD,
        new_prompt=NEW,
        model="deepseek-v4.1-flash",
        temperature=0.0,
        max_tokens=1024,
        concurrency=1,
        elapsed_s=1.5,
        repo_head="6ae049b",
        repo_branch="feat/p6-quality",
        generated_at="2026-12-12T21:00:00+08:00",
        limit=limit,
        command="--dry-run",
        repeat=repeat,
    )


def test_flips_directions_metrics_and_report() -> None:
    samples = [
        _sample(
            "p5-001",
            expected=[_view("p5-001#a1", "张三", "整理项目排期", "本周五")],
            outputs=[_view("act-1", "张三", "整理项目排期方案", "本周五")],
        ),
        _sample(
            "p5-002",
            expected=[_view("p5-002#a1", "李四", "写周报", "周一")],
            outputs=[_view("act-2", "李四", "准备周报", "周一")],
        ),
    ]

    def decide(messages, _task_id):
        system = messages[0]["content"]
        expected_what = json.loads(messages[1]["content"])["expected"]["what"]
        is_old = "OLD-SYSTEM" in system
        if expected_what == "整理项目排期":
            return _reply(not is_old, "too strict" if is_old else "same core action")
        return _reply(is_old, "same core action" if is_old else "different deliverable")

    chat = FakeChat(decide)
    pairs = flip_audit.plan_pairs(samples)
    assert len(pairs) == 2
    runs, elapsed = flip_audit.run_audit(
        pairs, **_prompt_judges(chat), concurrency=1
    )
    assert elapsed >= 0
    assert len(chat.calls) == 4  # 2 对 × old/new
    assert {call["max_tokens"] for call in chat.calls} == {1024}
    assert {call["temperature"] for call in chat.calls} == {0.0}

    bundle = _bundle(samples, pairs, runs)
    summary = flip_audit.summarize(bundle)
    assert summary["pairs"] == 2
    assert summary["flip_counts"] == {
        "old_false_new_true": 1,
        "old_true_new_false": 1,
        "total": 2,
        "incomparable": 0,
    }
    assert summary["calls"] == {"old": 2, "new": 2, "total": 4}
    assert summary["failures_count"] == {"old": 0, "new": 0, "total": 0}
    # 每样本各 1 对：old 命中 p5-002、new 命中 p5-001；TP/FP/FN 均为 1/1/1
    assert summary["old_tally"].as_dict()["tp"] == 1
    assert summary["new_tally"].as_dict()["tp"] == 1
    assert summary["old_tally"].f1 == pytest.approx(0.5)
    assert summary["new_tally"].f1 == pytest.approx(0.5)

    text = flip_audit.render_report(bundle, summary=summary)
    assert "old=false → new=true" in text
    assert "old=true → new=false" in text
    assert "整理项目排期" in text and "写周报" in text
    assert "too strict" in text and "different deliverable" in text
    assert "deepseek-v4.1-flash" in text
    assert "0.0 / 1024" in text
    assert "9077326" in text

    payload = flip_audit.bundle_to_json(bundle, summary=summary)
    assert payload["candidate_pairs"] == 2
    assert len(payload["flips"]) == 2
    directions = {item["direction"] for item in payload["flips"]}
    assert directions == {"old_false_new_true", "old_true_new_false"}
    flip = payload["flips"][0]
    assert set(flip) >= {"sample_id", "expected_id", "output_id", "old", "new", "expected", "output"}
    assert flip["old"]["source"] == "judge" and flip["new"]["source"] == "judge"


def test_call_failure_is_error_not_pass() -> None:
    samples = [
        _sample(
            "p5-003",
            expected=[_view("p5-003#a1", "王五", "提交预算", "本周")],
            outputs=[_view("act-9", "王五", "提交预算初稿", "本周")],
        )
    ]

    def decide(messages, _task_id):
        if "OLD-SYSTEM" in messages[0]["content"]:
            return JudgeError("judge 调用超时")
        return _reply(True, "same action")

    chat = FakeChat(decide)
    pairs = flip_audit.plan_pairs(samples)
    runs, _ = flip_audit.run_audit(pairs, **_prompt_judges(chat), concurrency=1)
    assert len(runs) == 1
    run = runs[0]
    assert run.old.source == "error"
    assert run.old.equivalent is None  # 失败不能静默当作 pass/false
    assert "超时" in run.old.error
    assert run.new.source == "judge" and run.new.equivalent is True

    bundle = _bundle(samples, pairs, runs)
    summary = flip_audit.summarize(bundle)
    assert summary["flip_counts"]["total"] == 0  # 不可比，不算翻转
    assert summary["flip_counts"]["incomparable"] == 1
    assert summary["failures_count"]["old"] == 1
    assert summary["matrix"]["error"]["true"] == 1
    assert summary["old_tally"].tp == 0  # 失败侧不产生等价边
    assert summary["new_tally"].tp == 1

    text = flip_audit.render_report(bundle, summary=summary)
    assert "judge 调用超时" in text
    assert "| p5-003 | p5-003#a1 | act-9 | old |" in text
    payload = flip_audit.bundle_to_json(bundle, summary=summary)
    assert payload["failures"][0]["prompt"] == "old"
    assert payload["non_flip"]["incomparable"] == 1


def test_empty_judge_output_is_parse_error() -> None:
    samples = [
        _sample(
            "p5-004",
            expected=[_view("p5-004#a1", "赵六", "整理纪要", None)],
            outputs=[_view("act-4", "赵六", "整理会议纪要", None)],
        )
    ]

    def decide(_messages, _task_id):
        return ChatReply(content="", model="fake-judge", prompt_tokens=4, completion_tokens=1)

    chat = FakeChat(decide)
    pairs = flip_audit.plan_pairs(samples)
    runs, _ = flip_audit.run_audit(pairs, **_prompt_judges(chat), concurrency=1)
    run = runs[0]
    assert run.old.source == "error" and run.old.equivalent is None
    assert run.old.error  # 空输出有明确错误，不是静默 pass
    assert run.new.source == "error"
    bundle = _bundle(samples, pairs, runs)
    summary = flip_audit.summarize(bundle)
    assert summary["failures_count"] == {"old": 1, "new": 1, "total": 2}
    assert summary["old_tally"].tp == 0 and summary["new_tally"].tp == 0


def test_candidate_pairs_exclude_exact_and_who_mismatch() -> None:
    expected_exact = _view("s#a1", "张三", "整理项目排期", None)
    expected_other = _view("s#a2", "张三", "准备周报", None)
    exact = _view("out-exact", "张三", "整理项目排期", None)
    other_who = _view("out-who", "李四", "准备周报", None)
    similar = _view("out-sim", "张三", "准备周报初稿", None)
    samples = [
        _sample(
            "s",
            expected=[expected_exact, expected_other],
            outputs=[exact, other_who, similar],
        )
    ]
    pairs = flip_audit.plan_pairs(samples)
    assert [pair.output.id for pair in pairs] == ["out-sim"]
    assert pairs[0].expected_index == 1 and pairs[0].output_index == 2
    assert pairs[0].rank == 1


def test_plan_pairs_matches_harness_shortlist_top3() -> None:
    expected = _view("s#a1", "张三", "整理项目排期", None)
    outputs = [
        _view(f"out-{index}", "张三", what, None)
        for index, what in enumerate(
            ["整理排期", "整理项目排期方案", "准备周报", "项目排期整理", "会议纪要"], start=1
        )
    ]
    samples = [_sample("s", expected=[expected], outputs=outputs)]
    pairs = flip_audit.plan_pairs(samples)
    expected_indexes = shortlist(expected, outputs, list(range(len(outputs))), top_k=3)
    assert [pair.output_index for pair in pairs] == expected_indexes


def test_load_artifacts_reads_artifact_and_counts_sessions(tmp_path: Path) -> None:
    db = tmp_path / "agent.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        create table session (
            id text primary key, user_id text, task_id text, goal text, status text,
            error_code text, started_at text, finished_at text, created_at text
        );
        create table run_meta (session_id text, key text, value text);
        """
    )
    artifact = {"action_items": [{"id": "act-1", "who": "张三", "what": "写周报", "when": None,
                                  "source_task_id": "945"}]}
    conn.execute(
        "insert into session values ('s1','1','945','weekly','succeeded',null,null,null,null)"
    )
    conn.execute(
        "insert into run_meta values ('s1','artifact',?)",
        (json.dumps(artifact, ensure_ascii=False),),
    )
    conn.commit()
    conn.close()

    artifacts, sessions = flip_audit.load_artifacts(db)
    assert sessions == 1
    assert artifacts[945]["action_items"][0]["what"] == "写周报"


def test_load_system_prompt_old_from_git_and_new_from_tree() -> None:
    if not (REPO_ROOT / ".git").exists():
        pytest.skip("非 git 工作区，跳过 git prompt 读取")
    old = flip_audit.load_system_prompt("git:9077326:eval/p6/semantic.py", name="old")
    new = flip_audit.load_system_prompt(
        str(REPO_ROOT / "eval" / "p6" / "semantic.py"), name="new"
    )
    assert old.system and new.system
    assert old.system != new.system
    assert "concrete action and deadline" in old.system
    assert "same concrete action AND the same object" in new.system
    assert "deadline normalized equal" in new.system
    assert "non-essential" not in new.system
    assert old.sha256 != new.sha256


def test_aggregate_new_votes_majority_and_tie() -> None:
    judgment = flip_audit.Judgment
    majority = flip_audit.aggregate_new_votes(
        [
            judgment("judge", True, "a"),
            judgment("judge", True, "b"),
            judgment("judge", False, "c"),
        ]
    )
    assert majority.equivalent is True
    assert "2T/1F" in majority.reason
    tie = flip_audit.aggregate_new_votes(
        [judgment("judge", True, "a"), judgment("judge", False, "b")]
    )
    assert tie.equivalent is False  # 平票按 false（保守）
    assert flip_audit.aggregate_new_votes([judgment("error", None, "", "boom")]).source == "error"
    mixed = flip_audit.aggregate_new_votes(
        [judgment("error", None, "", "boom"), judgment("judge", True, "ok")]
    )
    assert mixed.equivalent is True

    votes = flip_audit.vote_summary(
        [
            judgment("judge", True, "a"),
            judgment("judge", False, "b"),
            judgment("error", None, "", "x"),
        ]
    )
    assert votes == {
        "total": 3,
        "true": 1,
        "false": 1,
        "error": 1,
        "volatile": True,
        "majority": False,
    }


def test_repeat_calls_new_multiple_times_and_reports_volatility() -> None:
    samples = [
        _sample(
            "p5-009",
            expected=[_view("p5-009#a1", "张三", "整理项目排期", "本周五")],
            outputs=[_view("act-1", "张三", "整理项目排期方案", "本周五")],
        )
    ]
    counter = {"new": 0}

    def decide(messages, _task_id):
        if "OLD-SYSTEM" in messages[0]["content"]:
            return _reply(False, "old false")
        counter["new"] += 1
        return _reply(counter["new"] != 2, "vote")  # true / false / true

    chat = FakeChat(decide)
    pairs = flip_audit.plan_pairs(samples)
    assert len(pairs) == 1
    runs, _ = flip_audit.run_audit(
        pairs, **_prompt_judges(chat), concurrency=1, repeat=3
    )
    assert len(chat.calls) == 4  # old 1 次 + new 3 次
    run = runs[0]
    assert [vote.equivalent for vote in run.new_votes] == [True, False, True]
    assert run.new.equivalent is True  # 多数 true
    assert "repeat 3x (2T/1F/0err)" in run.new.reason

    bundle = _bundle(samples, pairs, runs, repeat=3)
    summary = flip_audit.summarize(bundle)
    assert summary["repeat"] == 3
    assert summary["repeat_stats"] == {
        "repeat": 3,
        "volatile_pairs": 1,
        "stable_pairs": 0,
        "true_votes": 2,
        "false_votes": 1,
        "error_votes": 0,
    }
    assert summary["calls"] == {"old": 1, "new": 3, "total": 4}
    assert summary["tokens"]["prompt"] == 5 * 4
    assert summary["flip_counts"]["old_false_new_true"] == 1

    text = flip_audit.render_report(bundle, summary=summary)
    assert "### 3.3 new judge 重复判定" in text
    assert "波动对（true/false 不一致） | 1" in text
    assert "new 重复（3 次）：true×2 / false×1 / error×0；多数=true；波动=是" in text
    payload = flip_audit.bundle_to_json(bundle, summary=summary)
    assert payload["judge"]["repeat"] == 3
    assert payload["non_flip"]["repeat"]["volatile_pairs"] == 1
    assert len(payload["flips"][0]["new_votes"]) == 3


def test_build_config_rejects_non_positive_repeat() -> None:
    with pytest.raises(flip_audit.AuditConfigError):
        flip_audit.build_config(["--repeat", "0"])


def test_run_audit_fail_fast_on_consecutive_failures() -> None:
    samples = [
        _sample(
            f"p5-01{index}",
            expected=[_view(f"p5-01{index}#a1", "甲", f"任务{index}", None)],
            outputs=[_view(f"out-{index}", "甲", f"任务{index}方案", None)],
        )
        for index in range(4)
    ]

    def decide(_messages, _task_id):
        return JudgeError("judge 调用不可达")

    chat = FakeChat(decide)
    pairs = flip_audit.plan_pairs(samples)
    assert len(pairs) == 4
    with pytest.raises(flip_audit.AuditError):
        flip_audit.run_audit(
            pairs,
            **_prompt_judges(chat),
            concurrency=1,
            max_consecutive_failures=2,
        )