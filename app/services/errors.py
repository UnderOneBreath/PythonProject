"""Доменные исключения сервисного слоя.

Сервисы ничего не знают об HTTP: они бросают эти исключения, а слой API
(обработчики в ``app.main``) переводит их в коды ответа.
"""

from __future__ import annotations


class DomainError(Exception):
    """Базовый класс бизнес-ошибок."""

    detail: str = "Domain error"

    def __init__(self, detail: str | None = None) -> None:
        super().__init__(detail or self.detail)
        if detail is not None:
            self.detail = detail


class EmailAlreadyExists(DomainError):
    """Пользователь с таким email уже зарегистрирован (→ 409)."""

    detail = "Email already registered"


class InvalidCredentials(DomainError):
    """Неверный email или пароль (→ 401)."""

    detail = "Incorrect email or password"


class InvalidMonitorTarget(DomainError):
    """Адрес не подходит под тип проверки, например URL для TCP (→ 422)."""

    detail = "Invalid monitor target"


class MonitorNotFound(DomainError):
    """Монитор не существует или принадлежит другому пользователю (→ 404)."""

    detail = "Monitor not found"
