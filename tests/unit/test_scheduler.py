"""Планировщик: «созревание» мониторов, тик, инциденты, очистка истории."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.metrics import metrics
from app.db.session import init_db, make_engine
from app.models import CheckResult, Incident, Monitor, User
from app.services import scheduler as scheduler_module
from app.services.scheduler import Scheduler, as_utc, default_client_factory, is_due, perform_check
from tests.conftest import Handler, MockHTTP

MockFactory = Callable[[Handler], MockHTTP]
SF = sessionmaker[Session]


# ---------------------------------------------------------------------------
# is_due
# ---------------------------------------------------------------------------
NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)


def _monitor(**fields: Any) -> Monitor:
    params: dict[str, Any] = {"is_active": True, "interval_seconds": 60, "last_checked_at": None}
    params.update(fields)
    return Monitor(**params)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, True),  # ни разу не проверялся
        ({"is_active": False}, False),
        ({"is_active": False, "last_checked_at": NOW - timedelta(days=1)}, False),
        ({"last_checked_at": NOW - timedelta(seconds=30)}, False),
        ({"last_checked_at": NOW - timedelta(seconds=60)}, True),  # ровно интервал
        ({"last_checked_at": NOW - timedelta(seconds=61)}, True),
        ({"last_checked_at": NOW - timedelta(seconds=59.9)}, False),
        # «наивное» время из SQLite считается UTC
        ({"last_checked_at": (NOW - timedelta(seconds=120)).replace(tzinfo=None)}, True),
        ({"last_checked_at": (NOW - timedelta(seconds=10)).replace(tzinfo=None)}, False),
        ({"interval_seconds": 3600, "last_checked_at": NOW - timedelta(minutes=59)}, False),
    ],
)
def test_is_due(fields: dict[str, Any], expected: bool) -> None:
    assert is_due(_monitor(**fields), NOW) is expected


def test_as_utc() -> None:
    assert as_utc(None) is None
    assert as_utc(datetime(2026, 1, 1)) == datetime(2026, 1, 1, tzinfo=UTC)


def test_default_client_factory(settings: Settings) -> None:
    client = default_client_factory(settings)
    try:
        assert client.follow_redirects is True
        assert client.headers["User-Agent"].startswith("PulseWatch/")
    finally:
        asyncio.run(client.aclose())


# ---------------------------------------------------------------------------
# Хелперы
# ---------------------------------------------------------------------------
def _create_monitor(sf: SF, owner: User, name: str = "svc", **fields: Any) -> int:
    with sf() as session:
        monitor = Monitor(owner_id=owner.id, name=name, url=f"https://{name}.test/", **fields)
        session.add(monitor)
        session.commit()
        return monitor.id


def _get_monitor(sf: SF, monitor_id: int) -> Monitor:
    with sf() as session:
        monitor = session.get(Monitor, monitor_id)
        assert monitor is not None
        return monitor


def _checks(sf: SF, monitor_id: int) -> list[CheckResult]:
    with sf() as session:
        stmt = select(CheckResult).where(CheckResult.monitor_id == monitor_id)
        return list(session.scalars(stmt.order_by(CheckResult.id)))


def _incidents(sf: SF, monitor_id: int) -> list[Incident]:
    with sf() as session:
        stmt = select(Incident).where(Incident.monitor_id == monitor_id)
        return list(session.scalars(stmt.order_by(Incident.id)))


def _make_overdue(sf: SF, monitor_id: int) -> None:
    """Сдвинуть время последней проверки в прошлое, чтобы монитор снова «созрел»."""
    with sf() as session:
        monitor = session.get(Monitor, monitor_id)
        assert monitor is not None
        monitor.last_checked_at = datetime.now(UTC) - timedelta(hours=1)
        session.commit()


class Switch:
    """Обработчик MockTransport, ответ которого можно переключать между тиками."""

    def __init__(self, status: int = 200) -> None:
        self.status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(self.status, text="hello")


@pytest.fixture
def switch() -> Switch:
    return Switch()


@pytest.fixture
def mock(mock_transport_factory: MockFactory, switch: Switch) -> MockHTTP:
    return mock_transport_factory(switch)


@pytest.fixture
def scheduler(session_factory: SF, settings: Settings, mock: MockHTTP) -> Scheduler:
    return Scheduler(session_factory, settings, client_factory=mock.client)


# ---------------------------------------------------------------------------
# run_once
# ---------------------------------------------------------------------------
async def test_run_once_persists_results(
    scheduler: Scheduler, session_factory: SF, owner: User, mock: MockHTTP
) -> None:
    ids = [_create_monitor(session_factory, owner, f"svc{i}") for i in range(3)]

    assert await scheduler.run_once() == 3
    await scheduler.stop()

    assert mock.calls == 3
    assert {str(r.url) for r in mock.requests} == {f"https://svc{i}.test/" for i in range(3)}
    for monitor_id in ids:
        checks = _checks(session_factory, monitor_id)
        assert len(checks) == 1
        assert checks[0].is_up is True
        assert checks[0].status_code == 200
        monitor = _get_monitor(session_factory, monitor_id)
        assert monitor.last_status == "up"
        assert monitor.last_checked_at is not None
        assert monitor.last_response_ms is not None
    assert metrics.get_value("pulsewatch_checks_total", {"result": "up"}) == 3
    assert metrics.get_value("pulsewatch_check_duration_seconds") == 3
    assert metrics.get_value("pulsewatch_monitors_down") == 0


async def test_second_run_once_returns_zero_when_not_due(
    scheduler: Scheduler, session_factory: SF, owner: User, mock: MockHTTP
) -> None:
    _create_monitor(session_factory, owner)
    assert await scheduler.run_once() == 1
    assert await scheduler.run_once() == 0
    assert mock.calls == 1


async def test_inactive_monitors_skipped(
    scheduler: Scheduler, session_factory: SF, owner: User, mock: MockHTTP
) -> None:
    active = _create_monitor(session_factory, owner, "active")
    paused = _create_monitor(session_factory, owner, "paused", is_active=False)

    assert await scheduler.run_once() == 1
    assert mock.calls == 1
    assert len(_checks(session_factory, active)) == 1
    assert _checks(session_factory, paused) == []
    assert _get_monitor(session_factory, paused).last_status == "pending"


async def test_no_monitors(scheduler: Scheduler, mock: MockHTTP) -> None:
    assert await scheduler.run_once() == 0
    assert mock.calls == 0


async def test_incident_lifecycle(
    scheduler: Scheduler, session_factory: SF, owner: User, switch: Switch
) -> None:
    monitor_id = _create_monitor(session_factory, owner)

    # pending → up: инцидента нет
    await scheduler.run_once()
    assert _incidents(session_factory, monitor_id) == []

    # up → down: открывается инцидент
    switch.status = 500
    _make_overdue(session_factory, monitor_id)
    assert await scheduler.run_once() == 1
    incidents = _incidents(session_factory, monitor_id)
    assert len(incidents) == 1
    assert incidents[0].resolved_at is None
    assert incidents[0].cause == "Unexpected status 500 (expected 200)"
    assert _get_monitor(session_factory, monitor_id).last_status == "down"
    assert metrics.get_value("pulsewatch_monitors_down") == 1
    assert metrics.get_value("pulsewatch_checks_total", {"result": "down"}) == 1

    # down → down: новый инцидент не создаётся
    _make_overdue(session_factory, monitor_id)
    await scheduler.run_once()
    assert len(_incidents(session_factory, monitor_id)) == 1

    # down → up: инцидент закрывается
    switch.status = 200
    _make_overdue(session_factory, monitor_id)
    await scheduler.run_once()
    incidents = _incidents(session_factory, monitor_id)
    assert len(incidents) == 1
    assert incidents[0].resolved_at is not None
    assert as_utc(incidents[0].resolved_at) >= as_utc(incidents[0].started_at)  # type: ignore[operator]
    assert _get_monitor(session_factory, monitor_id).last_status == "up"
    assert metrics.get_value("pulsewatch_monitors_down") == 0
    assert len(_checks(session_factory, monitor_id)) == 4

    # снова up → down: второй инцидент
    switch.status = 503
    _make_overdue(session_factory, monitor_id)
    await scheduler.run_once()
    incidents = _incidents(session_factory, monitor_id)
    assert len(incidents) == 2
    assert incidents[1].resolved_at is None


async def test_pending_to_down_opens_incident(
    scheduler: Scheduler, session_factory: SF, owner: User, switch: Switch
) -> None:
    switch.status = 404
    monitor_id = _create_monitor(session_factory, owner)
    await scheduler.run_once()
    incidents = _incidents(session_factory, monitor_id)
    assert len(incidents) == 1
    assert incidents[0].resolved_at is None


async def test_pending_to_up_closes_orphan_incident(
    scheduler: Scheduler, session_factory: SF, owner: User
) -> None:
    monitor_id = _create_monitor(session_factory, owner)
    with session_factory() as session:
        session.add(Incident(monitor_id=monitor_id, cause="left over"))
        session.commit()
    await scheduler.run_once()
    incidents = _incidents(session_factory, monitor_id)
    assert len(incidents) == 1
    assert incidents[0].resolved_at is not None


async def test_monitor_deleted_during_check_is_ignored(
    session_factory: SF, settings: Settings, owner: User, mock_transport_factory: MockFactory
) -> None:
    monitor_id = _create_monitor(session_factory, owner)

    def handler(request: httpx.Request) -> httpx.Response:
        with session_factory() as session:  # монитор удаляют, пока идёт HTTP-проверка
            session.delete(session.get(Monitor, monitor_id))
            session.commit()
        return httpx.Response(200)

    mock = mock_transport_factory(handler)
    sched = Scheduler(session_factory, settings, client_factory=mock.client)
    assert await sched.run_once() == 1
    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(CheckResult)) == 0


async def test_concurrency_limited_by_semaphore(
    session_factory: SF, tmp_path: Any, owner: User, mock_transport_factory: MockFactory
) -> None:
    from tests.conftest import make_settings

    settings = make_settings(tmp_path / "pulsewatch-test.db", checker_concurrency=2)
    state = {"active": 0, "peak": 0}

    class SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            await asyncio.sleep(0.01)
            state["active"] -= 1
            return httpx.Response(200)

    for i in range(6):
        _create_monitor(session_factory, owner, f"s{i}")
    sched = Scheduler(
        session_factory,
        settings,
        client_factory=lambda: httpx.AsyncClient(transport=SlowTransport()),
    )
    assert await sched.run_once() == 6
    await sched.stop()
    assert state["peak"] == 2


# ---------------------------------------------------------------------------
# Очистка истории
# ---------------------------------------------------------------------------
async def test_retention_cleanup_deletes_old_rows(
    scheduler: Scheduler, session_factory: SF, owner: User, settings: Settings
) -> None:
    monitor_id = _create_monitor(session_factory, owner, is_active=False)
    now = datetime.now(UTC)
    old = now - timedelta(days=settings.history_retention_days + 5)
    recent = now - timedelta(days=1)
    with session_factory() as session:
        session.add_all(
            [
                CheckResult(monitor_id=monitor_id, checked_at=old, is_up=True),
                CheckResult(monitor_id=monitor_id, checked_at=recent, is_up=True),
                Incident(monitor_id=monitor_id, started_at=old, resolved_at=old),  # удалить
                Incident(monitor_id=monitor_id, started_at=old, resolved_at=None),  # открыт
                Incident(monitor_id=monitor_id, started_at=recent, resolved_at=recent),
            ]
        )
        session.commit()

    assert await scheduler.run_once() == 0  # «пустой» тик тоже делает очистку

    checks = _checks(session_factory, monitor_id)
    assert len(checks) == 1
    assert as_utc(checks[0].checked_at) > now - timedelta(days=2)  # type: ignore[operator]
    incidents = _incidents(session_factory, monitor_id)
    assert len(incidents) == 2
    assert any(i.resolved_at is None for i in incidents)


async def test_cleanup_not_more_often_than_hourly(
    scheduler: Scheduler, session_factory: SF, owner: User, settings: Settings
) -> None:
    monitor_id = _create_monitor(session_factory, owner, is_active=False)
    await scheduler.run_once()  # первая очистка

    old = datetime.now(UTC) - timedelta(days=settings.history_retention_days + 1)
    with session_factory() as session:
        session.add(CheckResult(monitor_id=monitor_id, checked_at=old, is_up=True))
        session.commit()
    await scheduler.run_once()
    assert len(_checks(session_factory, monitor_id)) == 1  # ещё не прошёл час

    scheduler._last_cleanup = -1e9  # «прошёл час»
    await scheduler.run_once()
    assert _checks(session_factory, monitor_id) == []


async def test_cleanup_during_persist(
    scheduler: Scheduler, session_factory: SF, owner: User, settings: Settings
) -> None:
    monitor_id = _create_monitor(session_factory, owner)
    old = datetime.now(UTC) - timedelta(days=settings.history_retention_days + 1)
    with session_factory() as session:
        session.add(CheckResult(monitor_id=monitor_id, checked_at=old, is_up=False))
        session.commit()
    assert await scheduler.run_once() == 1
    checks = _checks(session_factory, monitor_id)
    assert len(checks) == 1  # старая удалена, новая сохранена
    assert checks[0].is_up is True


# ---------------------------------------------------------------------------
# perform_check (используется check-now)
# ---------------------------------------------------------------------------
async def test_perform_check(
    session_factory: SF, settings: Settings, owner: User, mock_transport_factory: MockFactory
) -> None:
    monitor_id = _create_monitor(session_factory, owner)
    mock = mock_transport_factory(lambda req: httpx.Response(500))
    with session_factory() as session:
        monitor = session.get(Monitor, monitor_id)
        assert monitor is not None
        async with mock.client() as client:
            result = await perform_check(session, monitor, client, settings)
        assert result.id is not None
        assert result.is_up is False
        assert result.status_code == 500
        assert monitor.last_status == "down"
    assert len(_incidents(session_factory, monitor_id)) == 1
    assert metrics.get_value("pulsewatch_monitors_down") == 1


# ---------------------------------------------------------------------------
# Фоновый цикл
# ---------------------------------------------------------------------------
async def test_start_and_stop_background_loop(
    session_factory: SF, tmp_path: Any, owner: User, mock: MockHTTP
) -> None:
    from tests.conftest import make_settings

    settings = make_settings(tmp_path / "pulsewatch-test.db", scheduler_tick_seconds=0.05)
    monitor_id = _create_monitor(session_factory, owner)
    sched = Scheduler(session_factory, settings, client_factory=mock.client)

    await sched.start()
    await sched.start()  # идемпотентно
    assert sched.running
    for _ in range(200):
        if _checks(session_factory, monitor_id):
            break
        await asyncio.sleep(0.02)
    await sched.stop()

    assert not sched.running
    assert len(_checks(session_factory, monitor_id)) == 1
    await sched.stop()  # повторная остановка безопасна


async def test_loop_survives_failing_tick(
    session_factory: SF, tmp_path: Any, mock: MockHTTP, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.conftest import make_settings

    settings = make_settings(tmp_path / "pulsewatch-test.db", scheduler_tick_seconds=0.01)
    sched = Scheduler(session_factory, settings, client_factory=mock.client)
    calls = {"n": 0}

    async def failing_run_once() -> int:
        calls["n"] += 1
        raise RuntimeError("database is down")

    monkeypatch.setattr(sched, "run_once", failing_run_once)
    await sched.start()
    for _ in range(200):
        if calls["n"] >= 3:
            break
        await asyncio.sleep(0.01)
    assert sched.running  # ошибки тика не убили цикл
    await sched.stop()
    assert calls["n"] >= 3


async def test_in_memory_sqlite_runs_db_inline(
    mock_transport_factory: MockFactory, settings: Settings
) -> None:
    engine = make_engine("sqlite://")
    init_db(bind=engine)
    sf = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    try:
        with sf() as session:
            user = User(email="mem@example.com", password_hash="x")
            session.add(user)
            session.flush()
            session.add(Monitor(owner_id=user.id, name="m", url="https://m.test/"))
            session.commit()
        mock = mock_transport_factory(lambda req: httpx.Response(200))
        sched = Scheduler(sf, settings, client_factory=mock.client)
        assert await sched.run_once() == 1
        assert sched._inline_db is True
        await sched.stop()
    finally:
        engine.dispose()


def test_scheduler_module_exports() -> None:
    assert set(scheduler_module.__all__) == {
        "Scheduler",
        "default_client_factory",
        "is_due",
        "perform_check",
    }
