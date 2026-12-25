"""Регистрация и аутентификация пользователей."""

from __future__ import annotations

from functools import lru_cache

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security import create_access_token, hash_password, verify_password
from app.models import User
from app.repositories import users as users_repo
from app.services.errors import EmailAlreadyExists, InvalidCredentials

__all__ = [
    "EmailAlreadyExists",
    "InvalidCredentials",
    "authenticate",
    "issue_token",
    "normalize_email",
    "register",
]


# Хеш «пустышка» для выравнивания времени ответа, когда пользователь не найден:
# иначе по скорости ответа можно перебором узнать, какие email зарегистрированы.
@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return hash_password("pulsewatch-timing-equalizer")


def normalize_email(email: str) -> str:
    """Email сравнивается без учёта регистра и пробелов по краям."""
    return email.strip().lower()


def register(session: Session, email: str, password: str) -> User:
    """Создать пользователя.

    Raises:
        EmailAlreadyExists: email уже занят (в т.ч. при гонке двух запросов).
    """
    email = normalize_email(email)
    if users_repo.get_by_email(session, email) is not None:
        raise EmailAlreadyExists()
    try:
        user = users_repo.create(session, email=email, password_hash=hash_password(password))
        session.commit()
    except IntegrityError as exc:  # уникальный индекс сработал при конкурентной регистрации
        session.rollback()
        raise EmailAlreadyExists() from exc
    session.refresh(user)
    return user


def authenticate(session: Session, email: str, password: str) -> User:
    """Проверить email и пароль.

    Raises:
        InvalidCredentials: пользователь не найден или пароль неверен.
    """
    user = users_repo.get_by_email(session, normalize_email(email))
    if user is None:
        verify_password(password, _dummy_hash())
        raise InvalidCredentials()
    if not verify_password(password, user.password_hash):
        raise InvalidCredentials()
    return user


def issue_token(user: User, settings: Settings) -> str:
    """Выпустить JWT для пользователя (``sub`` = id пользователя)."""
    return create_access_token(str(user.id), settings)
