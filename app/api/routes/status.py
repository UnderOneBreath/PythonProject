"""Публичные эндпоинты: статус-страница (JSON и HTML), дашборд, /health, /metrics."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.templating import Jinja2Templates

from app import __version__
from app.api.deps import SessionDep, SettingsDep
from app.core.logging import get_logger
from app.core.metrics import CONTENT_TYPE as PROMETHEUS_CONTENT_TYPE
from app.core.metrics import metrics
from app.repositories import monitors as monitors_repo
from app.repositories import system as system_repo
from app.schemas import StatusPage
from app.services import stats

WEB_DIR = Path(__file__).resolve().parents[2] / "web"
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
logger = get_logger(__name__)

router = APIRouter()


@router.get("/api/status", response_model=StatusPage, tags=["public"])
def public_status(session: SessionDep) -> StatusPage:
    """Публичный статус: только ``is_public`` и ``is_active`` мониторы (2 SQL-запроса)."""
    return stats.build_status_page(session)


@router.get(
    "/health",
    tags=["ops"],
    responses={503: {"description": "Database is unavailable"}},
)
def health(session: SessionDep) -> JSONResponse:
    """Liveness/readiness: проверяет доступность БД."""
    try:
        system_repo.ping(session)
    except Exception:  # любая ошибка драйвера = БД недоступна
        logger.exception("health check: database is unavailable")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "error", "db": "error", "version": __version__},
        )
    return JSONResponse(content={"status": "ok", "db": "ok", "version": __version__})


@router.get("/metrics", tags=["ops"], response_class=PlainTextResponse)
def prometheus_metrics(session: SessionDep) -> Response:
    """Метрики в текстовом формате Prometheus."""
    try:
        metrics.set_gauge(
            "pulsewatch_monitors_down", float(monitors_repo.count_down_active(session))
        )
    except Exception:  # метрики не должны падать из-за БД
        logger.warning("metrics: failed to refresh monitors_down gauge", exc_info=True)
    return Response(content=metrics.render(), media_type=PROMETHEUS_CONTENT_TYPE)


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard(request: Request, settings: SettingsDep) -> Response:
    """SPA-дашборд."""
    return templates.TemplateResponse(
        request, "index.html", {"app_name": settings.app_name, "version": __version__}
    )


@router.get("/status", response_class=HTMLResponse, include_in_schema=False)
def status_page(request: Request, settings: SettingsDep) -> Response:
    """Публичная HTML статус-страница."""
    return templates.TemplateResponse(
        request, "status.html", {"app_name": settings.app_name, "version": __version__}
    )
