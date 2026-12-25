"""API мониторов: CRUD, изоляция пользователей, ручная проверка, история и статистика."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.core.metrics import metrics
from app.models import CheckResult
from tests.conftest import Handler, MockHTTP, monitor_payload

InstallMock = Callable[[Handler], MockHTTP]


def _create(client: TestClient, headers: dict[str, str], **overrides: Any) -> dict[str, Any]:
    resp = client.post("/api/monitors", json=monitor_payload(**overrides), headers=headers)
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------
def test_create_monitor(client: TestClient, auth_headers: dict[str, str]) -> None:
    body = _create(client, auth_headers, keyword="OK", is_public=False)
    assert body["name"] == "Example"
    assert body["url"] == "https://example.test/health"
    assert body["method"] == "GET"
    assert body["keyword"] == "OK"
    assert body["is_active"] is True
    assert body["is_public"] is False
    assert body["last_status"] == "pending"
    assert body["last_checked_at"] is None
    assert body["last_response_ms"] is None


def test_create_with_blank_keyword_stores_null(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    assert _create(client, auth_headers, keyword="   ")["keyword"] is None


def test_list_and_get(client: TestClient, auth_headers: dict[str, str]) -> None:
    assert client.get("/api/monitors", headers=auth_headers).json() == []
    first = _create(client, auth_headers, name="First")
    second = _create(client, auth_headers, name="Second")

    listing = client.get("/api/monitors", headers=auth_headers).json()
    assert [m["id"] for m in listing] == [first["id"], second["id"]]

    resp = client.get(f"/api/monitors/{second['id']}", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json()["name"] == "Second"


def test_get_missing_404(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = client.get("/api/monitors/12345", headers=auth_headers)
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Monitor not found"}


def test_monitors_require_auth(client: TestClient) -> None:
    assert client.get("/api/monitors").status_code == 401
    assert client.post("/api/monitors", json=monitor_payload()).status_code == 401
    assert client.get("/api/monitors/1").status_code == 401
    assert client.delete("/api/monitors/1").status_code == 401


@pytest.mark.parametrize(
    "overrides",
    [
        {"url": "not-a-url"},
        {"url": "ftp://example.test/"},
        {"name": ""},
        {"name": "x" * 101},
        {"method": "DELETE"},
        {"expected_status": 99},
        {"expected_status": 600},
        {"interval_seconds": 5},
        {"interval_seconds": 86401},
        {"timeout_seconds": 0},
        {"timeout_seconds": 61},
        {"keyword": "k" * 256},
    ],
)
def test_create_validation_422(
    client: TestClient, auth_headers: dict[str, str], overrides: dict[str, Any]
) -> None:
    resp = client.post("/api/monitors", json=monitor_payload(**overrides), headers=auth_headers)
    assert resp.status_code == 422


def test_create_missing_required_fields_422(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    resp = client.post("/api/monitors", json={"name": "no url"}, headers=auth_headers)
    assert resp.status_code == 422


def test_patch_partial(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = _create(client, auth_headers, keyword="hello")
    resp = client.patch(
        f"/api/monitors/{created['id']}",
        json={"name": "Renamed", "interval_seconds": 120},
        headers=auth_headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "Renamed"
    assert body["interval_seconds"] == 120
    # остальные поля не тронуты
    assert body["url"] == created["url"]
    assert body["keyword"] == "hello"
    assert body["expected_status"] == created["expected_status"]


def test_patch_null_semantics(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = _create(client, auth_headers, keyword="hello")
    resp = client.patch(
        f"/api/monitors/{created['id']}",
        json={"keyword": None, "name": None},
        headers=auth_headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["keyword"] is None  # keyword можно обнулить
    assert body["name"] == created["name"]  # NOT NULL-поле: null игнорируется


def test_patch_empty_body_is_noop(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = _create(client, auth_headers)
    resp = client.patch(f"/api/monitors/{created['id']}", json={}, headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json() == created


def test_patch_url_and_flags(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = _create(client, auth_headers)
    resp = client.patch(
        f"/api/monitors/{created['id']}",
        json={"url": "https://other.test/x", "is_active": False, "method": "HEAD"},
        headers=auth_headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["url"] == "https://other.test/x"
    assert body["is_active"] is False
    assert body["method"] == "HEAD"


def test_patch_validation_422(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = _create(client, auth_headers)
    resp = client.patch(
        f"/api/monitors/{created['id']}", json={"interval_seconds": 1}, headers=auth_headers
    )
    assert resp.status_code == 422


def test_patch_missing_404(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = client.patch("/api/monitors/999", json={"name": "x"}, headers=auth_headers)
    assert resp.status_code == 404


def test_delete_then_404(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = _create(client, auth_headers)
    resp = client.delete(f"/api/monitors/{created['id']}", headers=auth_headers)
    assert resp.status_code == 204
    assert resp.content == b""
    assert client.get(f"/api/monitors/{created['id']}", headers=auth_headers).status_code == 404
    assert client.delete(f"/api/monitors/{created['id']}", headers=auth_headers).status_code == 404
    assert client.get("/api/monitors", headers=auth_headers).json() == []


def test_delete_cascades_history(
    client: TestClient,
    auth_headers: dict[str, str],
    mock_http: InstallMock,
    app_session_factory: sessionmaker[Session],
) -> None:
    mock_http(lambda req: httpx.Response(500))
    created = _create(client, auth_headers)
    client.post(f"/api/monitors/{created['id']}/check-now", headers=auth_headers)
    assert client.delete(f"/api/monitors/{created['id']}", headers=auth_headers).status_code == 204
    with app_session_factory() as session:
        assert session.query(CheckResult).count() == 0


# ---------------------------------------------------------------------------
# Изоляция пользователей
# ---------------------------------------------------------------------------
def test_user_isolation(
    client: TestClient, auth_headers: dict[str, str], other_auth_headers: dict[str, str]
) -> None:
    mine = _create(client, auth_headers)
    url = f"/api/monitors/{mine['id']}"

    assert client.get("/api/monitors", headers=other_auth_headers).json() == []
    assert client.get(url, headers=other_auth_headers).status_code == 404
    assert client.patch(url, json={"name": "pwn"}, headers=other_auth_headers).status_code == 404
    assert client.delete(url, headers=other_auth_headers).status_code == 404
    for sub in ("checks", "stats", "incidents"):
        assert client.get(f"{url}/{sub}", headers=other_auth_headers).status_code == 404
    assert client.post(f"{url}/check-now", headers=other_auth_headers).status_code == 404

    # монитор владельца не пострадал
    resp = client.get(url, headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json()["name"] == mine["name"]


# ---------------------------------------------------------------------------
# check-now, история, статистика, инциденты
# ---------------------------------------------------------------------------
def test_check_now_up(
    client: TestClient, auth_headers: dict[str, str], mock_http: InstallMock
) -> None:
    mock = mock_http(lambda req: httpx.Response(200, text="service OK"))
    created = _create(client, auth_headers, keyword="OK")

    resp = client.post(f"/api/monitors/{created['id']}/check-now", headers=auth_headers)
    assert resp.status_code == 200
    result = resp.json()
    assert result["is_up"] is True
    assert result["status_code"] == 200
    assert result["error"] is None
    assert mock.calls == 1
    assert str(mock.requests[0].url) == "https://example.test/health"

    monitor = client.get(f"/api/monitors/{created['id']}", headers=auth_headers).json()
    assert monitor["last_status"] == "up"
    assert monitor["last_checked_at"] is not None
    assert metrics.get_value("pulsewatch_checks_total", {"result": "up"}) == 1


def test_check_now_down_opens_incident_and_recovery_closes_it(
    client: TestClient, auth_headers: dict[str, str], mock_http: InstallMock
) -> None:
    state = {"status": 502}
    mock_http(lambda req: httpx.Response(state["status"]))
    created = _create(client, auth_headers)
    base = f"/api/monitors/{created['id']}"

    resp = client.post(f"{base}/check-now", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json()["is_up"] is False
    assert resp.json()["error"] == "Unexpected status 502 (expected 200)"

    incidents = client.get(f"{base}/incidents", headers=auth_headers).json()
    assert len(incidents) == 1
    assert incidents[0]["monitor_id"] == created["id"]
    assert incidents[0]["resolved_at"] is None
    assert incidents[0]["cause"] == "Unexpected status 502 (expected 200)"

    state["status"] = 200
    client.post(f"{base}/check-now", headers=auth_headers)
    incidents = client.get(f"{base}/incidents", headers=auth_headers).json()
    assert len(incidents) == 1
    assert incidents[0]["resolved_at"] is not None


def test_check_now_network_error_retried(
    client: TestClient, auth_headers: dict[str, str], mock_http: InstallMock
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    mock = mock_http(handler)
    created = _create(client, auth_headers)
    resp = client.post(f"/api/monitors/{created['id']}/check-now", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["is_up"] is False
    assert body["status_code"] is None
    assert "Timeout" in body["error"]
    assert mock.calls == 3  # retry_attempts=2 в тестовых настройках


def test_checks_history_newest_first_and_limit(
    client: TestClient, auth_headers: dict[str, str], mock_http: InstallMock
) -> None:
    codes = iter([200, 500, 200])
    mock_http(lambda req: httpx.Response(next(codes)))
    created = _create(client, auth_headers)
    base = f"/api/monitors/{created['id']}"
    ids = [client.post(f"{base}/check-now", headers=auth_headers).json()["id"] for _ in range(3)]

    checks = client.get(f"{base}/checks", headers=auth_headers).json()
    assert [c["id"] for c in checks] == list(reversed(ids))
    assert [c["is_up"] for c in checks] == [True, False, True]

    limited = client.get(f"{base}/checks", params={"limit": 2}, headers=auth_headers).json()
    assert [c["id"] for c in limited] == [ids[2], ids[1]]


@pytest.mark.parametrize("limit", [0, -1, 1001, "abc"])
def test_checks_limit_validation(
    client: TestClient, auth_headers: dict[str, str], limit: object
) -> None:
    created = _create(client, auth_headers)
    resp = client.get(
        f"/api/monitors/{created['id']}/checks", params={"limit": limit}, headers=auth_headers
    )
    assert resp.status_code == 422


def test_checks_limit_upper_bound_ok(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = _create(client, auth_headers)
    resp = client.get(
        f"/api/monitors/{created['id']}/checks", params={"limit": 1000}, headers=auth_headers
    )
    assert resp.status_code == 200
    assert resp.json() == []


def test_stats(
    client: TestClient,
    auth_headers: dict[str, str],
    app_session_factory: sessionmaker[Session],
) -> None:
    created = _create(client, auth_headers)
    now = datetime.now(UTC)
    with app_session_factory() as session:
        for i, (up, ms) in enumerate([(True, 100.0), (True, 200.0), (False, None), (True, 300.0)]):
            session.add(
                CheckResult(
                    monitor_id=created["id"],
                    checked_at=now - timedelta(minutes=i + 1),
                    is_up=up,
                    response_ms=ms,
                )
            )
        session.add(
            CheckResult(
                monitor_id=created["id"],
                checked_at=now - timedelta(hours=48),
                is_up=False,
                response_ms=5000.0,
            )
        )
        session.commit()

    resp = client.get(f"/api/monitors/{created['id']}/stats", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json() == {
        "monitor_id": created["id"],
        "period_hours": 24,
        "total_checks": 4,
        "up_checks": 3,
        "uptime_percent": 75.0,
        "avg_response_ms": 200.0,
        "p95_response_ms": 300.0,
    }

    week = client.get(
        f"/api/monitors/{created['id']}/stats", params={"hours": 72}, headers=auth_headers
    ).json()
    assert week["period_hours"] == 72
    assert week["total_checks"] == 5
    assert week["uptime_percent"] == 60.0


def test_stats_without_checks(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = _create(client, auth_headers)
    body = client.get(f"/api/monitors/{created['id']}/stats", headers=auth_headers).json()
    assert body["total_checks"] == 0
    assert body["uptime_percent"] is None
    assert body["p95_response_ms"] is None


@pytest.mark.parametrize(("hours", "status"), [(0, 422), (721, 422), (1, 200), (720, 200)])
def test_stats_hours_validation(
    client: TestClient, auth_headers: dict[str, str], hours: int, status: int
) -> None:
    created = _create(client, auth_headers)
    resp = client.get(
        f"/api/monitors/{created['id']}/stats", params={"hours": hours}, headers=auth_headers
    )
    assert resp.status_code == status


def test_incidents_empty_and_limit_validation(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    created = _create(client, auth_headers)
    base = f"/api/monitors/{created['id']}/incidents"
    assert client.get(base, headers=auth_headers).json() == []
    assert client.get(base, params={"limit": 0}, headers=auth_headers).status_code == 422


def test_incidents_newest_first(
    client: TestClient, auth_headers: dict[str, str], mock_http: InstallMock
) -> None:
    codes = iter([500, 200, 500])
    mock_http(lambda req: httpx.Response(next(codes)))
    created = _create(client, auth_headers)
    base = f"/api/monitors/{created['id']}"
    for _ in range(3):
        client.post(f"{base}/check-now", headers=auth_headers)
    incidents = client.get(f"{base}/incidents", headers=auth_headers).json()
    assert len(incidents) == 2
    assert incidents[0]["resolved_at"] is None  # самый свежий — открытый
    assert incidents[1]["resolved_at"] is not None
    assert incidents[0]["id"] > incidents[1]["id"]
