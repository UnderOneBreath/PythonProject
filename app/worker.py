"""Отдельный процесс проверок: ``python -m app.worker``.

В продакшене API и воркер масштабируются независимо: у API ``PW_SCHEDULER_ENABLED=false``,
а проверки выполняет этот процесс. Корректное завершение по SIGINT/SIGTERM: текущий тик
отменяется, HTTP-клиент закрывается.

На Windows ``loop.add_signal_handler`` не поддерживается — там Ctrl+C приходит как
``KeyboardInterrupt`` (asyncio.run отменяет главную задачу), а SIGTERM обрабатываем
через ``signal.signal`` с безопасной передачей события в event loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import sys

from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.db.session import SessionLocal, init_db
from app.services.scheduler import Scheduler

logger = get_logger("pulsewatch.worker")


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            # Windows: SIGINT оставляем стандартным (KeyboardInterrupt), SIGTERM — вручную.
            if sig is signal.SIGTERM:
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))


async def main() -> None:
    settings = get_settings()
    setup_logging(settings.log_level, settings.log_json)
    init_db()

    stop = asyncio.Event()
    _install_signal_handlers(asyncio.get_running_loop(), stop)

    scheduler = Scheduler(SessionLocal, settings)
    logger.info(
        "worker starting",
        extra={"environment": settings.environment, "platform": sys.platform},
    )
    await scheduler.start()
    try:
        await stop.wait()
        logger.info("shutdown signal received")
    finally:
        # Выполняется и при штатном сигнале, и при отмене задачи (Ctrl+C на Windows).
        await scheduler.stop()
        logger.info("worker stopped")


def run() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())


if __name__ == "__main__":
    run()
