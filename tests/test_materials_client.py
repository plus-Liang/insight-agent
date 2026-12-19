"""P6-C1 材料客户端：路径/头/白名单解析、错误映射、无 token、无 transcript。"""

from __future__ import annotations

import json

import httpx
import pytest

from app.a_client import AAuthError, AClientError, ABadResponseError, ATimeoutError
from app.config import ConfigError
from app.retrieval.materials import MaterialsClient

TOKEN = "unit-test-token-0123456789abcdef"

FULL_ITEM = {
    "task_id": 926,
    "scene": "meeting",
    "summary": "项目周会摘要",
    "keypoints": [{"title": "排期", "detail": "下周一交付"}],
    "snippets": [{"text": "客户提到延迟", "start": 0, "end": 6}],
    "todos": [{"action": "发送周报", "owner": "张三", "deadline": "周五", "done": False}],
    "updated_at": "2026-12-11T10:00:00Z",
}


def _client(handler) -> MaterialsClient:
    http = httpx.Client(base_url="http://a.internal", transport=httpx.MockTransport(handler))
    return MaterialsClient(token=TOKEN, http_client=http)


def test_missing_token_raises_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_INTERNAL_TOKEN", raising=False)

    with pytest.raises(ConfigError) as excinfo:
        MaterialsClient(base_url="http://a.internal")

    assert "AGENT_INTERNAL_TOKEN" in str(excinfo.value)


def test_empty_explicit_token_raises_config_error() -> None:
    with pytest.raises(ConfigError):
        MaterialsClient(base_url="http://a.internal", token="   ")


