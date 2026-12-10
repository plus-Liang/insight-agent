"""结构化日志：单行 JSON、必填字段、token 绝不落日志。"""

from __future__ import annotations

import io
import json

from app.log import configure_logging, get_logger

TOKEN = "unit-test-token-0123456789abcdef"


def _lines(stream: io.StringIO) -> list[dict]:
    raw_lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    return [json.loads(line) for line in raw_lines]


def test_log_line_is_json_with_required_fields(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", TOKEN)
    stream = io.StringIO()
    configure_logging("INFO", stream)
    get_logger("test").info("hello", extra={"task_id": 42})

    payloads = _lines(stream)
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["msg"] == "hello"
    assert payload["level"] == "INFO"
    assert payload["task_id"] == 42
    assert payload["ts"].endswith("Z")


def test_token_never_written_to_log(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", TOKEN)
    stream = io.StringIO()
    configure_logging("INFO", stream)
    log = get_logger("test")

    log.info("call A with token=%s", TOKEN)
    log.info("startup", extra={"a_base_url": "http://app:8080", "token_configured": True})
    log.info("headers", extra={"authorization": f"X-Agent-Token: {TOKEN}"})

    raw = stream.getvalue()
    assert TOKEN not in raw
    assert "***" in raw
    assert all("token" not in payload.get("authorization", "").lower() for payload in _lines(stream))


def test_secret_named_extra_is_masked(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", TOKEN)
    stream = io.StringIO()
    configure_logging("INFO", stream)
    get_logger("test").info("config", extra={"agent_internal_token": TOKEN})

    payload = _lines(stream)[0]
    assert payload["agent_internal_token"] == "***"