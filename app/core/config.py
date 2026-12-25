"""Конфигурация приложения (12-factor: всё через переменные окружения / .env)."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="PW_", extra="ignore", env_file_encoding="utf-8"
    )

    app_name: str = "PulseWatch"
    environment: str = "dev"  # dev | test | prod
    debug: bool = False

    # База данных: SQLite локально, PostgreSQL в Docker
    database_url: str = "sqlite:///./pulsewatch.db"

    # Безопасность
    jwt_secret: str = Field(default="change-me-in-production-please-32b", min_length=16)
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60 * 24

    # Планировщик проверок
    scheduler_enabled: bool = True  # запускать проверки внутри процесса API
    scheduler_tick_seconds: float = 5.0  # как часто искать "созревшие" мониторы
    checker_concurrency: int = 50  # максимум одновременных HTTP-проверок
    default_timeout_seconds: float = 10.0
    retry_attempts: int = 2  # повторов при сетевой ошибке
    retry_backoff_seconds: float = 0.5

    # Хранение истории
    history_retention_days: int = 30

    # Логирование
    log_level: str = "INFO"
    log_json: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()
