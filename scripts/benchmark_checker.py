"""Эксперимент: сравнение стратегий проверки N мониторов.

Стратегии:

* ``sequential``   — по одному: ``for t in targets: await check_target(...)``;
* ``asyncio-C``    — ``asyncio.gather`` + ``asyncio.Semaphore(C)`` (как в планировщике);
* ``threads-W``    — ``ThreadPoolExecutor(W)`` с блокирующим ``httpx.Client``.

Асинхронные стратегии используют настоящую функцию ``app.services.checker.check_target``,
то есть эксперимент измеряет реальный код сервиса.

Цели — локальный mock-сервер (asyncio, отдельный поток), каждый ответ задерживается на
100–200 мс (случайно, фиксированный seed); ~5% целей отвечают 500, ~5% «зависают»
(клиент ловит таймаут). Каждая конфигурация повторяется ``--repeats`` раз, берётся медиана.

Запуск::

    python scripts/benchmark_checker.py              # полный прогон: N = 10, 50, 100, 200
    python scripts/benchmark_checker.py --quick      # быстрый прогон для CI
    python scripts/benchmark_checker.py --sizes 10 100 --repeats 5

Результаты: таблица в stdout, ``docs/experiment/results.csv``, ``docs/experiment/benchmark.png``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import math
import multiprocessing as mp
import random
import statistics
import sys
import threading
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services.checker import CheckOutcome, CheckTarget, check_target  # noqa: E402

OUT_DIR = ROOT / "docs" / "experiment"
SEED = 42
HANG_SECONDS = 30.0  # сколько «зависший» эндпоинт держит соединение (клиент отвалится раньше)


# ---------------------------------------------------------------------------
# Mock HTTP-сервер (минимальный HTTP/1.1 с keep-alive поверх asyncio)
# ---------------------------------------------------------------------------
class MockServer:
    """HTTP-сервер в отдельном потоке со своим event loop.

    URL задаёт поведение: ``/ok/<delay_ms>``, ``/error/<delay_ms>``, ``/hang/<delay_ms>``.
    """

    def __init__(self) -> None:
        self.port = 0
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="mock-server", daemon=True)
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def __enter__(self) -> MockServer:
        self._thread.start()
        if not self._ready.wait(10):
            raise RuntimeError("mock server failed to start")
        return self

    def __exit__(self, *exc: object) -> None:
        fut = asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop)
        with contextlib.suppress(Exception):
            fut.result(10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._server = self._loop.run_until_complete(
            asyncio.start_server(self._handle, "127.0.0.1", 0, backlog=2048)
        )
        self.port = self._server.sockets[0].getsockname()[1]
        self._ready.set()
        self._loop.run_forever()
        self._loop.close()

    async def _shutdown(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                request_line, *header_lines = head.decode("latin-1").split("\r\n")
                _method, path, _version = request_line.split(" ", 2)
                length = 0
                for line in header_lines:
                    if line.lower().startswith("content-length:"):
                        length = int(line.split(":", 1)[1])
                if length:
                    await reader.readexactly(length)

                parts = path.strip("/").split("/")
                kind = parts[0] if parts else "ok"
                delay = int(parts[1]) / 1000 if len(parts) > 1 else 0.0
                await asyncio.sleep(delay)
                if kind == "hang":
                    await asyncio.sleep(HANG_SECONDS)
                status, body = (500, b"internal error") if kind == "error" else (200, b"OK pulse")
                reason = "OK" if status == 200 else "Internal Server Error"
                writer.write(
                    f"HTTP/1.1 {status} {reason}\r\nContent-Type: text/plain\r\n"
                    f"Content-Length: {len(body)}\r\nConnection: keep-alive\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError, ValueError):
            pass
        finally:
            self._tasks.discard(task)
            with contextlib.suppress(Exception):
                writer.close()


def _serve_in_process(port_queue: Any, stop_event: Any) -> None:
    with MockServer() as server:
        port_queue.put(server.port)
        stop_event.wait()


class MockServerProcess:
    """MockServer в отдельном процессе: сервер не конкурирует с клиентом за GIL."""

    def __init__(self) -> None:
        self.port = 0
        self._queue: Any = mp.Queue()
        self._stop: Any = mp.Event()
        self._proc = mp.Process(
            target=_serve_in_process, args=(self._queue, self._stop), daemon=True
        )

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> MockServerProcess:
        self._proc.start()
        self.port = self._queue.get(timeout=30)
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._proc.join(10)
        if self._proc.is_alive():
            self._proc.terminate()


# ---------------------------------------------------------------------------
# План эксперимента
# ---------------------------------------------------------------------------
def make_targets(
    base_url: str, n: int, seed: int, timeout: float, error_rate: float, hang_rate: float
) -> list[CheckTarget]:
    """N целей с детерминированным (seed) набором задержек и сбоев."""
    rnd = random.Random(seed + n)
    targets: list[CheckTarget] = []
    for _ in range(n):
        delay_ms = rnd.randint(100, 200)
        roll = rnd.random()
        kind = "hang" if roll < hang_rate else "error" if roll < hang_rate + error_rate else "ok"
        targets.append(CheckTarget(url=f"{base_url}/{kind}/{delay_ms}", timeout_seconds=timeout))
    return targets


@dataclass(frozen=True)
class Strategy:
    name: str
    family: str  # sequential | asyncio | threads
    concurrency: int
    run: Callable[[list[CheckTarget], int], list[CheckOutcome]]


def _limits(n: int) -> httpx.Limits:
    return httpx.Limits(max_connections=n, max_keepalive_connections=n)


def _run_async(
    coro_factory: Callable[[], Coroutine[Any, Any, list[CheckOutcome]]],
) -> list[CheckOutcome]:
    return asyncio.run(coro_factory())


def sequential(targets: list[CheckTarget], retries: int) -> list[CheckOutcome]:
    async def go() -> list[CheckOutcome]:
        async with httpx.AsyncClient(limits=_limits(1)) as client:
            return [await check_target(client, t, retry_attempts=retries) for t in targets]

    return _run_async(go)


def make_asyncio(concurrency: int) -> Callable[[list[CheckTarget], int], list[CheckOutcome]]:
    def run(targets: list[CheckTarget], retries: int) -> list[CheckOutcome]:
        async def go() -> list[CheckOutcome]:
            sem = asyncio.Semaphore(concurrency)
            async with httpx.AsyncClient(limits=_limits(concurrency)) as client:

                async def one(t: CheckTarget) -> CheckOutcome:
                    async with sem:
                        return await check_target(client, t, retry_attempts=retries)

                return list(await asyncio.gather(*(one(t) for t in targets)))

        return _run_async(go)

    return run


def blocking_check(client: httpx.Client, target: CheckTarget, retries: int) -> CheckOutcome:
    """Синхронный аналог check_target (та же семантика статуса/таймаута/повторов)."""
    for attempt in range(retries + 1):
        started = time.perf_counter()
        try:
            resp = client.request(target.method, target.url, timeout=target.timeout_seconds)
        except httpx.TransportError as exc:
            if attempt < retries:
                time.sleep(0.5 * 2**attempt)
                continue
            return CheckOutcome(False, None, None, type(exc).__name__)
        ms = (time.perf_counter() - started) * 1000
        ok = resp.status_code == target.expected_status
        return CheckOutcome(ok, resp.status_code, ms, None if ok else "status")
    raise AssertionError("unreachable")


def make_threads(workers: int) -> Callable[[list[CheckTarget], int], list[CheckOutcome]]:
    def run(targets: list[CheckTarget], retries: int) -> list[CheckOutcome]:
        with (
            httpx.Client(limits=_limits(workers)) as client,
            ThreadPoolExecutor(max_workers=workers) as pool,
        ):
            return list(pool.map(lambda t: blocking_check(client, t, retries), targets))

    return run


def build_strategies(levels: list[int]) -> list[Strategy]:
    strategies = [Strategy("sequential", "sequential", 1, sequential)]
    strategies += [Strategy(f"asyncio-{c}", "asyncio", c, make_asyncio(c)) for c in levels]
    strategies += [Strategy(f"threads-{w}", "threads", w, make_threads(w)) for w in levels]
    return strategies


# ---------------------------------------------------------------------------
# Прогон и отчёт
# ---------------------------------------------------------------------------
@dataclass
class Row:
    n: int
    strategy: str
    family: str
    concurrency: int
    times: list[float]
    down: int

    @property
    def median(self) -> float:
        return statistics.median(self.times)

    @property
    def throughput(self) -> float:
        return self.n / self.median


def run_benchmark(args: argparse.Namespace) -> list[Row]:
    rows: list[Row] = []
    strategies = build_strategies(args.concurrency)
    server_cm: MockServer | MockServerProcess = (
        MockServer() if args.server_mode == "thread" else MockServerProcess()
    )
    with server_cm as server:
        print(
            f"mock server ({args.server_mode}): {server.base_url}  "
            f"(seed={args.seed}, timeout={args.timeout}s, repeats={args.repeats})"
        )
        # Прогрев (импорты, первый коннект) — не в замерах.
        warm = make_targets(server.base_url, 5, args.seed, args.timeout, 0.0, 0.0)
        make_asyncio(5)(warm, 0)
        for n in args.sizes:
            targets = make_targets(
                server.base_url, n, args.seed, args.timeout, args.error_rate, args.hang_rate
            )
            for st in strategies:
                times: list[float] = []
                down = 0
                for _ in range(args.repeats):
                    t0 = time.perf_counter()
                    outcomes = st.run(targets, args.retries)
                    times.append(time.perf_counter() - t0)
                    down = sum(1 for o in outcomes if not o.is_up)
                row = Row(n, st.name, st.family, st.concurrency, times, down)
                rows.append(row)
                print(
                    f"  N={n:<4} {st.name:<12} median={row.median:7.3f}s  "
                    f"({row.throughput:7.1f} checks/s, down={down})",
                    flush=True,
                )
    return rows


def print_table(rows: list[Row]) -> None:
    seq = {r.n: r.median for r in rows if r.family == "sequential"}
    cols = [f"{'N':>5}", f"{'strategy':<12}", f"{'median, s':>9}", f"{'checks/s':>9}"]
    header = " | ".join([*cols, f"{'speedup':>8}", "down"])
    print("\n" + header + "\n" + "-" * len(header))
    for r in rows:
        speedup = seq.get(r.n, float("nan")) / r.median
        print(
            f"{r.n:>5} | {r.strategy:<12} | {r.median:>9.3f} | {r.throughput:>9.1f} | "
            f"{speedup:>7.1f}x | {r.down}"
        )


def save_csv(rows: list[Row], path: Path) -> None:
    seq = {r.n: r.median for r in rows if r.family == "sequential"}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "n", "strategy", "family", "concurrency", "median_s", "min_s", "max_s",
                "checks_per_s", "speedup_vs_sequential", "down_detected", "runs_s",
            ]
        )  # fmt: skip
        for r in rows:
            w.writerow(
                [
                    r.n, r.strategy, r.family, r.concurrency, f"{r.median:.4f}",
                    f"{min(r.times):.4f}", f"{max(r.times):.4f}", f"{r.throughput:.2f}",
                    f"{seq.get(r.n, float('nan')) / r.median:.2f}", r.down,
                    ";".join(f"{t:.4f}" for t in r.times),
                ]
            )  # fmt: skip


# Палитра (light): семейство стратегии = идентичность. Нейтральный серый — базовая линия.
COLORS = {"sequential": "#8a8a8a", "asyncio": "#257de0", "threads": "#f47230"}
TEXT, TEXT2, GRID = "#191919", "#666666", "#e6e6e6"


def save_chart(rows: list[Row], path: Path, levels: list[int]) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter, LogLocator

    seconds = FuncFormatter(lambda v, _pos: f"{v:g}")

    path.parent.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update(
        {
            "font.size": 10,
            "axes.edgecolor": GRID,
            "axes.labelcolor": TEXT2,
            "xtick.color": TEXT2,
            "ytick.color": TEXT2,
            "axes.titlecolor": TEXT,
        }
    )
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 5), gridspec_kw={"width_ratios": [1.2, 1]})

    # (1) Время vs N: базовая линия + лучшая (средняя) конкурентность каждого семейства.
    mid = levels[len(levels) // 2]
    shown = ["sequential", f"asyncio-{mid}", f"threads-{mid}"]
    sizes = sorted({r.n for r in rows})
    ends: list[tuple[float, float, str]] = []  # (x, y, подпись) — концы линий
    for name in shown:
        pts = sorted((r.n, r.median, r.family) for r in rows if r.strategy == name)
        if not pts:
            continue
        xs, ys, fam = [p[0] for p in pts], [p[1] for p in pts], pts[0][2]
        ax1.plot(xs, ys, color=COLORS[fam], linewidth=2, marker="o", markersize=7)
        ends.append((xs[-1], ys[-1], f"{name}  {ys[-1]:.2f} s"))
    # Разводим близкие подписи по вертикали (лог-шкала: сравниваем log10).
    ends.sort(key=lambda e: e[1])
    offsets = [0.0] * len(ends)
    for i in range(1, len(ends)):
        if math.log10(ends[i][1]) - math.log10(ends[i - 1][1]) < 0.08:
            offsets[i - 1] -= 6
            offsets[i] += 6
    for (x, y, label), dy in zip(ends, offsets, strict=True):
        ax1.annotate(
            label,
            (x, y),
            xytext=(8, dy),
            textcoords="offset points",
            va="center",
            color=TEXT,
            fontsize=9,
        )
    ax1.set_yscale("log")
    ax1.yaxis.set_major_locator(LogLocator(base=10, subs=(1.0, 2.0, 5.0)))
    ax1.yaxis.set_major_formatter(seconds)
    ax1.set_axisbelow(True)
    ax1.yaxis.set_minor_formatter(FuncFormatter(lambda v, _pos: ""))
    ax1.set_xticks(sizes)
    ax1.set_xlim(0, max(sizes) * 1.38)
    ax1.set_xlabel("Number of monitors (N)")
    ax1.set_ylabel("Wall time, s (median, log scale)")
    ax1.set_title("Time to check N monitors", loc="left", fontweight="bold")
    ax1.grid(True, which="major", color=GRID, linewidth=0.8)
    ax1.spines[["top", "right"]].set_visible(False)

    # (2) Все стратегии при максимальном N.
    n_max = max(sizes)
    sel = [r for r in rows if r.n == n_max]
    sel.sort(key=lambda r: r.median, reverse=True)
    ypos = list(range(len(sel)))
    ax2.barh(
        ypos,
        [r.median for r in sel],
        color=[COLORS[r.family] for r in sel],
        height=0.6,
        edgecolor="white",
        linewidth=2,
    )
    ax2.set_yticks(ypos, [r.strategy for r in sel], color=TEXT)
    seq = next((r.median for r in sel if r.family == "sequential"), None)
    for i, r in enumerate(sel):
        label = f"{r.median:.2f} s" + (f"  ×{seq / r.median:.0f}" if seq and r.median < seq else "")
        ax2.annotate(
            label,
            (r.median, i),
            xytext=(5, 0),
            textcoords="offset points",
            va="center",
            color=TEXT,
            fontsize=9,
        )
    ax2.set_xscale("log")
    ax2.xaxis.set_major_locator(LogLocator(base=10, subs=(1.0, 2.0, 5.0)))
    ax2.xaxis.set_major_formatter(seconds)
    ax2.xaxis.set_minor_formatter(FuncFormatter(lambda v, _pos: ""))
    ax2.set_axisbelow(True)
    ax2.set_xlim(right=max(r.median for r in sel) * 4)
    ax2.set_xlabel("Wall time, s (median, log scale)")
    ax2.set_title(f"All strategies at N = {n_max}", loc="left", fontweight="bold")
    ax2.grid(True, axis="x", color=GRID, linewidth=0.8)
    ax2.spines[["top", "right"]].set_visible(False)
    handles = [plt.Line2D([], [], color=c, linewidth=6) for c in COLORS.values()]
    ax2.legend(handles, list(COLORS), loc="upper right", frameon=False)

    fig.suptitle(
        "PulseWatch checker: sequential vs asyncio vs threads "
        "(mock targets, 100–200 ms latency, ~10% failing)",
        x=0.01,
        ha="left",
        color=TEXT,
        fontsize=11,
    )
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--sizes", type=int, nargs="+", default=[10, 50, 100, 200])
    p.add_argument("--concurrency", type=int, nargs="+", default=[10, 50, 100])
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--timeout", type=float, default=0.5, help="таймаут проверки, с")
    p.add_argument("--retries", type=int, default=0, help="повторы при сетевой ошибке")
    p.add_argument("--error-rate", type=float, default=0.05, help="доля ответов 500")
    p.add_argument("--hang-rate", type=float, default=0.05, help="доля «зависающих» целей")
    p.add_argument("--seed", type=int, default=SEED)
    p.add_argument(
        "--server-mode",
        choices=["process", "thread"],
        default="process",
        help="где запускать mock-сервер (process — честнее: нет конкуренции за GIL)",
    )
    p.add_argument("--quick", action="store_true", help="маленький прогон (CI): N=10,30, 1 повтор")
    p.add_argument("--out", type=Path, default=OUT_DIR, help="каталог для CSV и PNG")
    p.add_argument("--no-chart", action="store_true")
    p.add_argument(
        "--from-csv", type=Path, default=None, help="не мерить, а перерисовать график из CSV"
    )
    args = p.parse_args(argv)
    if args.quick:
        args.sizes, args.repeats, args.concurrency = [10, 30], 1, [10, 30]
    return args


def load_csv(path: Path) -> list[Row]:
    with path.open(encoding="utf-8") as f:
        return [
            Row(
                n=int(rec["n"]),
                strategy=rec["strategy"],
                family=rec["family"],
                concurrency=int(rec["concurrency"]),
                times=[float(t) for t in rec["runs_s"].split(";")],
                down=int(rec["down_detected"]),
            )
            for rec in csv.DictReader(f)
        ]


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.from_csv is not None:
        rows = load_csv(args.from_csv)
        print_table(rows)
        levels = sorted({r.concurrency for r in rows if r.family != "sequential"})
        png_path = args.from_csv.with_name(
            args.from_csv.stem.replace("results", "benchmark") + ".png"
        )
        save_chart(rows, png_path, levels)
        print(f"Chart: {png_path}")
        return 0
    started = time.perf_counter()
    rows = run_benchmark(args)
    print_table(rows)
    suffix = "_quick" if args.quick else ""  # быстрый прогон не затирает полный
    csv_path = args.out / f"results{suffix}.csv"
    save_csv(rows, csv_path)
    print(f"\nCSV:   {csv_path}")
    if not args.no_chart:
        png_path = args.out / f"benchmark{suffix}.png"
        save_chart(rows, png_path, args.concurrency)
        print(f"Chart: {png_path}")
    print(f"Total benchmark time: {time.perf_counter() - started:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
