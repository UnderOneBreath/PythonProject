"""Структурированное логирование.

* JSON-формат (по умолчанию) — одна строка = один JSON-объект: ``ts``, ``level``, ``logger``,
  ``msg``, ``request_id`` (если есть) и все ``extra``-поля, переданные в вызов логгера.
* Текстовый формат (``json_format=False``) — удобен при локальной разработке.

Идентификатор запроса хранится в ``contextvars.ContextVar`` — он автоматически
«протекает» во все корутины/задачи, созданные в контексте обработки запроса.
"""

from __future__ import annotations

import json
import logging
import sys
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

__all__ = [
    "JsonFormatter",
    "PlainFormatter",
    "bind_request_id",
    "get_logger",
    "get_request_id",
    "request_id_var",
    "setup_logging",
]

#: id текущего HTTP-запроса (или фоновой операции). ``None`` — вне контекста запроса.
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

# Атрибуты, которые есть у любого LogRecord — всё остальное считаем extra-полями.
_RESERVED_ATTRS: frozenset[str] = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", None, None)).keys()
) | {"message", "asctime", "taskName"}

_HANDLER_MARK = "_pulsewatch_handler"


def bind_request_id(request_id: str | None = None) -> str:
    """Привязать id запроса к текущему контексту; сгенерировать uuid4, если не передан."""
    rid = request_id or uuid.uuid4().hex
    request_id_var.set(rid)
    return rid


def get_request_id() -> str | None:
    """Текущий id запроса (или ``None``)."""
    return request_id_var.get()


def _extra_fields(record: logging.LogRecord) -> dict[str, Any]:
    return {k: v for k, v in record.__dict__.items() if k not in _RESERVED_ATTRS}


class JsonFormatter(logging.Formatter):
    """Форматирует запись лога в однострочный JSON."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        rid = request_id_var.get()
        if rid is not None:
            payload["request_id"] = rid
        for key, value in _extra_fields(record).items():
            # Не даём extra-полям затереть базовые ключи.
            payload[key if key not in payload else f"extra_{key}"] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack_info"] = self.formatStack(record.stack_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class PlainFormatter(logging.Formatter):
    """Человекочитаемый формат: ``время LEVEL logger [rid] сообщение key=value ...``."""

    def __init__(self) -> None:
        super().__init__(fmt="%(asctime)s %(levelname)-7s %(name)s %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        parts: list[str] = []
        rid = request_id_var.get()
        if rid is not None:
            parts.append(f"request_id={rid}")
        parts.extend(f"{k}={v}" for k, v in _extra_fields(record).items())
        if not parts:
            return base
        # Трейсбек (если есть) идёт после первой строки — вставляем поля в первую строку.
        first, sep, rest = base.partition("\n")
        return f"{first} | {' '.join(parts)}{sep}{rest}"


def setup_logging(level: str = "INFO", json_format: bool = True) -> None:
    """Настроить корневой логгер. Идемпотентно: повторный вызов заменяет наш обработчик."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARK, False):
            root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if json_format else PlainFormatter())
    setattr(handler, _HANDLER_MARK, True)
    root.addHandler(handler)
    root.setLevel(level.upper())

    # Логи uvicorn — через наш формат (без собственных обработчиков).
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True
    # Access-лог пишет middleware приложения (со структурными полями) — дубли не нужны.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    # httpx логирует каждый запрос на INFO — для сервиса с тысячами проверок это шум.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    """Получить именованный логгер (обёртка для единообразия импортов)."""
    return logging.getLogger(name)
