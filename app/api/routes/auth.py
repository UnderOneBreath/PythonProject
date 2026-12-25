"""Эндпоинты аутентификации: регистрация, вход (OAuth2 password flow), профиль."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, status
from fastapi.security import OAuth2PasswordRequestForm

from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.models import User
from app.schemas import Token, UserCreate, UserOut
from app.services import auth_service

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post(
    "/register",
    response_model=UserOut,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "Email already registered"}},
)
def register(payload: UserCreate, session: SessionDep) -> User:
    """Регистрация нового пользователя."""
    return auth_service.register(session, payload.email, payload.password)


@router.post(
    "/login",
    response_model=Token,
    responses={401: {"description": "Incorrect email or password"}},
)
def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    session: SessionDep,
    settings: SettingsDep,
) -> Token:
    """Вход: ``username`` — email, ``password`` — пароль. Возвращает JWT."""
    user = auth_service.authenticate(session, form.username, form.password)
    return Token(access_token=auth_service.issue_token(user, settings))


@router.get("/me", response_model=UserOut)
def me(user: CurrentUser) -> User:
    """Профиль текущего пользователя."""
    return user
