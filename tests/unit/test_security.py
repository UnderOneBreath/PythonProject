"""Хеширование паролей и JWT."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.core import security
from app.core.config import Settings
from app.core.security import (
    InvalidTokenError,
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)


@pytest.fixture
def jwt_settings() -> Settings:
    return Settings(  # type: ignore[call-arg]
        _env_file=None, jwt_secret="unit-test-secret-0123456789abcdefghij", jwt_expire_minutes=5
    )


class TestPasswordHashing:
    def test_hash_and_verify(self) -> None:
        hashed = hash_password("correct horse battery staple")
        assert verify_password("correct horse battery staple", hashed)

    def test_hash_format_contains_algorithm_and_iterations(self) -> None:
        algorithm, iterations, salt, digest = hash_password("pw-123456").split("$")
        assert algorithm == "pbkdf2_sha256"
        assert int(iterations) == security.PBKDF2_ITERATIONS == 200_000
        assert salt and digest

    def test_wrong_password_rejected(self) -> None:
        hashed = hash_password("right-password")
        assert not verify_password("wrong-password", hashed)

    def test_same_password_gets_different_salt(self) -> None:
        assert hash_password("same-password") != hash_password("same-password")

    def test_old_iteration_count_still_verifies(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(security, "PBKDF2_ITERATIONS", 1_000)
        old_hash = hash_password("legacy-pass")
        monkeypatch.undo()
        assert "$1000$" in old_hash
        assert verify_password("legacy-pass", old_hash)

    @pytest.mark.parametrize(
        "broken",
        [
            "",
            "garbage",
            "md5$1000$c2FsdA==$ZGlnZXN0",
            "pbkdf2_sha256$notanumber$c2FsdA==$ZGlnZXN0",
            "pbkdf2_sha256$0$c2FsdA==$ZGlnZXN0",
            "pbkdf2_sha256$1000$!!!not-base64!!!$ZGlnZXN0",
            "pbkdf2_sha256$1000$c2FsdA==",
        ],
    )
    def test_corrupted_hash_returns_false(self, broken: str) -> None:
        assert verify_password("anything", broken) is False


class TestTokens:
    def test_roundtrip(self, jwt_settings: Settings) -> None:
        token = create_access_token("42", jwt_settings)
        assert decode_access_token(token, jwt_settings) == "42"

    def test_token_has_expiry(self, jwt_settings: Settings) -> None:
        token = create_access_token("1", jwt_settings)
        payload = jwt.decode(token, options={"verify_signature": False})
        assert payload["exp"] - payload["iat"] == 5 * 60

    def test_expired_token_rejected(self, jwt_settings: Settings) -> None:
        past = datetime.now(UTC) - timedelta(hours=1)
        token = jwt.encode(
            {"sub": "1", "iat": past, "exp": past + timedelta(minutes=1)},
            jwt_settings.jwt_secret,
            algorithm=jwt_settings.jwt_algorithm,
        )
        with pytest.raises(InvalidTokenError):
            decode_access_token(token, jwt_settings)

    def test_tampered_token_rejected(self, jwt_settings: Settings) -> None:
        token = create_access_token("1", jwt_settings)
        header, payload, signature = token.split(".")
        tampered_sig = ("A" if signature[0] != "A" else "B") + signature[1:]
        with pytest.raises(InvalidTokenError):
            decode_access_token(f"{header}.{payload}.{tampered_sig}", jwt_settings)

    def test_token_signed_with_other_secret_rejected(self, jwt_settings: Settings) -> None:
        other = jwt_settings.model_copy(
            update={"jwt_secret": "another-secret-0123456789abcdefghijk"}
        )
        token = create_access_token("1", other)
        with pytest.raises(InvalidTokenError):
            decode_access_token(token, jwt_settings)

    def test_garbage_token_rejected(self, jwt_settings: Settings) -> None:
        with pytest.raises(InvalidTokenError):
            decode_access_token("not.a.jwt", jwt_settings)

    def test_token_without_sub_rejected(self, jwt_settings: Settings) -> None:
        token = jwt.encode(
            {"exp": datetime.now(UTC) + timedelta(minutes=5)},
            jwt_settings.jwt_secret,
            algorithm=jwt_settings.jwt_algorithm,
        )
        with pytest.raises(InvalidTokenError):
            decode_access_token(token, jwt_settings)

    def test_token_with_empty_sub_rejected(self, jwt_settings: Settings) -> None:
        token = jwt.encode(
            {"sub": "", "exp": datetime.now(UTC) + timedelta(minutes=5)},
            jwt_settings.jwt_secret,
            algorithm=jwt_settings.jwt_algorithm,
        )
        with pytest.raises(InvalidTokenError):
            decode_access_token(token, jwt_settings)
