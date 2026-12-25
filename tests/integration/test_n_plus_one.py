"""Проверка отсутствия проблемы N+1 на публичной статус-странице.

Считаем реальные SQL-запросы (событие ``before_cursor_execute`` на engine приложения):
число запросов на ``GET /api/status`` не должно зависеть от числа мониторов.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from app.models import CheckResult, Monitor, User


@contextmanager
def count_queries(app: FastAPI) -> Iterator[list[str]]:
    statements: list[str] = []

    def before_cursor_execute(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        statements.append(statement)

    engine = app.state.engine
    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)


def _seed(sf: sessionmaker[Session], owner_id: int, count: int, start: int) -> None:
    now = datetime.now(UTC)
    with sf() as session:
        for i in range(start, start + count):
            monitor = Monitor(
                owner_id=owner_id,
                name=f"monitor-{i:03d}",
                url=f"https://m{i}.test/",
                last_status="up" if i % 3 else "down",
                last_checked_at=now,
                last_response_ms=float(i),
            )
            session.add(monitor)
            session.flush()
            for k in range(3):
                session.add(
                    CheckResult(
                        monitor_id=monitor.id,
                        checked_at=now - timedelta(minutes=k + 1),
                        is_up=k != 0,
                        response_ms=10.0 * (k + 1),
                    )
                )
        session.commit()


def _status_queries(app: FastAPI, client: TestClient) -> tuple[list[str], dict[str, Any]]:
    with count_queries(app) as statements:
        resp = client.get("/api/status")
    assert resp.status_code == 200
    return list(statements), resp.json()


def test_status_page_query_count_is_constant(
    app: FastAPI, client: TestClient, app_session_factory: sessionmaker[Session]
) -> None:
    with app_session_factory() as session:
        user = User(email="np1@example.com", password_hash="x")
        session.add(user)
        session.commit()
        owner_id = user.id

    _seed(app_session_factory, owner_id, count=1, start=0)
    one_queries, one_body = _status_queries(app, client)
    assert len(one_body["monitors"]) == 1

    _seed(app_session_factory, owner_id, count=19, start=1)
    many_queries, many_body = _status_queries(app, client)
    assert len(many_body["monitors"]) == 20
    assert all(m["uptime_24h"] is not None for m in many_body["monitors"])

    assert len(one_queries) == len(many_queries), (one_queries, many_queries)
    # список мониторов + один сгруппированный запрос uptime
    assert len(many_queries) <= 3
    assert sum("GROUP BY" in q.upper() for q in many_queries) == 1


def test_monitor_list_query_count_is_constant(
    app: FastAPI,
    client: TestClient,
    auth_headers: dict[str, str],
    app_session_factory: sessionmaker[Session],
) -> None:
    with app_session_factory() as session:
        owner = session.query(User).filter_by(email="alice@example.com").one()
        owner_id = owner.id

    _seed(app_session_factory, owner_id, count=1, start=0)
    with count_queries(app) as one:
        assert len(client.get("/api/monitors", headers=auth_headers).json()) == 1
    one_count = len(one)

    _seed(app_session_factory, owner_id, count=19, start=1)
    with count_queries(app) as many:
        assert len(client.get("/api/monitors", headers=auth_headers).json()) == 20
    assert len(many) == one_count
