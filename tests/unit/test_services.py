"""Сервисный слой без HTTP: регистрация (в т.ч. гонка), доменные ошибки."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.services import auth_service
from app.services.errors import DomainError, EmailAlreadyExists, InvalidCredentials


@pytest.fixture(autouse=True)
def _fast(fast_hashing: None) -> None:
    """PBKDF2 с малым числом итераций — тесты сервиса не про стойкость хеша."""


def test_register_and_authenticate(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        user = auth_service.register(session, " User@Example.com ", "password-123")
        assert user.email == "user@example.com"
        assert auth_service.authenticate(session, "USER@example.com", "password-123").id == user.id
        with pytest.raises(InvalidCredentials):
            auth_service.authenticate(session, "user@example.com", "nope-nope")
        with pytest.raises(InvalidCredentials):
            auth_service.authenticate(session, "missing@example.com", "password-123")


def test_register_race_condition_maps_integrity_error(
    session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with session_factory() as session:
        auth_service.register(session, "race@example.com", "password-123")

    # Имитируем гонку: проверка «email свободен» прошла, но уникальный индекс сработал.
    monkeypatch.setattr(auth_service.users_repo, "get_by_email", lambda session, email: None)
    with session_factory() as session, pytest.raises(EmailAlreadyExists):
        auth_service.register(session, "race@example.com", "password-123")


def test_domain_error_detail() -> None:
    assert DomainError().detail == "Domain error"
    custom = EmailAlreadyExists("custom message")
    assert custom.detail == "custom message"
    assert str(custom) == "custom message"
    assert EmailAlreadyExists().detail == "Email already registered"
