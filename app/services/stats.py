"""Статистика по мониторам: uptime, среднее/p95 время ответа, публичная статус-страница.

Главное здесь — ``uptime_for_monitors``: uptime для любого числа мониторов считается
ОДНИМ запросом с ``GROUP BY monitor_id`` вместо N отдельных запросов (решение N+1).
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal, cast

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import CheckResult
from app.repositories import monitors as monitors_repo
from app.schemas import MonitorState, MonitorStats, StatusItem, StatusPage

OverallStatus = Literal["operational", "degraded", "outage", "unknown"]

_ROUND_DIGITS = 2


def ensure_utc(dt: datetime) -> datetime:
    """SQLite возвращает «наивные» datetime; считаем их UTC. Aware → приводим к UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def utcnow() -> datetime:
    """Текущее время в UTC (aware)."""
    return datetime.now(UTC)


def _since(hours: int, now: datetime | None) -> datetime:
    return ensure_utc(now or utcnow()) - timedelta(hours=hours)


def percentile(values: Sequence[float], pct: float) -> float | None:
    """Перцентиль методом nearest-rank (как в большинстве систем мониторинга).

    ``percentile([...], 95)`` — наименьшее значение, не меньше которого 95% выборки.
    Пустая выборка → ``None``.
    """
    if not values:
        return None
    if not 0 < pct <= 100:
        raise ValueError("pct must be in (0, 100]")
    ordered = sorted(values)
    rank = math.ceil(pct / 100 * len(ordered))
    return ordered[max(rank, 1) - 1]


def _round(value: float | None) -> float | None:
    return None if value is None else round(float(value), _ROUND_DIGITS)


def _uptime_percent(up: int, total: int) -> float | None:
    if total <= 0:
        return None
    return round(up * 100.0 / total, _ROUND_DIGITS)


def compute_stats(
    session: Session, monitor_id: int, hours: int = 24, now: datetime | None = None
) -> MonitorStats:
    """Сводка по монитору за последние ``hours`` часов.

    Агрегаты (count / sum / avg) считает БД, p95 — Python по выборке ``response_ms``.
    """
    since = _since(hours, now)
    in_period = (CheckResult.monitor_id == monitor_id, CheckResult.checked_at >= since)

    agg = session.execute(
        select(
            func.count(CheckResult.id),
            func.coalesce(func.sum(case((CheckResult.is_up.is_(True), 1), else_=0)), 0),
            func.avg(CheckResult.response_ms),
        ).where(*in_period)
    ).one()
    total, up, avg_ms = int(agg[0] or 0), int(agg[1] or 0), agg[2]

    samples = [
        float(v)
        for v in session.scalars(
            select(CheckResult.response_ms).where(*in_period, CheckResult.response_ms.is_not(None))
        )
        if v is not None
    ]

    return MonitorStats(
        monitor_id=monitor_id,
        period_hours=hours,
        total_checks=total,
        up_checks=up,
        uptime_percent=_uptime_percent(up, total),
        avg_response_ms=_round(avg_ms),
        p95_response_ms=_round(percentile(samples, 95)),
    )


def uptime_for_monitors(
    session: Session,
    monitor_ids: Collection[int],
    hours: int = 24,
    now: datetime | None = None,
) -> dict[int, float | None]:
    """Uptime (%) для набора мониторов ОДНИМ запросом с GROUP BY.

    Для мониторов без проверок за период значение ``None``.
    """
    ids = list(dict.fromkeys(monitor_ids))
    result: dict[int, float | None] = dict.fromkeys(ids)
    if not ids:
        return result

    stmt = (
        select(
            CheckResult.monitor_id,
            func.count(CheckResult.id),
            func.coalesce(func.sum(case((CheckResult.is_up.is_(True), 1), else_=0)), 0),
        )
        .where(CheckResult.monitor_id.in_(ids), CheckResult.checked_at >= _since(hours, now))
        .group_by(CheckResult.monitor_id)
    )
    for monitor_id, total, up in session.execute(stmt):
        result[int(monitor_id)] = _uptime_percent(int(up or 0), int(total or 0))
    return result


def overall_status(statuses: Iterable[str]) -> OverallStatus:
    """Общий статус системы.

    Нет мониторов или все pending → unknown; все up → operational;
    все down → outage; иначе (есть хотя бы один down) → degraded.
    Pending-мониторы при наличии проверенных не учитываются.
    """
    known = [s for s in statuses if s in ("up", "down")]
    if not known:
        return "unknown"
    if all(s == "up" for s in known):
        return "operational"
    if all(s == "down" for s in known):
        return "outage"
    return "degraded"


def build_status_page(session: Session, hours: int = 24) -> StatusPage:
    """Публичная статус-страница: 2 запроса независимо от числа мониторов."""
    monitors = monitors_repo.list_public_active(session)
    uptimes = uptime_for_monitors(session, [m.id for m in monitors], hours=hours)
    items = [
        StatusItem(
            id=m.id,
            name=m.name,
            status=cast(MonitorState, m.last_status),
            uptime_24h=uptimes.get(m.id),
            last_response_ms=m.last_response_ms,
            last_checked_at=m.last_checked_at,
        )
        for m in monitors
    ]
    return StatusPage(
        overall=overall_status(m.last_status for m in monitors),
        monitors=items,
        generated_at=utcnow(),
    )
