"""P6-C3b 评测入口单测：不联网、不调真 LLM、不跑 docker/psql。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from eval.p6 import b_cli, cost, gate, run, semantic

THRESHOLDS = Path(run.DEFAULT_THRESHOLDS)


def _eval_doc() -> dict:
    return {
        "dataset": "p6-50",
        "version": 1,
        "frozen": True,
        "reviewed": True,
        "samples": [
            {
                "id": "p6-001",
                "scene": "meeting",
                "goal": "action_items",
                "materials": [
                    {"task_key": "M1", "task_id": 101, "title": "上周"},
                    {"task_key": "M2", "task_id": 102, "title": "本周"},
                ],
                "expected": {
                    "summary": "摘要",
                    "action_items": [
                        {
                            "id": "a1",
                            "who": "张三",
                            "what": "周五前提交预算初稿",
                            "when": "周五",
                            "source_task_id": 102,
                        },
                        {
                            "id": "a2",
                            "who": "李四",
                            "what": "补发上周纪要",
                            "when": "周一",
                            "source_task_id": 101,
                        },
                        {
                            "id": "a3",
                            "who": None,
                            "what": "整理客户反馈清单",
                            "when": None,
                            "source_task_id": 102,
                        },
                    ],
                    "notes": [],
                },
            },
            {
                "id": "p6-002",
                "scene": "course",
                "goal": "study_plan",
                "materials": [{"task_key": "M1", "task_id": 103, "title": "课程"}],
                "expected": {
                    "summary": "摘要",
                    "action_items": [
                        {
                            "id": "a1",
                            "who": "张三",
                            "what": "周五前提交预算初稿",
                            "when": "周五",
                            "source_task_id": 103,
                        }
                    ],
                    "notes": [],
                },
            },
        ],
    }


_ARTIFACTS = {
    102: {
        "summary": "本周",
        "action_items": [
            {"id": "b1", "who": "张三", "what": "周五前 提交预算初稿", "when": "周五", "source_task_id": "102"},
            {"id": "b2", "who": "李四", "what": "补发上周的会议纪要", "when": "周一", "source_task_id": "101"},
            {"id": "b3", "who": None, "what": "整理客户反馈清单", "when": None, "source_task_id": "102"},
            {"id": "b4", "who": None, "what": "联系投资人追加融资", "when": None, "source_task_id": "102"},
        ],
        "notes": [],
    },
    103: {
        "summary": "课程",
        "action_items": [
            {"id": "b1", "who": "王五", "what": "周五前提交预算初稿", "when": "周五", "source_task_id": "103"}
        ],
        "notes": [],
    },
}


def _write(tmp_path: Path, doc: dict | None = None) -> Path:
    target = tmp_path / "eval.json"
    target.write_text(json.dumps(doc or _eval_doc(), ensure_ascii=False), encoding="utf-8")
    return target


class _StubJudge:
    def __init__(self) -> None:
        self.stats = semantic.JudgeStats()
        self.records: list[semantic.JudgeRecord] = []

    def judge(self, expected, output, *, task_id):
        equivalent = expected.what == "补发上周纪要" and "补发上周" in output.what
        self.stats.calls += 1
        self.stats.prompt_tokens += 100
        self.stats.completion_tokens += 20
        self.records.append(
            semantic.JudgeRecord(
                expected_id=expected.id,
                output_hash=semantic.output_hash(output),
                equivalent=equivalent,
                reason="stub",
                source="judge",
                task_id=task_id,
            )
        )
        return semantic.JudgeDecision(equivalent, "stub", "judge")

    def flush(self) -> None:
        return None


def _b_runner(task_id: int, goal: str) -> b_cli.BResult:
    return b_cli.BResult(
        exit_code=0,
        status="succeeded",
        session_id=f"s{task_id}",
        llm_calls=1,
        artifact=_ARTIFACTS[task_id],
        latency_s=1.5,
    )


def _config(tmp_path: Path, eval_path: Path, *, limit: int | None = None) -> run.RunConfig:
    return run.RunConfig(
        eval_path=eval_path,
        thresholds_path=THRESHOLDS,
        report_path=tmp_path / "report.md",
        limit=limit,
        offset=0,
        b=b_cli.BCliConfig(mode="host", fake_a="ok", agent_db_path=str(tmp_path / "agent.db")),
        judge_mode="fake",
        judge_model="stub",
        judge_cache_path=None,
        judge_bridge="direct",
        precomputed_cost={},
    )


def _cost_source() -> cost.CostSource:
    return cost.CostSource(precomputed={101: 0.01, 102: 0.01, 103: 0.01})


def _metric_map(outcome: run.RunOutcome) -> dict[str, gate.Metric]:
    return {metric.key: metric for metric in outcome.metrics}


def test_full_run_aggregates_six_metrics(tmp_path) -> None:
    config = _config(tmp_path, _write(tmp_path))
    outcome = run.run_eval(
        config, b_runner=_b_runner, judge=_StubJudge(), cost_source=_cost_source()
    )

    assert [metric.key for metric in outcome.metrics] == list(gate.METRIC_KEYS)
    first, second = outcome.outcomes
    assert (first.match.tp, first.match.fp, first.match.fn) == (3, 1, 0)
    assert (first.cross_expected, first.cross_hits) == (1, 1)
    assert (first.complete, first.complete_total) == (2, 2)
    assert (first.source_ok, first.source_total) == (4, 4)
    assert (second.match.tp, second.match.fp, second.match.fn) == (0, 1, 1)
    assert (second.complete, second.complete_total) == (0, 1)

    metrics = _metric_map(outcome)
    assert metrics["action_f1"].value == pytest.approx(2 * 0.6 * 0.75 / 1.35)
    assert (metrics["action_f1"].numerator, metrics["action_f1"].denominator) == (3, 6)
    assert metrics["cross_material_accuracy"].value == pytest.approx(1.0)
    assert metrics["zero_fabrication"].value == pytest.approx(1.0)
    assert metrics["field_completeness"].value == pytest.approx(2 / 3)
    assert metrics["cost_cny"].value == pytest.approx(0.01)
    assert outcome.judge_stats["calls"] == 1
    assert outcome.judge_stats["cost_cny"] == pytest.approx((100 * 0.3 + 20 * 1.2) / 1e6)
    assert metrics["p95_latency_s"].value == pytest.approx(1.5)
    assert outcome.gate_result.passed is False
    assert outcome.report_path.is_file()
    text = outcome.report_path.read_text(encoding="utf-8")
    assert "P6-C3b 语义评测报告" in text
    assert "p6-001" in text and "p6-002" in text
    assert "judge 调用与成本" in text


def test_b_failure_counts_all_expected_as_fn(tmp_path) -> None:
    def failed_runner(task_id: int, goal: str) -> b_cli.BResult:
        return b_cli.BResult(
            exit_code=1, status="failed", error_code="TOOL_FAILED", latency_s=0.5
        )

    config = _config(tmp_path, _write(tmp_path), limit=1)
    outcome = run.run_eval(
        config, b_runner=failed_runner, judge=_StubJudge(), cost_source=_cost_source()
    )
    sample = outcome.outcomes[0]
    assert sample.ok is False
    assert sample.match.fn == 3
    metrics = _metric_map(outcome)
    assert metrics["action_f1"].value == 0.0
    assert metrics["zero_fabrication"].value == 0.0
    assert outcome.gate_result.smoke is True


def test_zero_fabrication_rejects_foreign_source(tmp_path) -> None:
    artifacts = {
        103: {
            "summary": "课程",
            "action_items": [
                {"id": "b1", "who": "张三", "what": "周五前提交预算初稿", "source_task_id": "999"}
            ],
            "notes": [],
        }
    }

    def runner(task_id: int, goal: str) -> b_cli.BResult:
        return b_cli.BResult(
            exit_code=0, status="succeeded", artifact=artifacts[task_id], latency_s=1.0
        )

    doc = _eval_doc()
    doc["samples"] = [doc["samples"][1]]
    doc["samples"][0]["materials"] = [{"task_key": "M1", "task_id": 103}]
    config = _config(tmp_path, _write(tmp_path, doc))
    outcome = run.run_eval(
        config, b_runner=runner, judge=_StubJudge(), cost_source=_cost_source()
    )
    metrics = _metric_map(outcome)
    assert metrics["zero_fabrication"].value == 0.0
    assert outcome.outcomes[0].source_violations[0]["source_task_id"] == "999"


def _args(tmp_path: Path, eval_path: Path, *extra: str) -> list[str]:
    return [
        "--eval",
        str(eval_path),
        "--thresholds",
        str(THRESHOLDS),
        "--report",
        str(tmp_path / "out.md"),
        "--judge",
        "fake",
        "--b-mode",
        "host",
        "--b-fake-a",
        "ok",
        "--a-env-file",
        str(tmp_path / "missing.env"),
        *extra,
    ]


def test_main_full_run_exits_1_when_threshold_not_met(tmp_path, capsys) -> None:
    code = run.main(
        _args(tmp_path, _write(tmp_path)),
        b_runner=_b_runner,
        judge=_StubJudge(),
        cost_source=_cost_source(),
    )
    assert code == 1
    assert "gate: FAIL" in capsys.readouterr().out


def test_main_smoke_limit_2_does_not_gate(tmp_path, capsys) -> None:
    code = run.main(
        _args(tmp_path, _write(tmp_path), "--limit", "2"),
        b_runner=_b_runner,
        judge=_StubJudge(),
        cost_source=_cost_source(),
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "SMOKE" in out
    assert "gate: SKIP" in out
    text = (tmp_path / "out.md").read_text(encoding="utf-8")
    assert "SMOKE" in text


def test_main_rejects_unfrozen_thresholds(tmp_path, capsys) -> None:
    thresholds = tmp_path / "thresholds.json"
    thresholds.write_text(
        json.dumps(
            {
                "frozen": False,
                "metrics": {
                    key: {"op": op, "value": value}
                    for key, (op, value) in {
                        "action_f1": (">=", 0.8),
                        "cross_material_accuracy": (">=", 0.8),
                        "zero_fabrication": ("==", 1),
                        "field_completeness": (">=", 0.9),
                        "cost_cny": ("<=", 0.2),
                        "p95_latency_s": ("<=", 90),
                    }.items()
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    args = _args(tmp_path, _write(tmp_path))
    args[args.index("--thresholds") + 1] = str(thresholds)
    code = run.main(
        args, b_runner=_b_runner, judge=_StubJudge(), cost_source=_cost_source()
    )
    assert code == 2
    assert "未冻结" in capsys.readouterr().err


def test_main_rejects_unfrozen_dataset(tmp_path, capsys) -> None:
    doc = _eval_doc()
    doc["frozen"] = False
    code = run.main(
        _args(tmp_path, _write(tmp_path, doc)),
        b_runner=_b_runner,
        judge=_StubJudge(),
        cost_source=_cost_source(),
    )
    assert code == 2
    assert "frozen" in capsys.readouterr().err


def test_real_judge_requires_token(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_INTERNAL_TOKEN", raising=False)
    with pytest.raises(run.ConfigError):
        run.build_config(
            ["--judge", "real", "--a-env-file", str(tmp_path / "missing.env"), "--b-fake-a", "ok"]
        )


def test_docker_b_command_keeps_token_out_of_argv() -> None:
    config = b_cli.BCliConfig(
        mode="docker", token="secret-token", agent_db_path="/tmp/x.db"
    )
    argv, env = b_cli.build_command(5, "weekly", config)
    assert "container:mn-p6c3-app-1" in argv
    assert "secret-token" not in " ".join(argv)
    assert env["AGENT_INTERNAL_TOKEN"] == "secret-token"
    assert env["A_BASE_URL"] == "http://127.0.0.1:8080"
    assert argv[-10:] == [
        "python",
        "-m",
        "app.cli",
        "run",
        "--task",
        "5",
        "--goal",
        "weekly",
        "--user",
        "1",
    ]
    assert "--fake-a" not in argv
    assert env["AGENT_DB_PATH"] == "/tmp/x.db"


def test_host_b_command_uses_18117(tmp_path) -> None:
    config = b_cli.BCliConfig(mode="host", token="t", python=sys.executable)
    argv, env = b_cli.build_command(7, "study_plan", config)
    assert argv[:4] == [sys.executable, "-m", "app.cli", "run"]
    assert env["A_BASE_URL"] == "http://127.0.0.1:18117"
    assert env["AGENT_DB_PATH"] == "./data/p6-eval-agent.db"


def test_cost_json_and_precomputed_source(tmp_path) -> None:
    path = tmp_path / "cost.json"
    path.write_text(json.dumps({"101": 0.5, "102": 0.0}), encoding="utf-8-sig")
    assert cost.load_cost_json(path) == {101: 0.5, 102: 0.0}

    source = cost.CostSource(precomputed={101: 0.5})
    assert source.fetch(101, since=None) == 0.5
    assert source.fetch(999, since=None) == 0.0
    assert "预查询缺" in source.note()
    assert cost.parse_cost_env("") is None


def test_query_agent_usage_parses_psql(monkeypatch) -> None:
    seen: dict = {}

    def fake_psql(cmd, timeout):
        seen["cmd"] = cmd
        return "0.123456,3\n"

    monkeypatch.setattr(cost, "_run_psql", fake_psql)
    amount, rows = cost.query_agent_usage(
        container="pg", task_id=5, since="2026-12-12T00:00:00Z", db_user="u", db_name="d"
    )
    assert amount == pytest.approx(0.123456)
    assert rows == 3
    sql = seen["cmd"][seen["cmd"].index("-c") + 1]
    assert "source = 'agent'" in sql and "task_id = 5" in sql
    assert "created_at >= '2026-12-12T00:00:00Z'" in sql

    with pytest.raises(cost.CostQueryError):
        cost.query_agent_usage(container="", task_id=5)
    with pytest.raises(cost.CostQueryError):
        cost.query_agent_usage(container="pg", task_id=5, since="not-a-time")


def test_p95_latency() -> None:
    assert semantic.p95_latency([]) is None
    assert semantic.p95_latency([2.0]) == 2.0
    assert semantic.p95_latency([1, 2, 3, 4, 5]) == pytest.approx(4.8)


def test_threshold_rejects_unknown_metric(tmp_path) -> None:
    path = tmp_path / "thresholds.json"
    path.write_text(
        json.dumps({"frozen": True, "metrics": {"action_f1": {"op": ">=", "value": 0.8}}}),
        encoding="utf-8",
    )
    with pytest.raises(gate.ThresholdError):
        gate.load_thresholds(path)