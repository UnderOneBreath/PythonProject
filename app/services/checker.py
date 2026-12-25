"""Модуль «checker»: одна проверка доступности цели — HTTP(S) или TCP-порт.

Ключевые свойства:

* асинхронность (``httpx.AsyncClient``) — тысячи проверок в одном потоке;
* таймаут на запрос (``CheckTarget.timeout_seconds``);
* повтор с экспоненциальной задержкой (``backoff * 2**attempt``) — ТОЛЬКО при сетевых
  ошибках и таймаутах. «Неверный код ответа» — это валидный результат, его не повторяем;
* проверка ключевого слова в теле ответа;
* TCP-проверка (``check_type="tcp"``, адрес ``host:port``): успешное TCP-рукопожатие =
  «живой». Подходит для VPS без веб-сервера (порт 22/SSH), БД, почтовых серверов;
* функция никогда не бросает исключений (кроме ``asyncio.CancelledError`` — отмену
  задачи подавлять нельзя), всегда возвращает :class:`CheckOutcome`.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import sys
import time
from dataclasses import dataclass

import httpx

from app.core.targets import parse_host_port

__all__ = ["MAX_BODY_BYTES", "CheckOutcome", "CheckTarget", "check_target"]


def _cache_missing_sniffio() -> None:
    """Ускорение httpx.AsyncClient, если пакет ``sniffio`` не установлен.

    httpcore на КАЖДОЕ создание async-примитива синхронизации делает ``import sniffio``.
    Неудачный импорт не кэшируется, и Python каждый раз обходит весь ``sys.path``
    (на Windows — тысячи вызовов ``stat``). Профилирование эксперимента
    (scripts/benchmark_checker.py) показало, что при 50+ параллельных запросах это
    съедало больше половины времени. ``sys.modules[name] = None`` — штатный способ
    «запомнить», что модуля нет: импорт сразу бросает ImportError, и httpcore
    использует asyncio (ровно как и без патча). Если sniffio установлен — ничего не делаем.
    """
    if "sniffio" not in sys.modules and importlib.util.find_spec("sniffio") is None:
        sys.modules["sniffio"] = None  # type: ignore[assignment]


_cache_missing_sniffio()

#: Сколько байт тела ответа максимум читаем для поиска ключевого слова.
MAX_BODY_BYTES = 1024 * 1024

#: Ошибки, которые повторять бессмысленно (ошибка конфигурации, а не сети).
_NON_RETRYABLE = (httpx.UnsupportedProtocol, httpx.InvalidURL)


@dataclass(frozen=True)
class CheckTarget:
    """Что проверяем."""

    url: str  # для check_type="tcp" — "host:port"
    method: str = "GET"
    expected_status: int = 200
    keyword: str | None = None
    timeout_seconds: float = 10.0
    check_type: str = "http"


@dataclass(frozen=True)
class CheckOutcome:
    """Результат проверки."""

    is_up: bool
    status_code: int | None
    response_ms: float | None
    error: str | None


def _short(exc: BaseException, limit: int = 300) -> str:
    text = str(exc) or exc.__class__.__name__
    text = f"{exc.__class__.__name__}: {text}" if text != exc.__class__.__name__ else text
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def _read_body(response: httpx.Response, limit: int = MAX_BODY_BYTES) -> bytes:
    """Прочитать тело ответа, но не больше ``limit`` байт (защита от гигантских ответов)."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        chunks.append(chunk)
        size += len(chunk)
        if size >= limit:
            break
    return b"".join(chunks)[:limit]


async def _attempt(client: httpx.AsyncClient, target: CheckTarget) -> CheckOutcome:
    """Одна попытка запроса. Сетевые исключения пробрасываются вызывающему (для retry)."""
    method = target.method.upper()
    started = time.perf_counter()
    async with client.stream(
        method, target.url, timeout=httpx.Timeout(target.timeout_seconds)
    ) as response:
        body = b"" if method == "HEAD" else await _read_body(response)
        elapsed_ms = (time.perf_counter() - started) * 1000.0

    status = response.status_code
    if status != target.expected_status:
        return CheckOutcome(
            is_up=False,
            status_code=status,
            response_ms=round(elapsed_ms, 2),
            error=f"Unexpected status {status} (expected {target.expected_status})",
        )
    if target.keyword:
        encoding = response.encoding or "utf-8"
        text = body.decode(encoding, errors="replace")
        if target.keyword not in text:
            return CheckOutcome(
                is_up=False,
                status_code=status,
                response_ms=round(elapsed_ms, 2),
                error=f"Keyword {target.keyword!r} not found in response body",
            )
    return CheckOutcome(
        is_up=True, status_code=status, response_ms=round(elapsed_ms, 2), error=None
    )


class _TcpConnectError(Exception):
    """Сетевая ошибка TCP-подключения (повторяемая)."""


async def _attempt_tcp(host: str, port: int, timeout: float) -> CheckOutcome:
    """Одна попытка TCP-подключения. Время ответа = время TCP-рукопожатия.

    Таймаут/отказ пробрасываются (для retry). Данные не отправляем: сам факт, что порт
    принял соединение, означает, что хост жив и сервис слушает порт.
    """
    started = time.perf_counter()
    try:
        _reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except TimeoutError:
        raise
    except OSError as exc:  # ConnectionRefusedError, socket.gaierror (DNS), сеть недоступна
        raise _TcpConnectError(_short(exc)) from exc
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    writer.close()
    # закрытие — best effort, на результат не влияет
    with contextlib.suppress(OSError, TimeoutError):
        await asyncio.wait_for(writer.wait_closed(), 1.0)
    return CheckOutcome(is_up=True, status_code=None, response_ms=round(elapsed_ms, 2), error=None)


async def _check_tcp(
    target: CheckTarget, retry_attempts: int, backoff_seconds: float
) -> CheckOutcome:
    try:
        host, port = parse_host_port(target.url)
    except ValueError as exc:
        return CheckOutcome(False, None, None, f"Invalid target: {exc}")
    attempts = max(0, retry_attempts) + 1
    last_error = "Unknown error"
    for attempt in range(attempts):
        try:
            return await _attempt_tcp(host, port, target.timeout_seconds)
        except TimeoutError:
            last_error = f"TCP connect timeout after {target.timeout_seconds:g}s"
        except _TcpConnectError as exc:
            last_error = f"TCP connection failed: {exc}"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # контракт: наружу не бросаем
            return CheckOutcome(False, None, None, f"Unexpected error: {_short(exc)}")
        if attempt < attempts - 1 and backoff_seconds > 0:
            await asyncio.sleep(backoff_seconds * (2**attempt))
    suffix = f" after {attempts} attempts" if attempts > 1 else ""
    return CheckOutcome(False, None, None, f"{last_error}{suffix}")


async def check_target(
    client: httpx.AsyncClient,
    target: CheckTarget,
    retry_attempts: int = 2,
    backoff_seconds: float = 0.5,
) -> CheckOutcome:
    """Проверить цель с повторами при сетевых ошибках.

    :param client: общий ``httpx.AsyncClient`` (пул соединений переиспользуется).
    :param target: параметры проверки.
    :param retry_attempts: сколько ПОВТОРОВ сделать после первой неудачной попытки.
    :param backoff_seconds: базовая задержка; перед повтором *n* ждём ``backoff * 2**n``.
    :return: :class:`CheckOutcome` — никогда не бросает исключений.
    """
    if target.check_type == "tcp":
        return await _check_tcp(target, retry_attempts, backoff_seconds)
    attempts = max(0, retry_attempts) + 1
    last_error = "Unknown error"
    for attempt in range(attempts):
        try:
            return await _attempt(client, target)
        except _NON_RETRYABLE as exc:
            return CheckOutcome(False, None, None, f"Invalid request: {_short(exc)}")
        except httpx.TimeoutException as exc:
            last_error = f"Timeout after {target.timeout_seconds:g}s ({exc.__class__.__name__})"
        except httpx.TransportError as exc:  # ConnectError, ReadError, RemoteProtocolError...
            last_error = f"Connection error: {_short(exc)}"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # контракт: наружу не бросаем
            return CheckOutcome(False, None, None, f"Unexpected error: {_short(exc)}")

        if attempt < attempts - 1 and backoff_seconds > 0:
            await asyncio.sleep(backoff_seconds * (2**attempt))

    suffix = f" after {attempts} attempts" if attempts > 1 else ""
    return CheckOutcome(False, None, None, f"{last_error}{suffix}")
