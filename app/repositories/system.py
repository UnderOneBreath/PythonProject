"""Служебные запросы к БД (проверка доступности для /health)."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session


def ping(session: Session) -> None:
    """Выполнить ``SELECT 1``; при недоступности БД пробрасывает исключение драйвера."""
    session.execute(text("SELECT 1"))
