"""API: мониторы типа TCP (проверка сервера по IP:порт)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.tcp_helpers import closed_port, listening_port


def _tcp_payload(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "name": "Мой VPS",
        "check_type": "tcp",
        "url": "203.0.113.10:22",
        "interval_seconds": 60,
        "timeout_seconds": 2,
    }
    data.update(overrides)
    return data


def test_create_tcp_monitor(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = client.post(
        "/api/monitors", json=_tcp_payload(url="tcp://203.0.113.10:22"), headers=auth_headers
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["check_type"] == "tcp"
    assert body["url"] == "203.0.113.10:22"  # префикс tcp:// нормализован


def test_http_is_default_check_type(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = client.post(
        "/api/monitors",
        json={"name": "site", "url": "https://example.test/"},
        headers=auth_headers,
    )
    assert resp.status_code == 201
    assert resp.json()["check_type"] == "http"


@pytest.mark.parametrize(
    "payload",
    [
        _tcp_payload(url="203.0.113.10"),  # нет порта
        _tcp_payload(url="203.0.113.10:70000"),
        _tcp_payload(url="https://example.com"),
        _tcp_payload(check_type="icmp"),
        {"name": "bare ip as http", "url": "203.0.113.10"},
    ],
)
def test_create_invalid_target_422(
    client: TestClient, auth_headers: dict[str, str], payload: dict[str, Any]
) -> None:
    resp = client.post("/api/monitors", json=payload, headers=auth_headers)
    assert resp.status_code == 422, resp.text


def test_bare_ip_http_error_mentions_tcp(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = client.post(
        "/api/monitors", json={"name": "x", "url": "203.0.113.10"}, headers=auth_headers
    )
    assert resp.status_code == 422
    assert "TCP" in str(resp.json()["detail"])


def test_patch_switch_http_to_tcp(client: TestClient, auth_headers: dict[str, str]) -> None:
    created = client.post(
        "/api/monitors", json={"name": "s", "url": "https://example.test/"}, headers=auth_headers
    ).json()
    mid = created["id"]

    # Смена типа без нового адреса: старый URL не годится для TCP → 422 и ничего не меняется
    resp = client.patch(f"/api/monitors/{mid}", json={"check_type": "tcp"}, headers=auth_headers)
    assert resp.status_code == 422
    assert client.get(f"/api/monitors/{mid}", headers=auth_headers).json()["check_type"] == "http"

    resp = client.patch(
        f"/api/monitors/{mid}",
        json={"check_type": "tcp", "url": "203.0.113.10:22"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["check_type"] == "tcp"


def test_patch_url_validated_against_stored_type(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    mid = client.post("/api/monitors", json=_tcp_payload(), headers=auth_headers).json()["id"]
    bad = client.patch(
        f"/api/monitors/{mid}", json={"url": "https://example.com"}, headers=auth_headers
    )
    assert bad.status_code == 422
    assert "порт" in bad.json()["detail"]
    ok = client.patch(
        f"/api/monitors/{mid}", json={"url": "tcp://10.0.0.5:3306"}, headers=auth_headers
    )
    assert ok.status_code == 200
    assert ok.json()["url"] == "10.0.0.5:3306"


def test_check_now_tcp_up_and_down(client: TestClient, auth_headers: dict[str, str]) -> None:
    with listening_port() as port:
        mid = client.post(
            "/api/monitors", json=_tcp_payload(url=f"127.0.0.1:{port}"), headers=auth_headers
        ).json()["id"]
        res = client.post(f"/api/monitors/{mid}/check-now", headers=auth_headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["is_up"] is True and body["status_code"] is None

    dead = closed_port()
    client.patch(
        f"/api/monitors/{mid}",
        json={"url": f"127.0.0.1:{dead}", "timeout_seconds": 0.3},
        headers=auth_headers,
    )
    res = client.post(f"/api/monitors/{mid}/check-now", headers=auth_headers)
    assert res.json()["is_up"] is False
    incidents = client.get(f"/api/monitors/{mid}/incidents", headers=auth_headers).json()
    assert len(incidents) == 1 and incidents[0]["resolved_at"] is None
