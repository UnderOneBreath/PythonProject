"""Статистика: перцентили, общий статус, uptime одним запросом."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.models import CheckResult, Monitor, User
from app.services.stats import (
    build_status_page,
    compute_stats,
    ensure_utc,
    overall_status,
    percentile,
    uptime_for_monitors,
)


class TestPercentile:
    def test_empty_returns_none(self) -> None:
        assert percentile([], 95) is None

    def test_single_value(self) -> None:
        assert percentile([42.0], 95) == 42.0

    def test_nearest_rank(self) -> None:
        values = [float(v) for v in range(1, 101)]  # 1..100
        assert percentile(values, 95) == 95.0
        assert percentile(values, 50) == 50.0
        assert percentile(values, 100) == 100.0
        assert percentile(values, 1) == 1.0

    def test_unsorted_input(self) -> None:
        assert percentile([5.0, 1.0, 4.0, 2.0, 3.0], 60) == 3.0

    def test_tiny_percentile_returns_minimum(self) -> None:
        assert percentile([3.0, 1.0, 2.0], 0.001) == 1.0

    @pytest.mark.parametrize("pct", [0, -1, 100.5])
    def test_invalid_pct(self, pct: float) -> None:
        with pytest.raises(ValueError):
            percentile([1.0, 2.0], pct)


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([], "unknown"),
        (["pending"], "unknown"),
        (["pending", "pending"], "unknown"),
        (["up"], "operational"),
        (["up", "up", "up"], "operational"),
        (["up", "pending"], "operational"),
        (["down"], "outage"),
        (["down", "down"], "outage"),
        (["down", "pending"], "outage"),
        (["up", "down"], "degraded"),
        (["up", "down", "pending"], "degraded"),
        (["garbage"], "unknown"),
    ],
)
def test_overall_status(statuses: list[str], expected: str) -> None:
    assert overall_status(statuses) == expected


def test_overall_status_accepts_generator() -> None:
    assert overall_status(s for s in ("up", "down")) == "degraded"


class TestEnsureUtc:
    def test_naive_treated_as_utc(self) -> None:
        naive = datetime(2026, 1, 1, 12, 0, 0)
        result = ensure_utc(naive)
        assert result.tzinfo is UTC
        assert result.hour == 12

    def test_aware_converted_to_utc(self) -> None:
        moscow = timezone(timedelta(hours=3))
        result = ensure_utc(datetime(2026, 1, 1, 15, 0, tzinfo=moscow))
        assert result.utcoffset() == timedelta(0)
        assert result.hour == 12

    def test_utc_unchanged(self) -> None:
        dt = datetime(2026, 1, 1, tzinfo=UTC)
        assert ensure_utc(dt) == dt


# ---------------------------------------------------------------------------
# Работа с БД
# ---------------------------------------------------------------------------
NOW = datetime.now(UTC)


def _add_monitor(session: Session, owner: User, name: str, **fields: object) -> Monitor:
    monitor = Monitor(owner_id=owner.id, name=name, url=f"https://{name}.test/", **fields)
    session.add(monitor)
    session.flush()
    return monitor


def _add_check(
    session: Session, monitor: Monitor, is_up: bool, ms: float | None, age: timedelta
) -> None:
    session.add(
        CheckResult(
            monitor_id=monitor.id,
            checked_at=NOW - age,
            is_up=is_up,
            status_code=200 if is_up else 500,
            response_ms=ms,
        )
    )


def test_compute_stats(session_factory: sessionmaker[Session], owner: User) -> None:
    with session_factory() as session:
        m = _add_monitor(session, owner, "api")
        for i in range(1, 21):  # 20 проверок, 1 из 4 — down
            _add_check(session, m, is_up=i % 4 != 0, ms=float(i * 10), age=timedelta(minutes=i))
        _add_check(session, m, is_up=False, ms=None, age=timedelta(minutes=30))  # без времени
        _add_check(session, m, is_up=True, ms=9999.0, age=timedelta(hours=30))  # вне периода
        session.commit()

        stats = compute_stats(session, m.id, hours=24)

    assert stats.monitor_id == m.id
    assert stats.period_hours == 24
    assert stats.total_checks == 21
    assert stats.up_checks == 15
    assert stats.uptime_percent == round(15 * 100 / 21, 2)
    assert stats.avg_response_ms == 105.0  # среднее 10..200, NULL не учитывается
    assert stats.p95_response_ms == 190.0


def test_compute_stats_without_checks(session_factory: sessionmaker[Session], owner: User) -> None:
    with session_factory() as session:
        m = _add_monitor(session, owner, "empty")
        session.commit()
        stats = compute_stats(session, m.id)
    assert stats.total_checks == 0
    assert stats.up_checks == 0
    assert stats.uptime_percent is None
    assert stats.avg_response_ms is None
    assert stats.p95_response_ms is None


def test_compute_stats_longer_period_includes_old_checks(
    session_factory: sessionmaker[Session], owner: User
) -> None:
    with session_factory() as session:
        m = _add_monitor(session, owner, "old")
        _add_check(session, m, True, 10.0, timedelta(hours=1))
        _add_check(session, m, False, 20.0, timedelta(hours=48))
        session.commit()
        assert compute_stats(session, m.id, hours=24).total_checks == 1
        assert compute_stats(session, m.id, hours=72).total_checks == 2


def test_uptime_for_monitors(session_factory: sessionmaker[Session], owner: User) -> None:
    with session_factory() as session:
        a = _add_monitor(session, owner, "a")
        b = _add_monitor(session, owner, "b")
        c = _add_monitor(session, owner, "c")  # без проверок
        for i in range(4):
            _add_check(session, a, True, 10.0, timedelta(minutes=i))
        _add_check(session, b, True, 10.0, timedelta(minutes=1))
        _add_check(session, b, False, None, timedelta(minutes=2))
        _add_check(session, b, False, None, timedelta(minutes=3))
        session.commit()

        result = uptime_for_monitors(session, [a.id, b.id, c.id, a.id])

    assert result == {a.id: 100.0, b.id: 33.33, c.id: None}


def test_uptime_for_no_monitors(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        assert uptime_for_monitors(session, []) == {}


def test_build_status_page(session_factory: sessionmaker[Session], owner: User) -> None:
    with session_factory() as session:
        up = _add_monitor(session, owner, "b-up", last_status="up", last_response_ms=12.5)
        _add_monitor(session, owner, "a-down", last_status="down")
        _add_monitor(session, owner, "private", is_public=False, last_status="down")
        _add_monitor(session, owner, "paused", is_active=False, last_status="down")
        _add_check(session, up, True, 12.5, timedelta(minutes=1))
        session.commit()

        page = build_status_page(session)

    assert [m.name for m in page.monitors] == ["a-down", "b-up"]  # сортировка по имени
    assert page.overall == "degraded"
    by_name = {m.name: m for m in page.monitors}
    assert by_name["b-up"].uptime_24h == 100.0
    assert by_name["b-up"].last_response_ms == 12.5
    assert by_name["a-down"].uptime_24h is None
    assert page.generated_at.tzinfo is not None
