"""Точка входа ASGI-приложения PulseWatch.

``create_app(settings)`` — фабрика приложения: каждый вызов получает собственный
engine/sessionmaker (по ``settings.database_url``), поэтому тесты изолированы.
Модульный ``app`` используется uvicorn: ``uvicorn app.main:app``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import sessionmaker

from app import __version__
from app.api.middleware import REQUEST_ID_HEADER, ObservabilityMiddleware
from app.api.routes import auth, monitors
from app.api.routes import status as status_routes
from app.core.config import Settings, get_settings
from app.core.logging import get_logger, setup_logging
from app.db.session import init_db, make_engine
from app.services.errors import (
    DomainError,
    EmailAlreadyExists,
    InvalidCredentials,
    InvalidMonitorTarget,
    MonitorNotFound,
)
from app.services.scheduler import Scheduler

logger = get_logger("pulsewatch.app")

# Доменное исключение → (HTTP-код, доп. заголовки)
_DOMAIN_ERROR_STATUS: dict[type[DomainError], tuple[int, dict[str, str] | None]] = {
    EmailAlreadyExists: (status.HTTP_409_CONFLICT, None),
    InvalidCredentials: (status.HTTP_401_UNAUTHORIZED, {"WWW-Authenticate": "Bearer"}),
    MonitorNotFound: (status.HTTP_404_NOT_FOUND, None),
    InvalidMonitorTarget: (422, None),  # константа 422 переименовывалась между версиями
}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Старт: логирование → схема БД → планировщик. Остановка — в обратном порядке."""
    settings: Settings = app.state.settings
    setup_logging(settings.log_level, settings.log_json)
    init_db(bind=app.state.engine)
    if settings.environment == "prod" and settings.jwt_secret == Settings().jwt_secret:
        logger.warning("PW_JWT_SECRET is default — set a strong secret in production!")

    scheduler: Scheduler | None = None
    if settings.scheduler_enabled:
        scheduler = Scheduler(app.state.session_factory, settings)
        await scheduler.start()
    app.state.scheduler = scheduler
    logger.info(
        "application started",
        extra={
            "version": __version__,
            "environment": settings.environment,
            "scheduler_enabled": settings.scheduler_enabled,
        },
    )
    try:
        yield
    finally:
        if scheduler is not None:
            await scheduler.stop()
        app.state.engine.dispose()
        logger.info("application stopped")


def _register_exception_handlers(app: FastAPI) -> None:
    async def domain_error_handler(request: Request, exc: Exception) -> JSONResponse:
        if not isinstance(exc, DomainError):  # pragma: no cover — зарегистрирован только на них
            raise exc
        code, headers = status.HTTP_400_BAD_REQUEST, None
        for exc_type, mapping in _DOMAIN_ERROR_STATUS.items():
            if isinstance(exc, exc_type):
                code, headers = mapping
                break
        return JSONResponse(status_code=code, content={"detail": exc.detail}, headers=headers)

    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        logger.error(
            "unhandled exception",
            exc_info=exc,
            extra={"request_id": request_id, "method": request.method, "path": request.url.path},
        )
        headers = {REQUEST_ID_HEADER: request_id} if request_id else None
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "Internal server error", "request_id": request_id},
            headers=headers,
        )

    app.add_exception_handler(DomainError, domain_error_handler)
    # Exception → ServerErrorMiddleware: последний рубеж для любых неожиданных ошибок.
    app.add_exception_handler(Exception, unhandled_error_handler)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Собрать приложение FastAPI для заданных настроек."""
    settings = settings or get_settings()

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description="Мониторинг доступности сайтов и API: проверки, инциденты, статус-страница.",
        debug=settings.debug,
        lifespan=lifespan,
    )

    engine = make_engine(settings.database_url)
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    app.state.scheduler = None

    app.add_middleware(ObservabilityMiddleware)
    _register_exception_handlers(app)

    app.include_router(auth.router)
    app.include_router(monitors.router)
    app.include_router(status_routes.router)

    if status_routes.STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=status_routes.STATIC_DIR), name="static")

    return app


app = create_app()
