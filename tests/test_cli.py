"""CLI：``python -m app.cli run`` 正例（成功/幂等）与反例（失败 exit≠0）。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION_LINE = re.compile(r"^session_id: ([0-9a-f]+)$", re.MULTILINE)


def _run_cli(
    tmp_path: Path,
    *args: str,
    extra_env: dict[str, str] | None = None,
    module: str = "app.cli",
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AGENT_DB_PATH"] = str(tmp_path / "agent.db")
    env["PYTHONIOENCODING"] = "utf-8"
    for key in ("AGENT_INTERNAL_TOKEN", "AGENT_USER_ID"):
        env.pop(key, None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", module, *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=90,
    )


def _steps_count(db_path: Path) -> int:
    with sqlite3.connect(db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM step").fetchone()[0]


def test_cli_success_then_idempotent_second_run(tmp_path: Path) -> None:
    first = _run_cli(tmp_path, "run", "--task", "1", "--goal", "action_items", "--fake-a")
    assert first.returncode == 0, first.stderr
    assert first.stdout.startswith("succeeded\n")
    assert "artifact:" in first.stdout
    assert '"action_items"' in first.stdout
    assert '"source_task_id": "7"' in first.stdout
    first_session = SESSION_LINE.search(first.stdout).group(1)
    assert _steps_count(tmp_path / "agent.db") == 4

    second = _run_cli(tmp_path, "run", "--task", "1", "--goal", "action_items", "--fake-a")
    assert second.returncode == 0, second.stderr
    assert second.stdout.startswith("succeeded\n")
    assert SESSION_LINE.search(second.stdout).group(1) == first_session
    assert "reused: true" in second.stdout
    assert "llm_calls: 1" in second.stdout
    assert _steps_count(tmp_path / "agent.db") == 4  # 没有新增 step / LLM 调用


def test_cli_failure_prints_reason_and_nonzero_exit(tmp_path: Path) -> None:
    first = _run_cli(tmp_path, "run", "--task", "1", "--goal", "action_items", "--fake-a", "schema_invalid")
    assert first.returncode == 1
    assert first.stdout.startswith("failed\n")
    assert "error_code: SCHEMA_INVALID" in first.stdout
    assert "reason:" in first.stdout
    first_session = SESSION_LINE.search(first.stdout).group(1)
    assert _steps_count(tmp_path / "agent.db") == 3  # 前三步执行到 extract 失败

    second = _run_cli(tmp_path, "run", "--task", "1", "--goal", "action_items", "--fake-a", "schema_invalid")
    assert second.returncode == 1
    assert SESSION_LINE.search(second.stdout).group(1) == first_session
    assert "reused: true" in second.stdout
    assert _steps_count(tmp_path / "agent.db") == 3


def test_cli_requires_token_for_real_a(tmp_path: Path) -> None:
    result = _run_cli(tmp_path, "run", "--task", "1", "--goal", "weekly")
    assert result.returncode == 1
    assert result.stdout.startswith("failed\n")
    assert "AGENT_INTERNAL_TOKEN" in result.stdout


def test_cli_rejects_unknown_goal(tmp_path: Path) -> None:
    result = _run_cli(tmp_path, "run", "--task", "1", "--goal", "nope", "--fake-a")
    assert result.returncode == 2
    assert "invalid choice" in result.stderr


def _artifact_from(stdout: str) -> dict:
    return json.loads(stdout.split("artifact:\n", 1)[1])


def test_cli_cross_material_second_task_carries_first_pending_todo(tmp_path: Path) -> None:
    first = _run_cli(tmp_path, "run", "--task", "1", "--goal", "action_items", "--fake-a", "cross_material")
    assert first.returncode == 0, first.stderr
    first_artifact = _artifact_from(first.stdout)
    assert all(item["what"] != "已完成的历史事项" for item in first_artifact["action_items"])

    second = _run_cli(tmp_path, "run", "--task", "2", "--goal", "action_items", "--fake-a", "cross_material")
    assert second.returncode == 0, second.stderr
    second_artifact = _artifact_from(second.stdout)
    carried = [item for item in second_artifact["action_items"] if item["source_task_id"] == "1"]
    carried_todo = next(item for item in carried if item["what"] == "补发上周纪要")
    assert (carried_todo["who"], carried_todo["when"]) == ("李四", "周一")
    assert all(item["what"] != "已完成的历史事项" for item in second_artifact["action_items"])
    assert "FULL_TRANSCRIPT_MARKER" not in second.stdout
    db_bytes = (tmp_path / "agent.db").read_bytes().decode("utf-8", errors="ignore")
    assert "FULL_TRANSCRIPT_MARKER" not in db_bytes


def test_cli_logs_are_single_line_json_without_secrets(tmp_path: Path) -> None:
    result = _run_cli(tmp_path, "run", "--task", "1", "--goal", "action_items", "--fake-a")
    assert result.returncode == 0
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert lines
    for line in lines:
        payload = json.loads(line)
        assert set(payload) >= {"ts", "level", "msg"}
    assert "FULL_TRANSCRIPT_MARKER" not in result.stderr
    assert "AGENT_INTERNAL_TOKEN" not in result.stderr


def test_agent_cli_alias_forwards_to_app_cli(tmp_path: Path) -> None:
    """卡面字面命令 `python -m agent.cli` 可用，且与 app.cli 共享同一实现/同一幂等 session。"""
    help_result = _run_cli(tmp_path, "--help", module="agent.cli")
    assert help_result.returncode == 0, help_result.stderr
    assert "run" in help_result.stdout

    alias = _run_cli(
        tmp_path, "run", "--task", "1", "--goal", "action_items", "--fake-a", module="agent.cli"
    )
    assert alias.returncode == 0, alias.stderr
    assert alias.stdout.startswith("succeeded\n")
    alias_session = SESSION_LINE.search(alias.stdout).group(1)

    canonical = _run_cli(tmp_path, "run", "--task", "1", "--goal", "action_items", "--fake-a")
    assert canonical.returncode == 0, canonical.stderr
    assert SESSION_LINE.search(canonical.stdout).group(1) == alias_session
    assert "reused: true" in canonical.stdout
    assert _steps_count(tmp_path / "agent.db") == 4