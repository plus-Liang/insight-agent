"""/health 与 /version 的行为（不依赖 Docker）。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_health_returns_exact_payload() -> None:
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": "0.2.0"}
    assert response.headers["content-type"].startswith("application/json")


def test_version_falls_back_to_dev(monkeypatch) -> None:
    monkeypatch.delenv("GIT_SHA", raising=False)
    with TestClient(app) as client:
        response = client.get("/version")
    assert response.status_code == 200
    assert response.json() == {"version": "0.2.0", "commit": "dev"}


def test_version_reports_build_sha(monkeypatch) -> None:
    monkeypatch.setenv("GIT_SHA", "abc1234")
    with TestClient(app) as client:
        response = client.get("/version")
    assert response.json() == {"version": "0.2.0", "commit": "abc1234"}
