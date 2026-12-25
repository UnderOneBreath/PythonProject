"""Репозиторий мониторов, результатов проверок и инцидентов."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import CheckResult, Incident, Monitor


def list_for_owner(session: Session, owner_id: int) -> Sequence[Monitor]:
    """Все мониторы пользователя в порядке создания."""
    stmt = select(Monitor).where(Monitor.owner_id == owner_id).order_by(Monitor.id)
    return session.scalars(stmt).all()


def get_for_owner(session: Session, monitor_id: int, owner_id: int) -> Monitor | None:
    """Монитор, только если он принадлежит ``owner_id`` (иначе ``None``)."""
    stmt = select(Monitor).where(Monitor.id == monitor_id, Monitor.owner_id == owner_id)
    return session.scalar(stmt)


def create(session: Session, owner_id: int, fields: Mapping[str, Any]) -> Monitor:
    """Создать монитор (flush, без commit)."""
    monitor = Monitor(owner_id=owner_id, **fields)
    session.add(monitor)
    session.flush()
    return monitor


def update(session: Session, monitor: Monitor, fields: Mapping[str, Any]) -> Monitor:
    """Применить изменения полей к монитору (flush, без commit)."""
    for key, value in fields.items():
        setattr(monitor, key, value)
    session.flush()
    return monitor


def delete(session: Session, monitor: Monitor) -> None:
    """Удалить монитор вместе с историей (каскад ORM + ON DELETE CASCADE)."""
    session.delete(monitor)
    session.flush()


def list_public_active(session: Session) -> Sequence[Monitor]:
    """Публичные и активные мониторы всех пользователей — для статус-страницы."""
    stmt = (
        select(Monitor)
        .where(Monitor.is_public.is_(True), Monitor.is_active.is_(True))
        .order_by(Monitor.name, Monitor.id)
    )
    return session.scalars(stmt).all()


def count_down_active(session: Session) -> int:
    """Число активных мониторов в состоянии ``down`` (для gauge-метрики)."""
    stmt = (
        select(func.count())
        .select_from(Monitor)
        .where(Monitor.is_active.is_(True), Monitor.last_status == "down")
    )
    return int(session.scalar(stmt) or 0)


def list_checks(session: Session, monitor_id: int, limit: int) -> Sequence[CheckResult]:
    """Последние ``limit`` проверок монитора, новые первыми."""
    stmt = (
        select(CheckResult)
        .where(CheckResult.monitor_id == monitor_id)
        .order_by(CheckResult.checked_at.desc(), CheckResult.id.desc())
        .limit(limit)
    )
    return session.scalars(stmt).all()


def list_incidents(session: Session, monitor_id: int, limit: int) -> Sequence[Incident]:
    """Инциденты монитора, новые первыми."""
    stmt = (
        select(Incident)
        .where(Incident.monitor_id == monitor_id)
        .order_by(Incident.started_at.desc(), Incident.id.desc())
        .limit(limit)
    )
    return session.scalars(stmt).all()
