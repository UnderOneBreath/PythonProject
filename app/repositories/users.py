"""Репозиторий пользователей: только доступ к данным, без бизнес-правил."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import User


def get_by_id(session: Session, user_id: int) -> User | None:
    """Найти пользователя по первичному ключу."""
    return session.get(User, user_id)


def get_by_email(session: Session, email: str) -> User | None:
    """Найти пользователя по email (email хранится в нижнем регистре)."""
    return session.scalar(select(User).where(User.email == email))


def create(session: Session, email: str, password_hash: str) -> User:
    """Добавить пользователя в сессию и получить его id (flush, без commit)."""
    user = User(email=email, password_hash=password_hash)
    session.add(user)
    session.flush()
    return user
