"""Безопасность: хеширование паролей (PBKDF2-SHA256) и JWT-токены доступа.

Пароли хранятся в формате ``pbkdf2_sha256$<итерации>$<соль b64>$<хеш b64>`` —
число итераций зашито в саму строку, поэтому его можно повышать со временем,
не ломая проверку старых хешей.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta

import jwt

from app.core.config import Settings

PBKDF2_ALGORITHM = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 200_000
SALT_BYTES = 16


class InvalidTokenError(Exception):
    """Токен повреждён, просрочен или подписан чужим ключом."""


def _b64encode(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=True)


def _pbkdf2(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def hash_password(password: str) -> str:
    """Вернуть строку-хеш пароля со случайной солью."""
    salt = secrets.token_bytes(SALT_BYTES)
    digest = _pbkdf2(password, salt, PBKDF2_ITERATIONS)
    return f"{PBKDF2_ALGORITHM}${PBKDF2_ITERATIONS}${_b64encode(salt)}${_b64encode(digest)}"


def verify_password(password: str, password_hash: str) -> bool:
    """Проверить пароль за постоянное время. Повреждённый хеш → ``False``."""
    try:
        algorithm, iterations_str, salt_b64, digest_b64 = password_hash.split("$")
        if algorithm != PBKDF2_ALGORITHM:
            return False
        iterations = int(iterations_str)
        salt = _b64decode(salt_b64)
        expected = _b64decode(digest_b64)
    except (ValueError, TypeError):
        return False
    if iterations <= 0:
        return False
    actual = _pbkdf2(password, salt, iterations)
    return hmac.compare_digest(actual, expected)


def create_access_token(subject: str, settings: Settings) -> str:
    """Выпустить JWT с полями ``sub``, ``iat``, ``exp``."""
    now = datetime.now(UTC)
    payload = {
        "sub": subject,
        "iat": now,
        "exp": now + timedelta(minutes=settings.jwt_expire_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str, settings: Settings) -> str:
    """Проверить подпись и срок действия токена, вернуть ``sub``.

    Raises:
        InvalidTokenError: если токен невалиден по любой причине.
    """
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "exp"]},
        )
    except jwt.PyJWTError as exc:
        raise InvalidTokenError(str(exc)) from exc
    subject = payload.get("sub")
    if not isinstance(subject, str) or not subject:
        raise InvalidTokenError("token subject is missing")
    return subject
