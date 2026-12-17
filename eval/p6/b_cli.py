"""P6-C3b B CLI 执行器：``python -m app.cli run --task <id> --goal <goal>``。

两种执行方式（卡面只要求 CLI 契约，不要求在哪跑）：
- ``host``：宿主机子进程，A 必须对宿主来源放行（``A_BASE_URL`` 用 18117）；
- ``docker``：把 P6 工作树只读挂到 B 镜像里，**共享 A 容器的网络命名空间**
  （``--network container:<A 容器>``），因此 B → A 的来源是 127.0.0.1，命中
  A 隔离栈的 ``AGENT_ALLOWED_CIDRS``；``A_BASE_URL`` 用容器内 8080。

只负责起子进程、解析 stdout 的 ``session_id/reused/llm_calls/artifact``、记录会话墙钟耗时；
不读 transcript、不碰 SQLite 业务表、不打印 token。失败/超时返回结构体由调用方计入样本失败。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_IMAGE = "insight-agent:0.1.0"
DEFAULT_A_CONTAINER = "mn-p6c3-app-1"
DEFAULT_HOST_A_BASE_URL = "http://127.0.0.1:18117"
DOCKER_A_BASE_URL = "http://127.0.0.1:8080"

_SESSION = re.compile(r"^session_id: (\S+)$", re.MULTILINE)
_REUSED = re.compile(r"^reused: (true|false)$", re.MULTILINE)
_LLM_CALLS = re.compile(r"^llm_calls: (\d+)$", re.MULTILINE)
_ERROR_CODE = re.compile(r"^error_code: (\S+)$", re.MULTILINE)


class BRunnerError(RuntimeError):
    """B CLI 无法启动（配置/环境问题；消息不含 token）。"""


@dataclass
class BResult:
    exit_code: int
    status: str | None = None
    session_id: str | None = None
    reused: bool = False
    llm_calls: int = 0
    artifact: dict[str, Any] | None = None
    latency_s: float = 0.0
    error_code: str | None = None
    artifact_parse_error: str | None = None
    stderr_tail: str = ""
    stdout_tail: str = ""
    fake_a: bool = False


@dataclass
class BCliConfig:
    mode: str = "docker"  # docker | host
    image: str = DEFAULT_IMAGE
    a_container: str = DEFAULT_A_CONTAINER
    repo_root: Path = REPO_ROOT
    host_a_base_url: str = DEFAULT_HOST_A_BASE_URL
    docker_a_base_url: str = DOCKER_A_BASE_URL
    timeout_s: float = 180.0
    user_id: str = "1"
    python: str = field(default_factory=lambda: sys.executable)
    fake_a: str | None = None
    retrieval_enabled: bool = True
    token: str = field(default="", repr=False)
    agent_db_path: str = ""


def _tail(text: str, limit: int = 1500) -> str:
    return text[-limit:] if len(text) > limit else text


def _parse_artifact(stdout: str) -> tuple[dict[str, Any] | None, str | None]:
    marker = "artifact:\n"
    index = stdout.find(marker)
    if index < 0:
        return None, "stdout 中没有 artifact 段"
    raw = stdout[index + len(marker) :]
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        return None, f"artifact JSON 解析失败: {exc}"
    if not isinstance(payload, dict):
        return None, "artifact 不是 JSON 对象"
    return payload, None


def _base_env(config: BCliConfig, a_base_url: str) -> dict[str, str]:
    env = os.environ.copy()
    default_db = (
        "/tmp/p6-eval-agent.db" if config.mode == "docker" else "./data/p6-eval-agent.db"
    )
    env.update(
        {
            "A_BASE_URL": a_base_url,
            "AGENT_USER_ID": config.user_id,
            "AGENT_DB_PATH": config.agent_db_path or default_db,
            "AGENT_RETRIEVAL_ENABLED": "true" if config.retrieval_enabled else "false",
            "AGENT_LOG_LEVEL": env.get("P6_AGENT_LOG_LEVEL", "WARNING"),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
        }
    )
    if config.token:
        env["AGENT_INTERNAL_TOKEN"] = config.token
    return env


def build_command(
    task_id: int,
    goal: str,
    config: BCliConfig,
    materials: list[int] | None = None,
    question: str | None = None,
    conversation_id: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """返回 ``(argv, env)``；docker 模式 token 只从客户端环境继承，不进 argv。"""
    if config.mode not in ("docker", "host"):
        raise BRunnerError(f"未知 B 执行模式：{config.mode!r}")
    fake_args = ["--fake-a", config.fake_a] if config.fake_a else []
    multi_args = (
        ["--materials", ",".join(str(value) for value in materials), "--question", question]
        if materials and question
        else []
    )
    if conversation_id:
        multi_args = multi_args + ["--conversation-id", conversation_id]
    run_args = [
        "run",
        "--task",
        str(task_id),
        "--goal",
        goal,
        "--user",
        str(config.user_id),
        *multi_args,
        *fake_args,
    ]
    if config.mode == "docker":
        env = _base_env(config, config.docker_a_base_url)
        argv = [
            "docker",
            "run",
            "--rm",
            "--network",
            f"container:{config.a_container}",
            "-e",
            "A_BASE_URL",
            "-e",
            "AGENT_INTERNAL_TOKEN",
            "-e",
            "AGENT_DB_PATH",
            "-e",
            "AGENT_RETRIEVAL_ENABLED",
            "-e",
            "AGENT_LOG_LEVEL",
            "-e",
            "PYTHONIOENCODING",
            "-v",
            f"{Path(config.repo_root).resolve()}:/app:ro",
            "-w",
            "/app",
            config.image,
            "python",
            "-m",
            "app.cli",
            *run_args,
        ]
        return argv, env
    env = _base_env(config, config.host_a_base_url)
    argv = [config.python, "-m", "app.cli", *run_args]
    return argv, env


def run_b(
    task_id: int,
    goal: str,
    config: BCliConfig,
    materials: list[int] | None = None,
    question: str | None = None,
    conversation_id: str | None = None,
) -> BResult:
    """跑一次 B 会话；子进程失败/超时都返回结构体，由调用方记为样本失败。"""
    argv, env = build_command(task_id, goal, config, materials, question, conversation_id)
    started = time.perf_counter()
    try:
        completed = subprocess.run(
            argv,
            cwd=str(config.repo_root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=config.timeout_s,
            check=False,
        )
        latency = time.perf_counter() - started
    except FileNotFoundError:
        raise BRunnerError("找不到执行器（docker 或 python），B 无法运行") from None
    except subprocess.TimeoutExpired as exc:
        latency = time.perf_counter() - started
        stdout = _as_text(exc.stdout)
        stderr = _as_text(exc.stderr)
        return BResult(
            exit_code=124,
            status="failed",
            latency_s=latency,
            error_code="B_TIMEOUT",
            stderr_tail=_tail(stderr),
            stdout_tail=_tail(stdout),
            fake_a=bool(config.fake_a),
        )
    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    artifact, artifact_error = _parse_artifact(stdout)
    session_match = _SESSION.search(stdout)
    reused_match = _REUSED.search(stdout)
    llm_match = _LLM_CALLS.search(stdout)
    error_match = _ERROR_CODE.search(stdout)
    error_code = error_match.group(1) if error_match else None
    if completed.returncode != 0 and not error_code:
        error_code = f"CLI_EXIT_{completed.returncode}"
    return BResult(
        exit_code=completed.returncode,
        status=lines[0] if lines else None,
        session_id=session_match.group(1) if session_match else None,
        reused=bool(reused_match and reused_match.group(1) == "true"),
        llm_calls=int(llm_match.group(1)) if llm_match else 0,
        artifact=artifact,
        latency_s=latency,
        error_code=error_code,
        artifact_parse_error=artifact_error if artifact is None else None,
        stderr_tail=_tail(stderr),
        stdout_tail=_tail(stdout),
        fake_a=bool(config.fake_a),
    )


def _as_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""
