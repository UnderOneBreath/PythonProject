"""Общие фикстуры тестов PulseWatch.

* Каждый тест получает собственную файловую SQLite-БД в ``tmp_path``.
* Никаких реальных сетевых запросов: все HTTP-проверки идут через ``httpx.MockTransport``.
* Настройки создаются явно с ``_env_file=None`` — локальный ``.env`` не влияет на тесты.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import get_http_client
from app.core import security
from app.core.config import Settings
from app.core.metrics import metrics
from app.db.session import init_db, make_engine
from app.main import create_app
from app.models import User

TEST_PASSWORD = "s3cret-Passw0rd"

Handler = Callable[[httpx.Request], httpx.Response]


def make_settings(db_path: Path, **overrides: Any) -> Settings:
    """Тестовые настройки: файл SQLite, без планировщика, без задержек между повторами."""
    params: dict[str, Any] = {
        "database_url": f"sqlite:///{db_path.as_posix()}",
        "environment": "test",
        "scheduler_enabled": False,
        "log_json": False,
        "log_level": "WARNING",
        "jwt_secret": "test-secret-key-for-pulsewatch-tests",
        "retry_attempts": 2,
        "retry_backoff_seconds": 0.0,
        "checker_concurrency": 10,
    }
    params.update(overrides)
    return Settings(_env_file=None, **params)  # type: ignore[call-arg]


@pytest.fixture(autouse=True)
def _reset_metrics() -> Iterator[None]:
    """Глобальный реестр метрик — синглтон; изолируем тесты друг от друга."""
    metrics.reset()
    yield
    metrics.reset()


@pytest.fixture
def fast_hashing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ускоряем PBKDF2 в API-тестах (число итераций хранится в самом хеше)."""
    monkeypatch.setattr(security, "PBKDF2_ITERATIONS", 1_000)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path / "pulsewatch-test.db")


# ---------------------------------------------------------------------------
# HTTP-моки
# ---------------------------------------------------------------------------
@dataclass
class MockHTTP:
    """Обёртка над ``httpx.MockTransport``: считает вызовы и запоминает запросы."""

    handler: Handler
    requests: list[httpx.Request] = field(default_factory=list)

    @property
    def calls(self) -> int:
        return len(self.requests)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport)


@pytest.fixture
def mock_transport_factory() -> Callable[[Handler], MockHTTP]:
    """Фабрика: ``mock = factory(lambda req: httpx.Response(200))``; ``mock.client()``."""

    def factory(handler: Handler) -> MockHTTP:
        return MockHTTP(handler)

    return factory


# ---------------------------------------------------------------------------
# БД без приложения (для unit-тестов планировщика)
# ---------------------------------------------------------------------------
@pytest.fixture
def engine(settings: Settings) -> Iterator[Engine]:
    eng = make_engine(settings.database_url)
    init_db(bind=eng)
    yield eng
    eng.dispose()


@pytest.fixture
def session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture
def owner(session_factory: sessionmaker[Session]) -> User:
    """Пользователь-владелец мониторов (хеш пароля не важен для unit-тестов)."""
    with session_factory() as session:
        user = User(email="owner@example.com", password_hash="x")
        session.add(user)
        session.commit()
        session.refresh(user)
        return user


# ---------------------------------------------------------------------------
# Приложение и API-клиент
# ---------------------------------------------------------------------------
@pytest.fixture
def app(settings: Settings, fast_hashing: None) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    # ``with`` запускает lifespan: init_db создаёт схему; на выходе engine закрывается.
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def app_session_factory(app: FastAPI, client: TestClient) -> sessionmaker[Session]:
    """Фабрика сессий той же БД, что и у приложения (схема уже создана lifespan'ом)."""
    factory: sessionmaker[Session] = app.state.session_factory
    return factory


def register_and_login(
    client: TestClient, email: str, password: str = TEST_PASSWORD
) -> dict[str, str]:
    resp = client.post("/api/auth/register", json={"email": email, "password": password})
    assert resp.status_code == 201, resp.text
    resp = client.post("/api/auth/login", data={"username": email, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.fixture
def auth_headers(client: TestClient) -> dict[str, str]:
    return register_and_login(client, "alice@example.com")


@pytest.fixture
def other_auth_headers(client: TestClient) -> dict[str, str]:
    return register_and_login(client, "bob@example.com")


@pytest.fixture
def mock_http(
    app: FastAPI, mock_transport_factory: Callable[[Handler], MockHTTP]
) -> Callable[[Handler], MockHTTP]:
    """Подменить HTTP-клиент эндпоинта check-now на MockTransport с заданным обработчиком."""

    def install(handler: Handler) -> MockHTTP:
        mock = mock_transport_factory(handler)

        async def _override() -> AsyncIterator[httpx.AsyncClient]:
            async with mock.client() as c:
                yield c

        app.dependency_overrides[get_http_client] = _override
        return mock

    return install


def monitor_payload(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "name": "Example",
        "url": "https://example.test/health",
        "method": "GET",
        "expected_status": 200,
        "interval_seconds": 60,
        "timeout_seconds": 5,
    }
    data.update(overrides)
    return data
