"""API аутентификации: регистрация, вход, профиль."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security import create_access_token
from tests.conftest import TEST_PASSWORD


def _register(client: TestClient, email: str, password: str = TEST_PASSWORD) -> httpx.Response:
    return client.post("/api/auth/register", json={"email": email, "password": password})


def _login(client: TestClient, email: str, password: str = TEST_PASSWORD) -> httpx.Response:
    return client.post("/api/auth/login", data={"username": email, "password": password})


def test_register_returns_201(client: TestClient) -> None:
    resp = _register(client, "new@example.com")
    assert resp.status_code == 201
    body = resp.json()
    assert body["email"] == "new@example.com"
    assert isinstance(body["id"], int)
    assert body["created_at"].endswith(("Z", "+00:00"))
    assert "password" not in body and "password_hash" not in body


def test_register_normalizes_email(client: TestClient) -> None:
    resp = _register(client, "Mixed.Case@Example.COM")
    assert resp.status_code == 201
    assert resp.json()["email"] == "mixed.case@example.com"


def test_register_duplicate_is_409_case_insensitive(client: TestClient) -> None:
    assert _register(client, "dup@example.com").status_code == 201
    resp = _register(client, "DUP@Example.com")
    assert resp.status_code == 409
    assert resp.json() == {"detail": "Email already registered"}


@pytest.mark.parametrize(
    "payload",
    [
        {"email": "weak@example.com", "password": "short"},
        {"email": "weak@example.com", "password": "x" * 129},
        {"email": "not-an-email", "password": TEST_PASSWORD},
        {"email": "weak@example.com"},
        {},
    ],
)
def test_register_validation_422(client: TestClient, payload: dict[str, str]) -> None:
    resp = client.post("/api/auth/register", json=payload)
    assert resp.status_code == 422


def test_login_ok(client: TestClient) -> None:
    _register(client, "login@example.com")
    resp = _login(client, "login@example.com")
    assert resp.status_code == 200
    body = resp.json()
    assert body["token_type"] == "bearer"
    assert body["access_token"].count(".") == 2


def test_login_email_case_insensitive(client: TestClient) -> None:
    _register(client, "case@example.com")
    assert _login(client, "CASE@example.com").status_code == 200


def test_login_wrong_password_401(client: TestClient) -> None:
    _register(client, "wrong@example.com")
    resp = _login(client, "wrong@example.com", "not-the-password")
    assert resp.status_code == 401
    assert resp.headers["WWW-Authenticate"] == "Bearer"
    assert resp.json() == {"detail": "Incorrect email or password"}


def test_login_unknown_user_401(client: TestClient) -> None:
    resp = _login(client, "ghost@example.com")
    assert resp.status_code == 401
    assert resp.json() == {"detail": "Incorrect email or password"}


def test_login_requires_form_fields(client: TestClient) -> None:
    resp = client.post("/api/auth/login", json={"username": "a@b.c", "password": "x"})
    assert resp.status_code == 422


def test_me_with_token(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = client.get("/api/auth/me", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json()["email"] == "alice@example.com"


def test_me_without_token_401(client: TestClient) -> None:
    resp = client.get("/api/auth/me")
    assert resp.status_code == 401


@pytest.mark.parametrize("token", ["garbage", "a.b.c", ""])
def test_me_with_invalid_token_401(client: TestClient, token: str) -> None:
    resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401


def test_me_with_expired_token_401(
    client: TestClient, settings: Settings, auth_headers: dict[str, str]
) -> None:
    past = datetime.now(UTC) - timedelta(days=2)
    token = jwt.encode(
        {"sub": "1", "iat": past, "exp": past + timedelta(minutes=1)},
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401


def test_me_token_for_deleted_or_unknown_user_401(client: TestClient, settings: Settings) -> None:
    token = create_access_token("99999", settings)
    resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401


def test_me_token_with_non_numeric_subject_401(client: TestClient, settings: Settings) -> None:
    token = create_access_token("alice", settings)
    resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401
