"""FastAPI-зависимости: настройки, сессия БД, HTTP-клиент, текущий пользователь.

Настройки и фабрика сессий берутся из ``request.app.state`` (их кладёт ``create_app``),
поэтому каждое приложение (и каждый тест) работает со своей БД.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Annotated

import httpx
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security import InvalidTokenError, decode_access_token
from app.models import User
from app.repositories import users as users_repo

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")


def get_settings_dep(request: Request) -> Settings:
    """Настройки конкретного экземпляра приложения."""
    settings: Settings = request.app.state.settings
    return settings


def get_session(request: Request) -> Iterator[Session]:
    """Одна сессия SQLAlchemy на запрос; закрывается (с откатом незавершённого) в конце."""
    session: Session = request.app.state.session_factory()
    try:
        yield session
    finally:
        session.close()


async def get_http_client(
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP-клиент для ручной проверки (в тестах подменяется на MockTransport)."""
    async with httpx.AsyncClient(
        timeout=settings.default_timeout_seconds,
        follow_redirects=True,
        headers={"User-Agent": f"{settings.app_name}/check-now"},
    ) as client:
        yield client


SettingsDep = Annotated[Settings, Depends(get_settings_dep)]
SessionDep = Annotated[Session, Depends(get_session)]
HttpClientDep = Annotated[httpx.AsyncClient, Depends(get_http_client)]


def _credentials_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_current_user(
    token: Annotated[str, Depends(oauth2_scheme)],
    session: SessionDep,
    settings: SettingsDep,
) -> User:
    """Пользователь из Bearer-токена; иначе 401."""
    try:
        subject = decode_access_token(token, settings)
        user_id = int(subject)
    except (InvalidTokenError, ValueError):
        raise _credentials_error() from None
    user = users_repo.get_by_id(session, user_id)
    if user is None:
        raise _credentials_error()
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
