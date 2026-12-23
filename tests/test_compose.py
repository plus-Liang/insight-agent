"""compose / Dockerfile 静态断言：profile、回环端口、外部 A 网络、非 root 镜像。

不依赖 Docker 守护进程，只读文件。
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def _compose() -> dict:
    return yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


def _dockerfile() -> str:
    return (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")


def test_agent_is_behind_profile() -> None:
    compose = _compose()
    agent = compose["services"]["agent"]
    assert agent["profiles"] == ["agent"]
    # 所有服务都带 profile，默认 `docker compose up` 不会启动任何服务（包括 agent）
    assert all("profiles" in service for service in compose["services"].values())


def test_port_is_loopback_only() -> None:
    agent = _compose()["services"]["agent"]
    assert agent["ports"] == ["127.0.0.1:8090:8090"]
    assert not any("0.0.0.0" in str(port) for port in agent["ports"])


def test_env_contract_has_expected_keys() -> None:
    env = _compose()["services"]["agent"]["environment"]
    assert set(env) == {
        "A_BASE_URL",
        "AGENT_INTERNAL_TOKEN",
        "AGENT_DB_PATH",
        "AGENT_RETRIEVAL_ENABLED",
        "AGENT_QUERY_PLAN_MODE",
        "AGENT_QUERY_PLAN_TIMEOUT_S",
        "AGENT_QUERY_PLAN_MAX_TOKENS",
        "AGENT_QUERY_PLAN_MIN_CONFIDENCE",
        "LOCAL_EMBED_MODEL_PATH",
    }
    assert env["AGENT_RETRIEVAL_ENABLED"] == "${AGENT_RETRIEVAL_ENABLED:-true}"
    assert env["AGENT_QUERY_PLAN_MODE"] == "${AGENT_QUERY_PLAN_MODE:-hybrid}"
    assert env["LOCAL_EMBED_MODEL_PATH"] == "/models/bge-small-zh-v1.5"


def test_local_embedding_model_is_a_read_only_host_mount() -> None:
    """P3b3：95MB 模型不进镜像，只从宿主只读挂载到 /models。"""
    volumes = _compose()["services"]["agent"]["volumes"]
    assert "${LOCAL_EMBED_MODEL_DIR:-../../models}:/models:ro" in volumes
    model_mounts = [str(volume) for volume in volumes if "/models" in str(volume)]
    assert model_mounts and all(mount.endswith(":/models:ro") for mount in model_mounts)


def test_requirements_pin_local_embedding_deps() -> None:
    entries = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").split()
    for name in ("onnxruntime", "numpy", "tokenizers"):
        assert any(entry.startswith(f"{name}==") for entry in entries), name


def test_joins_a_external_network() -> None:
    compose = _compose()
    agent = compose["services"]["agent"]
    network = compose["networks"]["a_net"]
    assert agent["networks"] == ["a_net"]
    assert network["external"] is True
    assert "meeting-notes_default" in network["name"]


def test_no_env_file_or_dotenv_mount() -> None:
    agent = _compose()["services"]["agent"]
    assert "env_file" not in agent
    assert all(".env" not in str(volume) for volume in agent["volumes"])


def test_stop_grace_period_covers_the_session_budget() -> None:
    """t9/R1：默认 10s 会在 120s 会话中途 SIGKILL，留下 running 行 → 重启后永久 429。"""
    agent = _compose()["services"]["agent"]
    value = agent.get("stop_grace_period")
    assert value == "150s"
    assert int(str(value).rstrip("s")) >= 120


def test_dockerfile_non_root_and_uvicorn_entrypoint() -> None:
    text = _dockerfile()
    assert "python:3.12-slim" in text
    assert "USER 10001" in text
    assert 'CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8090"]' in text
    assert "HEALTHCHECK" in text
    copy_lines = [line for line in text.splitlines() if line.strip().upper().startswith("COPY")]
    assert copy_lines
    assert all(".env" not in line for line in copy_lines)
