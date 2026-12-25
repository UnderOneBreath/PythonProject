"""Публичные эндпоинты: статус-страница, /health, /metrics, HTML, middleware, ошибки."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.api.routes import status as status_routes
from app.main import create_app
from app.models import CheckResult, Monitor
from tests.conftest import make_settings, monitor_payload


def _create(client: TestClient, headers: dict[str, str], **overrides: Any) -> dict[str, Any]:
    resp = client.post("/api/monitors", json=monitor_payload(**overrides), headers=headers)
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


def _set_status(sf: sessionmaker[Session], monitor_id: int, status: str) -> None:
    with sf() as session:
        monitor = session.get(Monitor, monitor_id)
        assert monitor is not None
        monitor.last_status = status
        monitor.last_checked_at = datetime.now(UTC)
        monitor.last_response_ms = 42.0
        session.commit()


# ---------------------------------------------------------------------------
# /api/status
# ---------------------------------------------------------------------------
def test_status_empty(client: TestClient) -> None:
    resp = client.get("/api/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["overall"] == "unknown"
    assert body["monitors"] == []
    assert body["generated_at"].endswith(("Z", "+00:00"))


def test_status_shows_only_public_active_monitors(
    client: TestClient,
    auth_headers: dict[str, str],
    other_auth_headers: dict[str, str],
    app_session_factory: sessionmaker[Session],
) -> None:
    visible_a = _create(client, auth_headers, name="Alpha API")
    visible_b = _create(client, other_auth_headers, name="Beta site")  # другой пользователь
    _create(client, auth_headers, name="Private", is_public=False)
    _create(client, auth_headers, name="Paused", is_active=False)

    _set_status(app_session_factory, visible_a["id"], "up")
    with app_session_factory() as session:
        session.add(
            CheckResult(
                monitor_id=visible_a["id"],
                checked_at=datetime.now(UTC) - timedelta(minutes=5),
                is_up=True,
                response_ms=42.0,
            )
        )
        session.commit()

    body = client.get("/api/status").json()
    assert [m["name"] for m in body["monitors"]] == ["Alpha API", "Beta site"]
    alpha, beta = body["monitors"]
    assert set(alpha) == {
        "id",
        "name",
        "status",
        "uptime_24h",
        "last_response_ms",
        "last_checked_at",
    }
    # приватные данные (url, владелец) наружу не отдаются
    assert "url" not in alpha and "owner_id" not in alpha
    assert alpha["id"] == visible_a["id"]
    assert alpha["status"] == "up"
    assert alpha["uptime_24h"] == 100.0
    assert alpha["last_response_ms"] == 42.0
    assert alpha["last_checked_at"] is not None
    assert beta["id"] == visible_b["id"]
    assert beta["status"] == "pending"
    assert beta["uptime_24h"] is None
    # up + pending → pending игнорируется
    assert body["overall"] == "operational"


@pytest.mark.parametrize(
    ("statuses", "overall"),
    [
        (["up", "up"], "operational"),
        (["down", "down"], "outage"),
        (["up", "down"], "degraded"),
        (["down", "pending"], "outage"),
        (["pending", "pending"], "unknown"),
    ],
)
def test_status_overall(
    client: TestClient,
    auth_headers: dict[str, str],
    app_session_factory: sessionmaker[Session],
    statuses: list[str],
    overall: str,
) -> None:
    for i, status in enumerate(statuses):
        created = _create(client, auth_headers, name=f"m{i}")
        if status != "pending":
            _set_status(app_session_factory, created["id"], status)
    assert client.get("/api/status").json()["overall"] == overall


# ---------------------------------------------------------------------------
# /health, /metrics
# ---------------------------------------------------------------------------
def test_health(client: TestClient) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "db": "ok", "version": "1.0.0"}


def test_health_db_down_returns_503(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_ping(session: Session) -> None:
        raise RuntimeError("connection refused")

    monkeypatch.setattr(status_routes.system_repo, "ping", broken_ping)
    resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["status"] == "error"
    assert resp.json()["db"] == "error"


def test_metrics_endpoint(
    client: TestClient, auth_headers: dict[str, str], app_session_factory: sessionmaker[Session]
) -> None:
    created = _create(client, auth_headers)
    _set_status(app_session_factory, created["id"], "down")
    client.get(f"/api/monitors/{created['id']}", headers=auth_headers)
    client.get("/api/monitors/999999", headers=auth_headers)

    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    text = resp.text
    assert "# TYPE pulsewatch_http_requests_total counter" in text
    # в метках — шаблон пути роута, а не реальный id (иначе взрыв кардинальности)
    assert (
        'pulsewatch_http_requests_total{method="GET",path="/api/monitors/{monitor_id}",'
        'status="200"} 1' in text
    )
    assert 'path="/api/monitors/{monitor_id}",status="404"} 1' in text
    assert f"/api/monitors/{created['id']}" not in text
    assert 'pulsewatch_http_requests_total{method="POST",path="/api/auth/register",' in text
    assert "pulsewatch_http_request_duration_seconds_bucket" in text
    assert "pulsewatch_monitors_down 1" in text


def test_metrics_unmatched_route_label(client: TestClient) -> None:
    client.get("/definitely/not/here/123")
    assert 'path="<unmatched>",status="404"' in client.get("/metrics").text


def test_metrics_survives_db_error(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(session: Session) -> int:
        raise RuntimeError("db is gone")

    monkeypatch.setattr(status_routes.monitors_repo, "count_down_active", broken)
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "pulsewatch_http_requests_total" in resp.text


# ---------------------------------------------------------------------------
# Middleware: X-Request-ID
# ---------------------------------------------------------------------------
def test_request_id_generated(client: TestClient) -> None:
    resp = client.get("/health")
    request_id = resp.headers["X-Request-ID"]
    assert len(request_id) == 32


def test_request_id_echoed(client: TestClient) -> None:
    resp = client.get("/health", headers={"X-Request-ID": "my-trace-id.123"})
    assert resp.headers["X-Request-ID"] == "my-trace-id.123"


def test_unsafe_request_id_replaced(client: TestClient) -> None:
    resp = client.get("/health", headers={"X-Request-ID": "bad id; rm -rf"})
    assert resp.headers["X-Request-ID"] != "bad id; rm -rf"
    assert len(resp.headers["X-Request-ID"]) == 32


def test_request_id_on_error_responses(client: TestClient) -> None:
    resp = client.get("/nope", headers={"X-Request-ID": "trace-404"})
    assert resp.status_code == 404
    assert resp.headers["X-Request-ID"] == "trace-404"


# ---------------------------------------------------------------------------
# HTML и статика
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/", "/status"])
def test_html_pages(client: TestClient, path: str) -> None:
    resp = client.get(path)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert "PulseWatch" in resp.text


def test_static_files_served(client: TestClient) -> None:
    resp = client.get("/static/app.css")
    assert resp.status_code == 200


def test_unknown_route_404(client: TestClient) -> None:
    resp = client.get("/api/does-not-exist")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Not Found"}


def test_openapi_available(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    assert "/api/monitors/{monitor_id}/check-now" in schema["paths"]
    assert "/api/status" in schema["paths"]


# ---------------------------------------------------------------------------
# Глобальный обработчик ошибок и жизненный цикл
# ---------------------------------------------------------------------------
def test_unhandled_exception_returns_500_json(app: FastAPI) -> None:
    async def boom() -> None:
        raise RuntimeError("unexpected")

    app.add_api_route("/boom", boom)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        resp = test_client.get("/boom", headers={"X-Request-ID": "trace-500"})
        metrics_text = test_client.get("/metrics").text
    assert resp.status_code == 500
    assert resp.json() == {"detail": "Internal server error", "request_id": "trace-500"}
    assert resp.headers["X-Request-ID"] == "trace-500"
    assert 'path="/boom",status="500"' in metrics_text


def test_lifespan_with_scheduler_enabled(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path / "sched.db", scheduler_enabled=True, scheduler_tick_seconds=60
    )
    application = create_app(settings)
    with TestClient(application) as test_client:
        scheduler = application.state.scheduler
        assert scheduler is not None
        assert scheduler.running
        assert test_client.get("/health").status_code == 200
    assert not scheduler.running


def test_lifespan_without_scheduler(app: FastAPI, client: TestClient) -> None:
    assert app.state.scheduler is None
    assert app.state.settings.environment == "test"
