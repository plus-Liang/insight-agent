"""配置契约：只读 env、缺 token 明确报错、httpx 客户端 base_url/token 头正确。"""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from app.config import (
    ConfigError,
    Settings,
    create_internal_client,
    get_settings,
    require_a_base_url,
    require_internal_token,
)

TOKEN = "unit-test-token-0123456789abcdef"


def _clear_env(monkeypatch) -> None:
    for key in (
        "A_BASE_URL",
        "AGENT_INTERNAL_TOKEN",
        "AGENT_DB_PATH",
        "AGENT_RETRIEVAL_ENABLED",
        "LOCAL_EMBED_MODEL_PATH",
    ):
        monkeypatch.delenv(key, raising=False)


def test_defaults_when_env_missing(monkeypatch) -> None:
    _clear_env(monkeypatch)
    settings = get_settings()
    assert settings.a_base_url == "http://app:8080"
    assert settings.agent_internal_token.get_secret_value() == ""
    assert settings.agent_db_path == "./data/agent.db"
    assert settings.agent_retrieval_enabled is True  # P6-C2 默认开
    assert settings.local_embed_model_path == "/models/bge-small-zh-v1.5"  # P3b3 默认


def test_retrieval_can_be_disabled_by_env(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_RETRIEVAL_ENABLED", "false")
    assert get_settings().agent_retrieval_enabled is False


def test_local_embed_model_path_is_configurable(monkeypatch) -> None:
    monkeypatch.setenv("LOCAL_EMBED_MODEL_PATH", "/opt/models/bge-small-zh-v1.5")
    assert get_settings().local_embed_model_path == "/opt/models/bge-small-zh-v1.5"


def test_env_is_read(monkeypatch) -> None:
    monkeypatch.setenv("A_BASE_URL", "http://a.internal:8080")
    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", TOKEN)
    monkeypatch.setenv("AGENT_DB_PATH", "/tmp/agent.db")
    settings = get_settings()
    assert settings.a_base_url == "http://a.internal:8080"
    assert settings.agent_db_path == "/tmp/agent.db"
    assert require_internal_token() == TOKEN


def test_missing_token_raises_explicit_config_error(monkeypatch) -> None:
    _clear_env(monkeypatch)
    with pytest.raises(ConfigError) as excinfo:
        require_internal_token()
    message = str(excinfo.value)
    assert "AGENT_INTERNAL_TOKEN" in message
    assert "not configured" in message


def test_missing_token_blocks_client_but_not_health(monkeypatch) -> None:
    _clear_env(monkeypatch)
    with pytest.raises(ConfigError):
        create_internal_client()
    # health 不依赖 token：应用可导入、可起服务（见 test_health）
    assert get_settings().agent_internal_token.get_secret_value() == ""


def test_invalid_base_url_raises(monkeypatch) -> None:
    monkeypatch.setenv("A_BASE_URL", "app:8080")
    with pytest.raises(ConfigError) as excinfo:
        require_a_base_url()
    assert "A_BASE_URL" in str(excinfo.value)


def test_client_sends_base_url_and_token_header(monkeypatch) -> None:
    monkeypatch.setenv("A_BASE_URL", "http://a.internal:8080/")
    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", TOKEN)
    client = create_internal_client(timeout=5.0)
    try:
        assert client.base_url.host == "a.internal"
        assert client.base_url.port == 8080
        assert client.headers["X-Agent-Token"] == TOKEN
        assert client.timeout.connect == 5.0
        assert client.timeout.read == 5.0
    finally:
        client.close()


def test_settings_repr_masks_token() -> None:
    settings = Settings(agent_internal_token=SecretStr(TOKEN))
    assert TOKEN not in repr(settings)
    assert TOKEN not in str(settings.agent_internal_token)
