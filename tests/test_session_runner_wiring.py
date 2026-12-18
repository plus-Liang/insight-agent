"""后台 runner 的构造契约（回归）：session_service 传给 Orchestrator 的关键字必须真的存在。

背景（2026-12-18）：删除待办后 `Orchestrator.__init__` 去掉了 `retrieval_enabled`，但
`build_default_service` 的 runner 闭包仍在传它 → 线上每次自动检索会话都 `TypeError`、
表现成 `TOOL_FAILED`。单测原先注入假 runner，绕过了这行代码，所以没拦住。
这里用假 Orchestrator 把「构造参数」钉死：多传/少传关键字都会立刻红。
"""

from __future__ import annotations

import pytest

from app.orchestrator import session_service as svc


class _Secret:
    def __init__(self, value: str) -> None:
        self._value = value

    def get_secret_value(self) -> str:
        return self._value


class _Settings:
    def __init__(self, db_path: str) -> None:
        self.agent_db_path = db_path
        self.agent_retrieval_enabled = True
        self.a_base_url = "http://127.0.0.1:9"
        self.agent_internal_token = _Secret("t")


class _Closable:
    """runner 的 finally 会 close 客户端；假对象也要有这个口。"""

    def close(self) -> None:
        return None


def test_runner_constructs_orchestrator_with_supported_kwargs(monkeypatch, tmp_path) -> None:
    captured: dict[str, object] = {}

    class _FakeOrchestrator:
        def __init__(self, store, client, *, materials_client=None, **kwargs):
            if kwargs:
                raise TypeError(f"unexpected keyword arguments: {sorted(kwargs)}")
            captured["materials_client"] = materials_client

        def execute_session(self, session_id: str):
            captured["session_id"] = session_id

    monkeypatch.setattr(svc, "Orchestrator", _FakeOrchestrator)
    monkeypatch.setattr(svc, "AInternalClient", lambda *args, **kwargs: _Closable())
    monkeypatch.setattr(svc, "MaterialsClient", lambda *args, **kwargs: _Closable())
    monkeypatch.setattr(svc, "get_settings", lambda: _Settings(str(tmp_path / "agent.db")))

    service = svc.build_default_service()
    service._runner("sid-wiring")

    assert captured["session_id"] == "sid-wiring"
    # 自动检索开启时材料客户端要传进去（关闭时传 None）
    assert captured["materials_client"] is not None


def test_runner_omits_materials_client_when_retrieval_disabled(monkeypatch, tmp_path) -> None:
    captured: dict[str, object] = {}

    class _FakeOrchestrator:
        def __init__(self, store, client, *, materials_client=None, **kwargs):
            if kwargs:
                raise TypeError(f"unexpected keyword arguments: {sorted(kwargs)}")
            captured["materials_client"] = materials_client

        def execute_session(self, session_id: str):
            captured["session_id"] = session_id

    settings = _Settings(str(tmp_path / "agent2.db"))
    settings.agent_retrieval_enabled = False
    monkeypatch.setattr(svc, "Orchestrator", _FakeOrchestrator)
    monkeypatch.setattr(svc, "AInternalClient", lambda *args, **kwargs: _Closable())
    monkeypatch.setattr(svc, "MaterialsClient", pytest.fail)  # 关闭时不该被创建
    monkeypatch.setattr(svc, "get_settings", lambda: settings)

    svc.build_default_service()._runner("sid-off")

    assert captured["session_id"] == "sid-off"
    assert captured["materials_client"] is None
