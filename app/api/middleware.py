"""ASGI-middleware наблюдаемости: X-Request-ID, HTTP-метрики, access-лог.

Реализовано как «чистое» ASGI-middleware (без ``BaseHTTPMiddleware``): меньше накладных
расходов и корректная работа contextvars и потоковых ответов.

В метрики пишется ШАБЛОН пути роута (``/api/monitors/{monitor_id}``), а не реальный URL —
иначе каждый id порождал бы новый временной ряд (взрыв кардинальности).
"""

from __future__ import annotations

import re
import time
import uuid

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import get_logger, request_id_var
from app.core.metrics import metrics

REQUEST_ID_HEADER = "X-Request-ID"
UNMATCHED_PATH = "<unmatched>"
# Принимаем id от клиента/прокси, только если он «безопасный» (защита от log injection).
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._\-]{1,128}$")
# Эти пути дёргаются мониторингом постоянно — в access-лог пишем их на уровне DEBUG.
_QUIET_PATHS = frozenset({"/health", "/metrics"})

access_logger = get_logger("pulsewatch.access")


def _incoming_request_id(scope: Scope) -> str | None:
    header = REQUEST_ID_HEADER.lower().encode("latin-1")
    for name, value in scope.get("headers", []):
        if name == header:
            candidate = value.decode("latin-1").strip()
            return candidate if _VALID_REQUEST_ID.match(candidate) else None
    return None


def route_template(scope: Scope) -> str:
    """Шаблон пути сработавшего роута; для 404 без роута — ``<unmatched>``."""
    route = scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) and path else UNMATCHED_PATH


class ObservabilityMiddleware:
    """Назначает id запроса, считает метрики и пишет access-лог."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _incoming_request_id(scope) or uuid.uuid4().hex
        # request.state.request_id — нужен глобальному обработчику 500, который
        # работает снаружи этого middleware (contextvar к тому моменту уже сброшен).
        scope.setdefault("state", {})["request_id"] = request_id
        token = request_id_var.set(request_id)

        status_code = 500
        started = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            status_code = 500
            raise
        finally:
            duration = time.perf_counter() - started
            method = str(scope.get("method", "GET"))
            path = route_template(scope)
            metrics.inc(
                "pulsewatch_http_requests_total",
                {"method": method, "path": path, "status": str(status_code)},
            )
            metrics.observe(
                "pulsewatch_http_request_duration_seconds",
                duration,
                {"method": method, "path": path},
            )
            raw_path = str(scope.get("path", ""))
            log = access_logger.debug if raw_path in _QUIET_PATHS else access_logger.info
            log(
                "%s %s -> %s",
                method,
                raw_path,
                status_code,
                extra={
                    "method": method,
                    "path": raw_path,
                    "route": path,
                    "status": status_code,
                    "duration_ms": round(duration * 1000, 2),
                    "client": (scope.get("client") or ("-",))[0],
                },
            )
            request_id_var.reset(token)
