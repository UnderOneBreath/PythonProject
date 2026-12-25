"""Подключение к БД: engine, фабрика сессий, создание схемы."""

from collections.abc import Iterator
from typing import Any

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import get_settings


class Base(DeclarativeBase):
    pass


def make_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        engine = create_engine(url, connect_args={"check_same_thread": False})

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()

        return engine
    # PostgreSQL: пул соединений
    return create_engine(url, pool_size=10, max_overflow=20, pool_pre_ping=True)


engine: Engine = make_engine(get_settings().database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


# Лёгкие «миграции» для баз, созданных старыми версиями: (таблица, колонка, DDL-тип).
# create_all не добавляет колонки в существующие таблицы. В production — Alembic.
_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("monitors", "check_type", "VARCHAR(10) NOT NULL DEFAULT 'http'"),
)


def _add_missing_columns(bind: Engine) -> None:
    inspector = inspect(bind)
    with bind.begin() as conn:
        for table, column, ddl in _ADDED_COLUMNS:
            if not inspector.has_table(table):
                continue
            existing = {c["name"] for c in inspector.get_columns(table)}
            if column not in existing:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))


def init_db(bind: Engine | None = None) -> None:
    """Создать таблицы и добавить новые колонки (для учебного проекта вместо Alembic)."""
    from app import models  # noqa: F401  — регистрируем модели в metadata

    target = bind or engine
    Base.metadata.create_all(bind=target)
    _add_missing_columns(target)


def get_session() -> Iterator[Session]:
    """FastAPI-зависимость: одна сессия на запрос."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
