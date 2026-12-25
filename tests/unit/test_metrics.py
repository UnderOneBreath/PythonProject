"""Собственная реализация метрик в формате Prometheus."""

from __future__ import annotations

import threading

import pytest

from app.core.metrics import DEFAULT_BUCKETS, MetricsRegistry, metrics


@pytest.fixture
def registry() -> MetricsRegistry:
    return MetricsRegistry()


def test_empty_registry_renders_empty_string(registry: MetricsRegistry) -> None:
    assert registry.render() == ""


def test_counter_render_format(registry: MetricsRegistry) -> None:
    registry.describe("app_requests_total", "counter", "Total requests")
    registry.inc("app_requests_total", {"method": "GET", "code": "200"})
    registry.inc("app_requests_total", {"code": "200", "method": "GET"}, value=2)
    text = registry.render()
    assert "# HELP app_requests_total Total requests\n" in text
    assert "# TYPE app_requests_total counter\n" in text
    # метки сортируются по имени, значения-целые без «.0»
    assert 'app_requests_total{code="200",method="GET"} 3\n' in text
    assert registry.get_value("app_requests_total", {"method": "GET", "code": "200"}) == 3


def test_counter_without_labels_and_float_value(registry: MetricsRegistry) -> None:
    registry.inc("bytes_total", value=1.5)
    assert "bytes_total 1.5\n" in registry.render()


def test_counter_cannot_decrease(registry: MetricsRegistry) -> None:
    with pytest.raises(ValueError):
        registry.inc("c_total", value=-1)


def test_gauge_set_and_overwrite(registry: MetricsRegistry) -> None:
    registry.describe("things_down", "gauge", "Down things")
    registry.set_gauge("things_down", 5)
    registry.set_gauge("things_down", 2)
    text = registry.render()
    assert "# TYPE things_down gauge" in text
    assert "things_down 2\n" in text
    assert registry.get_value("things_down") == 2.0


def test_histogram_render_is_cumulative(registry: MetricsRegistry) -> None:
    registry.describe("latency_seconds", "histogram", "Latency", buckets=[0.1, 1.0])
    for value in (0.05, 0.1, 0.5, 3.0):
        registry.observe("latency_seconds", value, {"path": "/x"})
    lines = registry.render().splitlines()
    assert "# TYPE latency_seconds histogram" in lines
    assert 'latency_seconds_bucket{path="/x",le="0.1"} 2' in lines  # 0.05 и 0.1 (le = ≤)
    assert 'latency_seconds_bucket{path="/x",le="1"} 3' in lines
    assert 'latency_seconds_bucket{path="/x",le="+Inf"} 4' in lines
    assert 'latency_seconds_sum{path="/x"} 3.65' in lines
    assert 'latency_seconds_count{path="/x"} 4' in lines
    assert registry.get_value("latency_seconds", {"path": "/x"}) == 4.0
    assert registry.get_value("latency_seconds", {"path": "/other"}) is None


def test_histogram_default_buckets(registry: MetricsRegistry) -> None:
    registry.observe("h_seconds", 0.2)
    text = registry.render()
    assert text.count("h_seconds_bucket") == len(DEFAULT_BUCKETS) + 1


def test_label_value_escaping(registry: MetricsRegistry) -> None:
    registry.inc("esc_total", {"path": 'a"b\\c\nd'})
    assert 'esc_total{path="a\\"b\\\\c\\nd"} 1' in registry.render()


def test_help_escaping(registry: MetricsRegistry) -> None:
    registry.describe("h_total", "counter", "line1\nline2 \\ end")
    assert "# HELP h_total line1\\nline2 \\\\ end" in registry.render()


@pytest.mark.parametrize("bad_label", ["1abc", "with-dash", "le"])
def test_invalid_label_name_rejected(registry: MetricsRegistry, bad_label: str) -> None:
    with pytest.raises(ValueError):
        registry.inc("x_total", {bad_label: "v"})


def test_invalid_metric_name_rejected(registry: MetricsRegistry) -> None:
    with pytest.raises(ValueError):
        registry.inc("bad-name")
    with pytest.raises(ValueError):
        registry.describe("bad name", "counter", "x")


def test_type_conflict_rejected(registry: MetricsRegistry) -> None:
    registry.inc("mixed")
    with pytest.raises(ValueError):
        registry.set_gauge("mixed", 1)
    with pytest.raises(ValueError):
        registry.describe("mixed", "gauge", "now a gauge?")


def test_describe_twice_updates_help(registry: MetricsRegistry) -> None:
    registry.describe("d_total", "counter", "old")
    registry.describe("d_total", "counter", "new")
    assert "# HELP d_total new" in registry.render()


def test_redescribe_histogram_changes_buckets_only_before_data(
    registry: MetricsRegistry,
) -> None:
    registry.describe("b_seconds", "histogram", "h")
    registry.describe("b_seconds", "histogram", "h", buckets=[2.0, 1.0])
    registry.observe("b_seconds", 1.5)
    registry.describe("b_seconds", "histogram", "h", buckets=[5.0])  # данные уже есть — игнор
    lines = registry.render().splitlines()
    assert 'b_seconds_bucket{le="1"} 0' in lines
    assert 'b_seconds_bucket{le="2"} 1' in lines
    assert not any('le="5"' in line for line in lines)


def test_special_float_values(registry: MetricsRegistry) -> None:
    registry.set_gauge("g_inf", float("inf"))
    registry.set_gauge("g_ninf", float("-inf"))
    registry.set_gauge("g_nan", float("nan"))
    text = registry.render()
    assert "g_inf +Inf" in text
    assert "g_ninf -Inf" in text
    assert "g_nan NaN" in text


def test_reset_clears_values_but_keeps_descriptions(registry: MetricsRegistry) -> None:
    registry.describe("r_total", "counter", "Kept")
    registry.inc("r_total")
    registry.observe("r_seconds", 1.0)
    registry.reset()
    text = registry.render()
    assert "# HELP r_total Kept" in text
    assert "r_total 1" not in text
    assert registry.get_value("r_total") is None
    assert registry.get_value("missing_metric") is None


def test_global_registry_has_default_metrics() -> None:
    text = metrics.render()
    for name in (
        "pulsewatch_http_requests_total",
        "pulsewatch_http_request_duration_seconds",
        "pulsewatch_checks_total",
        "pulsewatch_check_duration_seconds",
        "pulsewatch_monitors_down",
    ):
        assert f"# TYPE {name} " in text


def test_thread_safety_smoke(registry: MetricsRegistry) -> None:
    threads_count, per_thread = 8, 2_000

    def worker() -> None:
        for _ in range(per_thread):
            registry.inc("concurrent_total", {"kind": "a"})
            registry.observe("concurrent_seconds", 0.01)

    threads = [threading.Thread(target=worker) for _ in range(threads_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    expected = threads_count * per_thread
    assert registry.get_value("concurrent_total", {"kind": "a"}) == expected
    assert registry.get_value("concurrent_seconds") == expected
    assert f"concurrent_seconds_count {expected}" in registry.render()
