"""Pydantic-схемы (DTO) для API. Отделены от ORM-моделей."""

from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    ValidationInfo,
    field_validator,
)

from app.core.targets import CheckType, normalize_target

HttpMethod = Literal["GET", "HEAD", "POST"]
MonitorState = Literal["up", "down", "pending"]


def _as_utc(value: datetime) -> datetime:
    """SQLite отдаёт «наивные» datetime (фактически UTC) — помечаем их UTC,
    чтобы в JSON всегда был явный часовой пояс (иначе браузер сочтёт время локальным)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


UtcDatetime = Annotated[datetime, AfterValidator(_as_utc)]


# ---------- Auth ----------
class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    email: str
    created_at: UtcDatetime


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


# ---------- Monitors ----------
class MonitorBase(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    # check_type объявлен ДО url: валидатор url читает его из info.data
    check_type: CheckType = "http"
    url: str = Field(
        max_length=2048,
        description="http: полный URL (https://site/health); tcp: host:port (1.2.3.4:22)",
    )
    method: HttpMethod = "GET"
    expected_status: int = Field(default=200, ge=100, le=599)
    keyword: str | None = Field(default=None, max_length=255)
    interval_seconds: int = Field(default=60, ge=10, le=86400)
    timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    is_active: bool = True
    is_public: bool = True

    @field_validator("url")
    @classmethod
    def _validate_target(cls, v: str, info: ValidationInfo) -> str:
        return normalize_target(info.data.get("check_type", "http"), v)


class MonitorCreate(MonitorBase):
    pass


class MonitorUpdate(BaseModel):
    """PATCH: все поля необязательны."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    check_type: CheckType | None = None
    # Без check_type в запросе адрес окончательно проверяет сервис (по типу из БД)
    url: str | None = Field(default=None, max_length=2048)
    method: HttpMethod | None = None
    expected_status: int | None = Field(default=None, ge=100, le=599)
    keyword: str | None = Field(default=None, max_length=255)
    interval_seconds: int | None = Field(default=None, ge=10, le=86400)
    timeout_seconds: float | None = Field(default=None, gt=0, le=60)
    is_active: bool | None = None
    is_public: bool | None = None

    @field_validator("url")
    @classmethod
    def _validate_target(cls, v: str | None, info: ValidationInfo) -> str | None:
        check_type = info.data.get("check_type")
        if v is None or check_type is None:
            return v
        return normalize_target(check_type, v)


class MonitorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    check_type: CheckType
    url: str
    method: str
    expected_status: int
    keyword: str | None
    interval_seconds: int
    timeout_seconds: float
    is_active: bool
    is_public: bool
    last_status: MonitorState
    last_checked_at: UtcDatetime | None
    last_response_ms: float | None
    created_at: UtcDatetime

    @field_validator("url", mode="before")
    @classmethod
    def _url_to_str(cls, v: object) -> str:
        return str(v)


class CheckResultOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    checked_at: UtcDatetime
    is_up: bool
    status_code: int | None
    response_ms: float | None
    error: str | None


class IncidentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    monitor_id: int
    started_at: UtcDatetime
    resolved_at: UtcDatetime | None
    cause: str | None


class MonitorStats(BaseModel):
    monitor_id: int
    period_hours: int
    total_checks: int
    up_checks: int
    uptime_percent: float | None  # None, если проверок не было
    avg_response_ms: float | None
    p95_response_ms: float | None


# ---------- Public status page ----------
class StatusItem(BaseModel):
    id: int
    name: str
    status: MonitorState
    uptime_24h: float | None
    last_response_ms: float | None
    last_checked_at: UtcDatetime | None


class StatusPage(BaseModel):
    overall: Literal["operational", "degraded", "outage", "unknown"]
    monitors: list[StatusItem]
    generated_at: UtcDatetime
