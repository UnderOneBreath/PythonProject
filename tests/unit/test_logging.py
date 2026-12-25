"""Структурированное логирование: JSON/текстовый формат, request_id, extra-поля."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterator

import pytest

from app.core.logging import (
    JsonFormatter,
    PlainFormatter,
    bind_request_id,
    get_logger,
    get_request_id,
    request_id_var,
    setup_logging,
)


@pytest.fixture(autouse=True)
def _clean_request_id() -> Iterator[None]:
    token = request_id_var.set(None)
    yield
    request_id_var.reset(token)


def _record(
    msg: str = "hello %s", args: tuple[object, ...] = ("world",), **extra: object
) -> logging.LogRecord:
    record = logging.LogRecord("pulsewatch.test", logging.INFO, __file__, 1, msg, args, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_formatter_basic_fields() -> None:
    payload = json.loads(JsonFormatter().format(_record()))
    assert payload["level"] == "INFO"
    assert payload["logger"] == "pulsewatch.test"
    assert payload["msg"] == "hello world"
    assert payload["ts"].endswith("+00:00")
    assert "request_id" not in payload


def test_json_formatter_request_id_and_extra() -> None:
    bind_request_id("req-1")
    payload = json.loads(JsonFormatter().format(_record(monitor_id=7, level="custom")))
    assert payload["request_id"] == "req-1"
    assert payload["monitor_id"] == 7
    assert payload["level"] == "INFO"  # extra не затирает базовые ключи
    assert payload["extra_level"] == "custom"


def test_json_formatter_exception_and_non_serializable() -> None:
    try:
        raise ValueError("bad")
    except ValueError:
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed", None, sys.exc_info())
    record.obj = object()
    record.stack_info = "stack here"
    payload = json.loads(JsonFormatter().format(record))
    assert "ValueError: bad" in payload["exc_info"]
    assert payload["stack_info"] == "stack here"
    assert payload["obj"].startswith("<object")


def test_plain_formatter() -> None:
    assert PlainFormatter().format(_record()).endswith("pulsewatch.test hello world")
    bind_request_id("abc")
    line = PlainFormatter().format(_record(url="https://x.test"))
    assert "hello world | request_id=abc url=https://x.test" in line


def test_bind_request_id_generates_uuid() -> None:
    rid = bind_request_id()
    assert len(rid) == 32
    assert get_request_id() == rid


def test_setup_logging_is_idempotent() -> None:
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    try:
        setup_logging("debug", json_format=True)
        setup_logging("warning", json_format=False)
        ours = [h for h in root.handlers if getattr(h, "_pulsewatch_handler", False)]
        assert len(ours) == 1
        assert isinstance(ours[0].formatter, PlainFormatter)
        assert root.level == logging.WARNING
        assert logging.getLogger("httpx").level == logging.WARNING
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def test_get_logger() -> None:
    assert get_logger("pulsewatch.x") is logging.getLogger("pulsewatch.x")
