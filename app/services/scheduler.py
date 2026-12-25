"""Планировщик проверок.

Один «тик» планировщика (:meth:`Scheduler.run_once`) состоит из трёх фаз:

1. **Выборка** (в отдельном потоке, короткая сессия БД): активные «созревшие» мониторы
   превращаются в неизменяемые :class:`CheckTarget` — ORM-объекты не «живут» между фазами.
2. **HTTP-проверки** — конкурентно через ``asyncio.gather``; число одновременных запросов
   ограничено ``asyncio.Semaphore(settings.checker_concurrency)``.
3. **Запись** (в отдельном потоке): одна сессия, один ``commit`` на тик — результаты,
   ``monitor.last_*``, открытие/закрытие инцидентов.

Синхронный SQLAlchemy вынесен в ``asyncio.to_thread``, чтобы не блокировать event loop
(планировщик может работать внутри процесса API). Исключение — SQLite in-memory: там у
каждого потока своя БД (SingletonThreadPool), поэтому работаем с БД прямо в event loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.metrics import metrics
from app.models import CheckResult, Incident, Monitor, utcnow
from app.services.checker import CheckOutcome, CheckTarget, check_target

__all__ = ["Scheduler", "default_client_factory", "is_due", "perform_check"]

logger = logging.getLogger("pulsewatch.scheduler")
_T = TypeVar("_T")

CLEANUP_INTERVAL_SECONDS = 3600.0
USER_AGENT = "PulseWatch/1.0 (+uptime monitor)"


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------
def as_utc(dt: datetime | None) -> datetime | None:
    """SQLite возвращает «наивные» datetime — считаем их UTC."""
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def is_due(monitor: Monitor, now: datetime) -> bool:
    """Монитор «созрел»: активен и (ни разу не проверялся или прошло ≥ interval секунд)."""
    if not monitor.is_active:
        return False
    last = as_utc(monitor.last_checked_at)
    if last is None:
        return True
    return (now - last).total_seconds() >= monitor.interval_seconds


def target_from_monitor(monitor: Monitor) -> CheckTarget:
    return CheckTarget(
        url=monitor.url,
        method=monitor.method,
        expected_status=monitor.expected_status,
        keyword=monitor.keyword,
        timeout_seconds=monitor.timeout_seconds,
        check_type=monitor.check_type,
    )


def default_client_factory(settings: Settings) -> httpx.AsyncClient:
    """Общий HTTP-клиент: пул соединений под заданную конкурентность, редиректы — следовать."""
    limit = max(1, settings.checker_concurrency)
    return httpx.AsyncClient(
        follow_redirects=True,
        timeout=httpx.Timeout(settings.default_timeout_seconds),
        limits=httpx.Limits(max_connections=limit, max_keepalive_connections=limit),
        headers={"User-Agent": USER_AGENT},
    )


@dataclass(frozen=True)
class _TimedOutcome:
    monitor_id: int
    outcome: CheckOutcome
    checked_at: datetime
    duration_s: float


def _record_metrics(outcome: CheckOutcome, duration_s: float) -> None:
    metrics.inc("pulsewatch_checks_total", {"result": "up" if outcome.is_up else "down"})
    metrics.observe("pulsewatch_check_duration_seconds", duration_s)


def _apply_outcome(
    session: Session, monitor: Monitor, outcome: CheckOutcome, checked_at: datetime
) -> CheckResult:
    """Сохранить результат, обновить ``monitor.last_*`` и переходы инцидентов (без commit)."""
    previous = monitor.last_status
    new_status = "up" if outcome.is_up else "down"

    result = CheckResult(
        monitor_id=monitor.id,
        checked_at=checked_at,
        is_up=outcome.is_up,
        status_code=outcome.status_code,
        response_ms=outcome.response_ms,
        error=outcome.error,
    )
    session.add(result)

    monitor.last_status = new_status
    monitor.last_checked_at = checked_at
    monitor.last_response_ms = outcome.response_ms

    log_extra = {
        "monitor_id": monitor.id,
        "url": monitor.url,
        "status_code": outcome.status_code,
        "response_ms": outcome.response_ms,
    }
    if new_status != previous:
        open_incident = session.scalars(
            select(Incident)
            .where(Incident.monitor_id == monitor.id, Incident.resolved_at.is_(None))
            .order_by(Incident.started_at.desc())
            .limit(1)
        ).first()
        if new_status == "down":
            # up→down и pending→down открывают инцидент (если вдруг уже открыт — не дублируем)
            if open_incident is None:
                session.add(
                    Incident(monitor_id=monitor.id, started_at=checked_at, cause=outcome.error)
                )
            logger.warning(
                "monitor went down",
                extra={**log_extra, "previous": previous, "error": outcome.error},
            )
        else:
            # down→up закрывает инцидент; pending→up закроет «осиротевший», если он есть
            if open_incident is not None:
                open_incident.resolved_at = checked_at
            if previous == "down":
                logger.info("monitor recovered", extra={**log_extra, "previous": previous})
    logger.debug("check completed", extra={**log_extra, "is_up": outcome.is_up})
    return result


def _count_down(session: Session) -> int:
    return int(
        session.scalar(
            select(func.count())
            .select_from(Monitor)
            .where(Monitor.is_active.is_(True), Monitor.last_status == "down")
        )
        or 0
    )


async def perform_check(
    session: Session, monitor: Monitor, client: httpx.AsyncClient, settings: Settings
) -> CheckResult:
    """Немедленная проверка одного монитора (используется эндпоинтом check-now).

    Выполняет HTTP-проверку, сохраняет :class:`CheckResult`, обновляет ``monitor.last_*``,
    открывает/закрывает инцидент, пишет метрики и лог. Делает ``commit``.
    """
    checked_at = utcnow()
    started = time.perf_counter()
    outcome = await check_target(
        client,
        target_from_monitor(monitor),
        retry_attempts=settings.retry_attempts,
        backoff_seconds=settings.retry_backoff_seconds,
    )
    duration = time.perf_counter() - started
    _record_metrics(outcome, duration)
    result = _apply_outcome(session, monitor, outcome, checked_at)
    session.commit()
    session.refresh(result)
    metrics.set_gauge("pulsewatch_monitors_down", _count_down(session))
    return result


# ---------------------------------------------------------------------------
# Планировщик
# ---------------------------------------------------------------------------
class Scheduler:
    """Фоновый планировщик: каждые ``tick`` секунд проверяет «созревшие» мониторы."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        settings: Settings,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._client_factory = client_factory or (lambda: default_client_factory(settings))
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._last_cleanup: float | None = None  # time.monotonic() последней очистки
        self._inline_db: bool | None = None  # True — не выносить БД в поток (in-memory SQLite)
        self._tick_lock: asyncio.Lock | None = None
        self._tick_lock_loop: asyncio.AbstractEventLoop | None = None

    # ---------- публичный API ----------
    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def run_once(self) -> int:
        """Проверить все активные «созревшие» мониторы. Возвращает их число."""
        async with self._lock():  # защита от наложения тиков (run_once из тестов + loop)
            return await self._run_once()

    async def start(self) -> None:
        """Запустить фоновую задачу (идемпотентно)."""
        if self.running:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="pulsewatch-scheduler")
        logger.info(
            "scheduler started",
            extra={
                "tick_seconds": self._settings.scheduler_tick_seconds,
                "concurrency": self._settings.checker_concurrency,
            },
        )

    async def stop(self) -> None:
        """Остановить цикл и закрыть HTTP-клиент."""
        if self._stop_event is not None:
            self._stop_event.set()
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        logger.info("scheduler stopped")

    # ---------- внутренности ----------
    def _lock(self) -> asyncio.Lock:
        """Lock, привязанный к текущему event loop (тесты могут запускать несколько loop'ов)."""
        loop = asyncio.get_running_loop()
        if self._tick_lock is None or self._tick_lock_loop is not loop:
            self._tick_lock = asyncio.Lock()
            self._tick_lock_loop = loop
        return self._tick_lock

    def _detect_inline_db(self) -> bool:
        with self._session_factory() as session:
            url = session.get_bind().engine.url
        in_memory = url.database in (None, "", ":memory:") or "mode=memory" in str(url)
        return url.get_backend_name() == "sqlite" and in_memory

    async def _db(self, fn: Callable[..., _T], *args: Any) -> _T:
        """Выполнить синхронную работу с БД в пуле потоков (или inline для in-memory SQLite)."""
        if self._inline_db is None:
            self._inline_db = self._detect_inline_db()
        if self._inline_db:
            return fn(*args)
        return await asyncio.to_thread(fn, *args)

    def _get_client(self) -> httpx.AsyncClient:
        # Клиент (его пул соединений) привязан к event loop, в котором создан.
        loop = asyncio.get_running_loop()
        if self._client is None or self._client.is_closed or self._client_loop is not loop:
            self._client = self._client_factory()
            self._client_loop = loop
        return self._client

    async def _loop(self) -> None:
        assert self._stop_event is not None
        tick = max(0.05, self._settings.scheduler_tick_seconds)
        while not self._stop_event.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Ошибка одного тика (например, БД недоступна) не должна убивать цикл.
                logger.exception("scheduler tick failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=tick)

    def _load_due(self) -> list[tuple[int, CheckTarget]]:
        now = utcnow()
        with self._session_factory() as session:
            monitors = session.scalars(select(Monitor).where(Monitor.is_active.is_(True))).all()
            return [(m.id, target_from_monitor(m)) for m in monitors if is_due(m, now)]

    async def _check_one(
        self,
        sem: asyncio.Semaphore,
        client: httpx.AsyncClient,
        monitor_id: int,
        target: CheckTarget,
    ) -> _TimedOutcome:
        async with sem:
            checked_at = utcnow()
            started = time.perf_counter()
            outcome = await check_target(
                client,
                target,
                retry_attempts=self._settings.retry_attempts,
                backoff_seconds=self._settings.retry_backoff_seconds,
            )
            return _TimedOutcome(monitor_id, outcome, checked_at, time.perf_counter() - started)

    def _persist(self, results: list[_TimedOutcome]) -> int:
        with self._session_factory() as session:
            ids = [r.monitor_id for r in results]
            monitors = {
                m.id: m for m in session.scalars(select(Monitor).where(Monitor.id.in_(ids))).all()
            }
            for r in results:
                monitor = monitors.get(r.monitor_id)
                if monitor is None:  # монитор удалили, пока шла проверка
                    continue
                _apply_outcome(session, monitor, r.outcome, r.checked_at)
            session.commit()
            down = _count_down(session)
            self._maybe_cleanup(session)
            return down

    def _maybe_cleanup(self, session: Session) -> None:
        """Удалить историю старше ``history_retention_days`` (не чаще раза в час)."""
        now_mono = time.monotonic()
        if (
            self._last_cleanup is not None
            and now_mono - self._last_cleanup < CLEANUP_INTERVAL_SECONDS
        ):
            return
        self._last_cleanup = now_mono
        cutoff = utcnow() - timedelta(days=self._settings.history_retention_days)
        checks = session.execute(delete(CheckResult).where(CheckResult.checked_at < cutoff))
        incidents = session.execute(
            delete(Incident).where(Incident.resolved_at.is_not(None), Incident.resolved_at < cutoff)
        )
        session.commit()
        removed_checks = getattr(checks, "rowcount", 0) or 0
        removed_incidents = getattr(incidents, "rowcount", 0) or 0
        if removed_checks or removed_incidents:
            logger.info(
                "history cleanup",
                extra={
                    "removed_checks": removed_checks,
                    "removed_incidents": removed_incidents,
                    "retention_days": self._settings.history_retention_days,
                },
            )

    async def _run_once(self) -> int:
        due = await self._db(self._load_due)
        if not due:
            # Очистку делаем и в «пустые» тики.
            await self._db(self._cleanup_only)
            return 0

        started = time.perf_counter()
        client = self._get_client()
        sem = asyncio.Semaphore(max(1, self._settings.checker_concurrency))
        results = await asyncio.gather(
            *(self._check_one(sem, client, mid, target) for mid, target in due)
        )
        for r in results:
            _record_metrics(r.outcome, r.duration_s)

        down = await self._db(self._persist, list(results))
        metrics.set_gauge("pulsewatch_monitors_down", down)
        up_count = sum(1 for r in results if r.outcome.is_up)
        logger.info(
            "scheduler tick",
            extra={
                "checked": len(results),
                "up": up_count,
                "down": len(results) - up_count,
                "monitors_down": down,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            },
        )
        return len(results)

    def _cleanup_only(self) -> None:
        if (
            self._last_cleanup is not None
            and time.monotonic() - self._last_cleanup < CLEANUP_INTERVAL_SECONDS
        ):
            return
        with self._session_factory() as session:
            self._maybe_cleanup(session)
