"""Минимальная потокобезопасная реализация метрик в текстовом формате Prometheus.

Без внешних зависимостей: счётчики (counter), датчики (gauge) и гистограммы (histogram).
Формат вывода — Prometheus text exposition format 0.0.4::

    # HELP pulsewatch_checks_total Количество выполненных проверок
    # TYPE pulsewatch_checks_total counter
    pulsewatch_checks_total{result="up"} 42

Пример::

    from app.core.metrics import metrics
    metrics.inc("pulsewatch_checks_total", {"result": "up"})
    metrics.observe("pulsewatch_check_duration_seconds", 0.123)
    metrics.set_gauge("pulsewatch_monitors_down", 3)
    print(metrics.render())
"""

from __future__ import annotations

import bisect
import math
import re
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal

__all__ = ["CONTENT_TYPE", "DEFAULT_BUCKETS", "MetricsRegistry", "metrics"]

MetricType = Literal["counter", "gauge", "histogram"]
LabelKey = tuple[tuple[str, str], ...]

#: Заголовок Content-Type для ответа /metrics.
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

#: Бакеты по умолчанию (секунды): от 5 мс до 10 с.
DEFAULT_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

_NAME_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_LABEL_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _escape_help(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _format_value(value: float) -> str:
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if math.isnan(value):
        return "NaN"
    if value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return repr(value)


def _format_labels(key: LabelKey, extra: tuple[str, str] | None = None) -> str:
    items = list(key)
    if extra is not None:
        items.append(extra)
    if not items:
        return ""
    inner = ",".join(f'{k}="{_escape_label_value(v)}"' for k, v in items)
    return "{" + inner + "}"


def _label_key(labels: dict[str, str] | None) -> LabelKey:
    if not labels:
        return ()
    for name in labels:
        if not _LABEL_RE.match(name) or name == "le":
            raise ValueError(f"Invalid label name: {name!r}")
    return tuple(sorted((k, str(v)) for k, v in labels.items()))


@dataclass
class _Histogram:
    buckets: tuple[float, ...]
    counts: list[int] = field(default_factory=list)  # НЕ кумулятивные, по бакетам + «+Inf»
    total: float = 0.0
    count: int = 0

    def __post_init__(self) -> None:
        if not self.counts:
            self.counts = [0] * (len(self.buckets) + 1)

    def observe(self, value: float) -> None:
        # bisect_left: значение, равное границе, попадает в этот бакет (le = less or equal).
        self.counts[bisect.bisect_left(self.buckets, value)] += 1
        self.total += value
        self.count += 1


@dataclass
class _Metric:
    name: str
    type: MetricType
    help: str
    buckets: tuple[float, ...] = DEFAULT_BUCKETS
    values: dict[LabelKey, float] = field(default_factory=dict)
    histograms: dict[LabelKey, _Histogram] = field(default_factory=dict)


class MetricsRegistry:
    """Реестр метрик. Все операции защищены ``threading.Lock``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._metrics: dict[str, _Metric] = {}

    # ---------- регистрация ----------
    def describe(
        self,
        name: str,
        type_: MetricType,
        help_text: str,
        buckets: Sequence[float] | None = None,
    ) -> None:
        """Зарегистрировать метрику (тип, описание, бакеты). Повторный вызов обновляет описание."""
        if not _NAME_RE.match(name):
            raise ValueError(f"Invalid metric name: {name!r}")
        b = tuple(sorted(float(x) for x in buckets)) if buckets else DEFAULT_BUCKETS
        with self._lock:
            existing = self._metrics.get(name)
            if existing is not None:
                if existing.type != type_:
                    raise ValueError(f"Metric {name!r} already registered as {existing.type}")
                existing.help = help_text
                if buckets and not existing.histograms:
                    existing.buckets = b
                return
            self._metrics[name] = _Metric(name=name, type=type_, help=help_text, buckets=b)

    def _get(self, name: str, type_: MetricType) -> _Metric:
        """Найти/создать метрику. Вызывать под ``self._lock``."""
        metric = self._metrics.get(name)
        if metric is None:
            if not _NAME_RE.match(name):
                raise ValueError(f"Invalid metric name: {name!r}")
            metric = _Metric(name=name, type=type_, help=name)
            self._metrics[name] = metric
        elif metric.type != type_:
            raise ValueError(f"Metric {name!r} is a {metric.type}, not a {type_}")
        return metric

    # ---------- запись ----------
    def inc(self, name: str, labels: dict[str, str] | None = None, value: float = 1.0) -> None:
        """Увеличить счётчик (counter). ``value`` должен быть неотрицательным."""
        if value < 0:
            raise ValueError("Counter can only increase")
        key = _label_key(labels)
        with self._lock:
            metric = self._get(name, "counter")
            metric.values[key] = metric.values.get(key, 0.0) + value

    def set_gauge(self, name: str, value: float, labels: dict[str, str] | None = None) -> None:
        """Установить значение датчика (gauge)."""
        key = _label_key(labels)
        with self._lock:
            self._get(name, "gauge").values[key] = float(value)

    def observe(self, name: str, value: float, labels: dict[str, str] | None = None) -> None:
        """Добавить наблюдение в гистограмму."""
        key = _label_key(labels)
        with self._lock:
            metric = self._get(name, "histogram")
            hist = metric.histograms.get(key)
            if hist is None:
                hist = metric.histograms[key] = _Histogram(buckets=metric.buckets)
            hist.observe(float(value))

    # ---------- чтение ----------
    def get_value(self, name: str, labels: dict[str, str] | None = None) -> float | None:
        """Текущее значение counter/gauge (для тестов и отладки); для histogram — count."""
        key = _label_key(labels)
        with self._lock:
            metric = self._metrics.get(name)
            if metric is None:
                return None
            if metric.type == "histogram":
                hist = metric.histograms.get(key)
                return float(hist.count) if hist else None
            return metric.values.get(key)

    def render(self) -> str:
        """Сериализовать все метрики в текстовый формат Prometheus."""
        lines: list[str] = []
        with self._lock:
            for name in sorted(self._metrics):
                metric = self._metrics[name]
                lines.append(f"# HELP {name} {_escape_help(metric.help)}")
                lines.append(f"# TYPE {name} {metric.type}")
                if metric.type == "histogram":
                    lines.extend(self._render_histogram(metric))
                else:
                    for key in sorted(metric.values):
                        lines.append(
                            f"{name}{_format_labels(key)} {_format_value(metric.values[key])}"
                        )
        return "\n".join(lines) + "\n" if lines else ""

    @staticmethod
    def _render_histogram(metric: _Metric) -> Iterable[str]:
        name = metric.name
        for key in sorted(metric.histograms):
            hist = metric.histograms[key]
            cumulative = 0
            for bound, cnt in zip(hist.buckets, hist.counts, strict=False):
                cumulative += cnt
                le = ("le", _format_value(bound))
                yield f"{name}_bucket{_format_labels(key, le)} {cumulative}"
            yield f"{name}_bucket{_format_labels(key, ('le', '+Inf'))} {hist.count}"
            yield f"{name}_sum{_format_labels(key)} {_format_value(hist.total)}"
            yield f"{name}_count{_format_labels(key)} {hist.count}"

    def reset(self) -> None:
        """Сбросить все значения (описания метрик сохраняются). Для тестов."""
        with self._lock:
            for metric in self._metrics.values():
                metric.values.clear()
                metric.histograms.clear()


def _register_defaults(registry: MetricsRegistry) -> None:
    registry.describe(
        "pulsewatch_http_requests_total", "counter", "Total HTTP requests handled by the API"
    )
    registry.describe(
        "pulsewatch_http_request_duration_seconds",
        "histogram",
        "API request latency in seconds",
    )
    registry.describe("pulsewatch_checks_total", "counter", "Total monitor checks performed")
    registry.describe(
        "pulsewatch_check_duration_seconds",
        "histogram",
        "Monitor check duration in seconds (including retries)",
    )
    registry.describe(
        "pulsewatch_monitors_down", "gauge", "Number of active monitors currently down"
    )


#: Глобальный реестр метрик приложения.
metrics = MetricsRegistry()
_register_defaults(metrics)
