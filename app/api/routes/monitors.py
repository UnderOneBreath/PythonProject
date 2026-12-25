"""CRUD мониторов текущего пользователя, ручная проверка, история, статистика."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any

from fastapi import APIRouter, Query, Response, status

from app.api.deps import CurrentUser, HttpClientDep, SessionDep, SettingsDep
from app.models import CheckResult, Incident, Monitor
from app.schemas import (
    CheckResultOut,
    IncidentOut,
    MonitorCreate,
    MonitorOut,
    MonitorStats,
    MonitorUpdate,
)
from app.services import monitor_service

router = APIRouter(
    prefix="/api/monitors",
    tags=["monitors"],
    responses={401: {"description": "Not authenticated"}},
)

_NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"description": "Monitor not found"}}


@router.get("", response_model=list[MonitorOut])
def list_monitors(user: CurrentUser, session: SessionDep) -> Sequence[Monitor]:
    """Все мониторы текущего пользователя."""
    return monitor_service.list_monitors(session, user)


@router.post("", response_model=MonitorOut, status_code=status.HTTP_201_CREATED)
def create_monitor(payload: MonitorCreate, user: CurrentUser, session: SessionDep) -> Monitor:
    """Создать монитор."""
    return monitor_service.create_monitor(session, user, payload)


@router.get("/{monitor_id}", response_model=MonitorOut, responses=_NOT_FOUND)
def get_monitor(monitor_id: int, user: CurrentUser, session: SessionDep) -> Monitor:
    """Один монитор."""
    return monitor_service.get_monitor(session, user, monitor_id)


@router.patch("/{monitor_id}", response_model=MonitorOut, responses=_NOT_FOUND)
def update_monitor(
    monitor_id: int, payload: MonitorUpdate, user: CurrentUser, session: SessionDep
) -> Monitor:
    """Частичное обновление монитора."""
    return monitor_service.update_monitor(session, user, monitor_id, payload)


@router.delete(
    "/{monitor_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=_NOT_FOUND,
)
def delete_monitor(monitor_id: int, user: CurrentUser, session: SessionDep) -> Response:
    """Удалить монитор вместе с историей."""
    monitor_service.delete_monitor(session, user, monitor_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{monitor_id}/check-now", response_model=CheckResultOut, responses=_NOT_FOUND)
async def check_now(
    monitor_id: int,
    user: CurrentUser,
    session: SessionDep,
    client: HttpClientDep,
    settings: SettingsDep,
) -> CheckResult:
    """Выполнить проверку немедленно и вернуть её результат."""
    return await monitor_service.check_now(session, user, monitor_id, client, settings)


@router.get("/{monitor_id}/checks", response_model=list[CheckResultOut], responses=_NOT_FOUND)
def list_checks(
    monitor_id: int,
    user: CurrentUser,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> Sequence[CheckResult]:
    """История проверок, новые первыми."""
    return monitor_service.list_checks(session, user, monitor_id, limit)


@router.get("/{monitor_id}/stats", response_model=MonitorStats, responses=_NOT_FOUND)
def get_stats(
    monitor_id: int,
    user: CurrentUser,
    session: SessionDep,
    hours: Annotated[int, Query(ge=1, le=720)] = 24,
) -> MonitorStats:
    """Uptime, среднее и p95 время ответа за последние ``hours`` часов."""
    return monitor_service.get_stats(session, user, monitor_id, hours)


@router.get("/{monitor_id}/incidents", response_model=list[IncidentOut], responses=_NOT_FOUND)
def list_incidents(
    monitor_id: int,
    user: CurrentUser,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> Sequence[Incident]:
    """Инциденты (периоды недоступности), новые первыми."""
    return monitor_service.list_incidents(session, user, monitor_id, limit)
