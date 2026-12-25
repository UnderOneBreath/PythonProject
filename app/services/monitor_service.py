"""Бизнес-логика мониторов текущего пользователя.

Любое обращение к чужому или несуществующему монитору даёт ``MonitorNotFound``
(→ 404, а не 403: не раскрываем факт существования чужих объектов).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.targets import normalize_target
from app.models import CheckResult, Incident, Monitor, User
from app.repositories import monitors as monitors_repo
from app.schemas import MonitorCreate, MonitorStats, MonitorUpdate
from app.services import stats
from app.services.errors import InvalidMonitorTarget, MonitorNotFound
from app.services.scheduler import perform_check

__all__ = [
    "MonitorNotFound",
    "check_now",
    "create_monitor",
    "delete_monitor",
    "get_monitor",
    "get_stats",
    "list_checks",
    "list_incidents",
    "list_monitors",
    "update_monitor",
]

# Поля, которые PATCH может явно обнулить (null). Остальные NOT NULL — null игнорируем.
_NULLABLE_FIELDS = frozenset({"keyword"})


def _normalize_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Привести значения из схем к типам колонок ORM (HttpUrl → str, пустой keyword → None)."""
    if "url" in data and data["url"] is not None:
        data["url"] = str(data["url"])
    if "keyword" in data and isinstance(data["keyword"], str) and not data["keyword"].strip():
        data["keyword"] = None
    return data


def list_monitors(session: Session, user: User) -> Sequence[Monitor]:
    """Мониторы пользователя."""
    return monitors_repo.list_for_owner(session, user.id)


def get_monitor(session: Session, user: User, monitor_id: int) -> Monitor:
    """Монитор пользователя или ``MonitorNotFound``."""
    monitor = monitors_repo.get_for_owner(session, monitor_id, user.id)
    if monitor is None:
        raise MonitorNotFound()
    return monitor


def create_monitor(session: Session, user: User, payload: MonitorCreate) -> Monitor:
    """Создать монитор; первая проверка выполнится планировщиком на ближайшем тике."""
    fields = _normalize_fields(payload.model_dump())
    monitor = monitors_repo.create(session, user.id, fields)
    session.commit()
    session.refresh(monitor)
    return monitor


def update_monitor(
    session: Session, user: User, monitor_id: int, payload: MonitorUpdate
) -> Monitor:
    """Частичное обновление: меняются только переданные поля."""
    monitor = get_monitor(session, user, monitor_id)
    raw = _normalize_fields(payload.model_dump(exclude_unset=True))
    fields = {k: v for k, v in raw.items() if v is not None or k in _NULLABLE_FIELDS}
    if "url" in fields or "check_type" in fields:
        # Тип и адрес проверяются вместе: смена http→tcp без нового адреса тоже валидируется
        check_type = fields.get("check_type", monitor.check_type)
        try:
            fields["url"] = normalize_target(check_type, fields.get("url", monitor.url))
        except ValueError as exc:
            raise InvalidMonitorTarget(str(exc)) from exc
    if fields:
        monitors_repo.update(session, monitor, fields)
        session.commit()
        session.refresh(monitor)
    return monitor


def delete_monitor(session: Session, user: User, monitor_id: int) -> None:
    """Удалить монитор вместе с историей проверок и инцидентами."""
    monitor = get_monitor(session, user, monitor_id)
    monitors_repo.delete(session, monitor)
    session.commit()


async def check_now(
    session: Session,
    user: User,
    monitor_id: int,
    client: httpx.AsyncClient,
    settings: Settings,
) -> CheckResult:
    """Немедленная проверка монитора вне расписания (та же логика, что у планировщика).

    ``perform_check`` сам сохраняет результат и делает commit.
    """
    monitor = get_monitor(session, user, monitor_id)
    return await perform_check(session, monitor, client, settings)


def list_checks(session: Session, user: User, monitor_id: int, limit: int) -> Sequence[CheckResult]:
    """История проверок, новые первыми."""
    monitor = get_monitor(session, user, monitor_id)
    return monitors_repo.list_checks(session, monitor.id, limit)


def list_incidents(
    session: Session, user: User, monitor_id: int, limit: int = 100
) -> Sequence[Incident]:
    """Инциденты монитора, новые первыми."""
    monitor = get_monitor(session, user, monitor_id)
    return monitors_repo.list_incidents(session, monitor.id, limit)


def get_stats(session: Session, user: User, monitor_id: int, hours: int) -> MonitorStats:
    """Статистика монитора за период."""
    monitor = get_monitor(session, user, monitor_id)
    return stats.compute_stats(session, monitor.id, hours=hours)
