"""Модуль «checker»: одна HTTP-проверка с таймаутом, повторами и поиском ключевого слова.

Сеть не используется: все ответы формирует ``httpx.MockTransport``.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from app.services import checker
from app.services.checker import MAX_BODY_BYTES, CheckTarget, check_target
from tests.conftest import Handler, MockHTTP

URL = "https://service.test/ping"
MockFactory = Callable[[Handler], MockHTTP]


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Перехватываем задержки backoff, чтобы тесты не ждали и могли их проверить."""
    recorded: list[float] = []

    async def fake_sleep(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr(checker.asyncio, "sleep", fake_sleep)
    return recorded


async def test_up_on_expected_status(mock_transport_factory: MockFactory) -> None:
    mock = mock_transport_factory(lambda req: httpx.Response(200, text="ok"))
    async with mock.client() as client:
        outcome = await check_target(client, CheckTarget(url=URL))
    assert outcome.is_up is True
    assert outcome.status_code == 200
    assert outcome.error is None
    assert outcome.response_ms is not None and outcome.response_ms >= 0
    assert mock.calls == 1
    assert mock.requests[0].method == "GET"
    assert str(mock.requests[0].url) == URL


async def test_custom_expected_status(mock_transport_factory: MockFactory) -> None:
    mock = mock_transport_factory(lambda req: httpx.Response(204))
    async with mock.client() as client:
        outcome = await check_target(client, CheckTarget(url=URL, expected_status=204))
    assert outcome.is_up is True


async def test_wrong_status_is_down_and_not_retried(
    mock_transport_factory: MockFactory, sleeps: list[float]
) -> None:
    mock = mock_transport_factory(lambda req: httpx.Response(503, text="maintenance"))
    async with mock.client() as client:
        outcome = await check_target(
            client, CheckTarget(url=URL), retry_attempts=3, backoff_seconds=1.0
        )
    assert outcome.is_up is False
    assert outcome.status_code == 503
    assert outcome.error == "Unexpected status 503 (expected 200)"
    assert outcome.response_ms is not None
    assert mock.calls == 1  # «неверный код» — валидный результат, повторов нет
    assert sleeps == []  # и backoff не применяется


async def test_keyword_found(mock_transport_factory: MockFactory) -> None:
    mock = mock_transport_factory(lambda req: httpx.Response(200, text="<h1>All good</h1>"))
    async with mock.client() as client:
        outcome = await check_target(client, CheckTarget(url=URL, keyword="All good"))
    assert outcome.is_up is True


async def test_keyword_found_in_non_utf8_body(mock_transport_factory: MockFactory) -> None:
    body = "Статус: работает".encode("cp1251")
    mock = mock_transport_factory(
        lambda req: httpx.Response(
            200, content=body, headers={"Content-Type": "text/plain; charset=windows-1251"}
        )
    )
    async with mock.client() as client:
        outcome = await check_target(client, CheckTarget(url=URL, keyword="работает"))
    assert outcome.is_up is True


async def test_keyword_missing(mock_transport_factory: MockFactory) -> None:
    mock = mock_transport_factory(lambda req: httpx.Response(200, text="Something else"))
    async with mock.client() as client:
        outcome = await check_target(client, CheckTarget(url=URL, keyword="All good"))
    assert outcome.is_up is False
    assert outcome.status_code == 200
    assert outcome.error is not None and "not found" in outcome.error
    assert mock.calls == 1


async def test_keyword_beyond_body_limit_is_not_found(
    mock_transport_factory: MockFactory,
) -> None:
    body = b"a" * (MAX_BODY_BYTES + 10) + b"NEEDLE"
    mock = mock_transport_factory(lambda req: httpx.Response(200, content=body))
    async with mock.client() as client:
        outcome = await check_target(client, CheckTarget(url=URL, keyword="NEEDLE"))
    assert outcome.is_up is False


async def test_head_request_skips_body(mock_transport_factory: MockFactory) -> None:
    mock = mock_transport_factory(lambda req: httpx.Response(200))
    async with mock.client() as client:
        outcome = await check_target(client, CheckTarget(url=URL, method="head"))
    assert outcome.is_up is True
    assert mock.requests[0].method == "HEAD"


async def test_timeout_retried_with_exponential_backoff(
    mock_transport_factory: MockFactory, sleeps: list[float]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    mock = mock_transport_factory(handler)
    async with mock.client() as client:
        outcome = await check_target(
            client,
            CheckTarget(url=URL, timeout_seconds=2.5),
            retry_attempts=2,
            backoff_seconds=0.5,
        )
    assert outcome.is_up is False
    assert outcome.status_code is None
    assert outcome.response_ms is None
    assert outcome.error == "Timeout after 2.5s (ReadTimeout) after 3 attempts"
    assert mock.calls == 3  # 1 попытка + 2 повтора
    assert sleeps == [0.5, 1.0]  # backoff * 2**attempt, после последней попытки не ждём


async def test_connection_error_without_retries(
    mock_transport_factory: MockFactory, sleeps: list[float]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Name or service not known", request=request)

    mock = mock_transport_factory(handler)
    async with mock.client() as client:
        outcome = await check_target(client, CheckTarget(url=URL), retry_attempts=0)
    assert outcome.is_up is False
    assert outcome.error == "Connection error: ConnectError: Name or service not known"
    assert mock.calls == 1
    assert sleeps == []


async def test_negative_retry_attempts_means_single_attempt(
    mock_transport_factory: MockFactory,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    mock = mock_transport_factory(handler)
    async with mock.client() as client:
        await check_target(client, CheckTarget(url=URL), retry_attempts=-5, backoff_seconds=0)
    assert mock.calls == 1


async def test_recovers_on_retry(mock_transport_factory: MockFactory, sleeps: list[float]) -> None:
    state = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        if state["n"] == 1:
            raise httpx.ConnectError("flaky", request=request)
        return httpx.Response(200)

    mock = mock_transport_factory(handler)
    async with mock.client() as client:
        outcome = await check_target(client, CheckTarget(url=URL), retry_attempts=2)
    assert outcome.is_up is True
    assert mock.calls == 2
    assert sleeps == [0.5]


async def test_non_retryable_error(
    mock_transport_factory: MockFactory, sleeps: list[float]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.UnsupportedProtocol("Request URL has an unsupported protocol 'ftp://'.")

    mock = mock_transport_factory(handler)
    async with mock.client() as client:
        outcome = await check_target(client, CheckTarget(url=URL), retry_attempts=3)
    assert outcome.is_up is False
    assert outcome.error is not None and outcome.error.startswith("Invalid request:")
    assert mock.calls == 1
    assert sleeps == []


@pytest.mark.parametrize("url", ["not a url", "http://", ""])
async def test_never_raises_on_garbage_url(mock_transport_factory: MockFactory, url: str) -> None:
    mock = mock_transport_factory(lambda req: httpx.Response(200))
    async with mock.client() as client:
        outcome = await check_target(client, CheckTarget(url=url), retry_attempts=1)
    assert outcome.is_up is False
    assert outcome.error


async def test_never_raises_on_unexpected_exception(mock_transport_factory: MockFactory) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("boom " + "x" * 1000)

    mock = mock_transport_factory(handler)
    async with mock.client() as client:
        outcome = await check_target(client, CheckTarget(url=URL), retry_attempts=2)
    assert outcome.is_up is False
    assert outcome.error is not None
    assert outcome.error.startswith("Unexpected error: RuntimeError: boom")
    assert len(outcome.error) < 400  # длинные сообщения обрезаются
    assert mock.calls == 1


async def test_cancellation_is_propagated(mock_transport_factory: MockFactory) -> None:
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError()

    mock = mock_transport_factory(handler)
    async with mock.client() as client:
        with pytest.raises(asyncio.CancelledError):
            await check_target(client, CheckTarget(url=URL))
