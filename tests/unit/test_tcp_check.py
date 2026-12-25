"""TCP-проверка в checker и её интеграция с планировщиком."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.models import CheckResult, Incident, Monitor, User
from app.services import checker
from app.services.checker import CheckTarget, check_target
from app.services.scheduler import Scheduler, target_from_monitor
from tests.tcp_helpers import closed_port, listening_port


def _never_called(request: httpx.Request) -> httpx.Response:  # pragma: no cover
    raise AssertionError("TCP-проверка не должна делать HTTP-запросов")


@pytest.fixture
def http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(_never_called))


async def test_tcp_open_port_is_up(http_client: httpx.AsyncClient) -> None:
    with listening_port() as port:
        out = await check_target(
            http_client, CheckTarget(url=f"127.0.0.1:{port}", check_type="tcp", timeout_seconds=2)
        )
    assert out.is_up is True
    assert out.status_code is None
    assert out.error is None
    assert out.response_ms is not None and out.response_ms >= 0


async def test_tcp_closed_port_is_down(http_client: httpx.AsyncClient) -> None:
    port = closed_port()
    out = await check_target(
        http_client,
        CheckTarget(url=f"127.0.0.1:{port}", check_type="tcp", timeout_seconds=0.5),
        retry_attempts=0,
    )
    assert out.is_up is False
    assert out.response_ms is None
    # Linux: «connection refused»; Windows повторяет SYN и упирается в таймаут
    assert out.error is not None and out.error.startswith("TCP connect")


async def test_tcp_invalid_target_not_retried(http_client: httpx.AsyncClient) -> None:
    out = await check_target(http_client, CheckTarget(url="no-port-here", check_type="tcp"))
    assert out.is_up is False
    assert out.error is not None and out.error.startswith("Invalid target")


async def test_tcp_retries_with_backoff(
    monkeypatch: pytest.MonkeyPatch, http_client: httpx.AsyncClient
) -> None:
    calls: list[tuple[str, int]] = []
    sleeps: list[float] = []

    async def fake_open(host: str, port: int) -> Any:
        calls.append((host, port))
        raise ConnectionRefusedError("refused")

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(checker.asyncio, "open_connection", fake_open)
    monkeypatch.setattr(checker.asyncio, "sleep", fake_sleep)
    out = await check_target(
        http_client,
        CheckTarget(url="10.0.0.1:22", check_type="tcp"),
        retry_attempts=2,
        backoff_seconds=0.5,
    )
    assert calls == [("10.0.0.1", 22)] * 3
    assert sleeps == [0.5, 1.0]
    assert out.error == "TCP connection failed: ConnectionRefusedError: refused after 3 attempts"


async def test_tcp_timeout_message(
    monkeypatch: pytest.MonkeyPatch, http_client: httpx.AsyncClient
) -> None:
    async def hang(host: str, port: int) -> Any:
        await asyncio.sleep(10)

    monkeypatch.setattr(checker.asyncio, "open_connection", hang)
    out = await check_target(
        http_client,
        CheckTarget(url="10.0.0.1:22", check_type="tcp", timeout_seconds=0.05),
        retry_attempts=0,
    )
    assert out.error == "TCP connect timeout after 0.05s"


async def test_tcp_unexpected_error_never_raises(
    monkeypatch: pytest.MonkeyPatch, http_client: httpx.AsyncClient
) -> None:
    async def boom(host: str, port: int) -> Any:
        raise RuntimeError("kaboom")

    monkeypatch.setattr(checker.asyncio, "open_connection", boom)
    out = await check_target(http_client, CheckTarget(url="10.0.0.1:22", check_type="tcp"))
    assert out.is_up is False
    assert out.error is not None and "kaboom" in out.error


async def test_tcp_cancel_propagates(
    monkeypatch: pytest.MonkeyPatch, http_client: httpx.AsyncClient
) -> None:
    async def cancelled(host: str, port: int) -> Any:
        raise asyncio.CancelledError

    monkeypatch.setattr(checker.asyncio, "open_connection", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await check_target(http_client, CheckTarget(url="10.0.0.1:22", check_type="tcp"))


def test_target_from_monitor_carries_check_type() -> None:
    m = Monitor(
        name="vps",
        check_type="tcp",
        url="1.2.3.4:22",
        method="GET",
        expected_status=200,
        keyword=None,
        timeout_seconds=3.0,
    )
    assert target_from_monitor(m).check_type == "tcp"


async def test_scheduler_runs_tcp_monitors(
    settings: Settings, session_factory: sessionmaker[Session], owner: User
) -> None:
    down_port = closed_port()
    with listening_port() as up_port:
        with session_factory() as s:
            s.add_all(
                [
                    Monitor(
                        owner_id=owner.id,
                        name="vps-ssh",
                        check_type="tcp",
                        url=f"127.0.0.1:{up_port}",
                        timeout_seconds=2,
                    ),
                    Monitor(
                        owner_id=owner.id,
                        name="vps-dead",
                        check_type="tcp",
                        url=f"127.0.0.1:{down_port}",
                        timeout_seconds=0.3,
                    ),
                ]
            )
            s.commit()
        fast = settings.model_copy(update={"retry_attempts": 0})
        sched = Scheduler(
            session_factory,
            fast,
            client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_never_called)),
        )
        assert await sched.run_once() == 2
        await sched.stop()

    with session_factory() as s:
        state = {m.name: m.last_status for m in s.scalars(select(Monitor))}
        assert state == {"vps-ssh": "up", "vps-dead": "down"}
        assert len(s.scalars(select(CheckResult)).all()) == 2
        incidents = s.scalars(select(Incident)).all()
        assert len(incidents) == 1 and incidents[0].cause is not None
        assert incidents[0].cause.startswith("TCP connect")


def test_init_db_adds_check_type_to_old_database(tmp_path: Any) -> None:
    """База от предыдущей версии (без check_type) поднимается без потери данных."""
    from sqlalchemy import inspect, text

    from app.db.session import init_db, make_engine

    eng = make_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE monitors (id INTEGER PRIMARY KEY, name VARCHAR(100))"))
        conn.execute(text("INSERT INTO monitors (id, name) VALUES (1, 'legacy')"))
    init_db(bind=eng)
    init_db(bind=eng)  # идемпотентно
    cols = {c["name"] for c in inspect(eng).get_columns("monitors")}
    assert "check_type" in cols
    with eng.connect() as conn:
        assert conn.execute(text("SELECT check_type FROM monitors")).scalar_one() == "http"
    eng.dispose()
