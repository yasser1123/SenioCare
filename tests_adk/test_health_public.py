"""Public GET /health shows status only (audit P12, v5).

Lives in tests_adk/ because app/routers/health.py imports app/config.py, which
needs the real google.adk (tests/ replaces it with stubs). No model, no network:
the checks are faked.
"""

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def client_and_calls(monkeypatch):
    from app.routers import health

    calls = []

    async def model_check():
        calls.append("model")
        return {"ok": True, "url": "https://secret-tunnel.example/v1"}

    monkeypatch.setattr(health, "_check_database", lambda: {"ok": True, "latency_ms": 1})
    monkeypatch.setattr(health, "_check_model_reachable", model_check)
    monkeypatch.setattr(health, "_check_model_completion", model_check)
    app = FastAPI()
    app.include_router(health.router)
    return TestClient(app), calls, health


def test_public_health_returns_status_only_and_never_calls_the_model(client_and_calls):
    client, calls, _ = client_and_calls
    for url in ("/health", "/health?probe=full"):
        r = client.get(url)
        assert r.status_code == 200
        assert r.json() == {"status": "healthy", "service": "seniocare-api"}
    assert calls == []
    assert "secret-tunnel" not in client.get("/health").text


def test_public_health_reports_a_database_failure_as_degraded(client_and_calls, monkeypatch):
    client, _, health = client_and_calls
    monkeypatch.setattr(health, "_check_database", lambda: {"ok": False, "error": "down"})
    assert client.get("/health").json() == {"status": "degraded", "service": "seniocare-api"}


def test_the_details_moved_to_the_admin_debug_route(client_and_calls):
    from app import auth

    client, calls, _ = client_and_calls
    assert auth.is_admin_path("/debug/health")            # the middleware requires ADMIN_UIDS there
    body = client.get("/debug/health?probe=full").json()  # no middleware in this test app
    assert "model" in body and "checks" in body and calls == ["model", "model"]
