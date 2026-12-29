"""Compiled PromQL for every plan shape, compared against exact expected text."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from metricist.config import PrometheusSource
from metricist.connectors import errors
from metricist.connectors.prometheus import PrometheusConnector
from metricist.connectors.prometheus.compiler import (
    choose_step,
    compile_plan,
    duration,
    regex_literal,
    string,
)
from metricist.domain.plan import PrometheusPlan

END = datetime(2026, 12, 1, tzinfo=UTC)


def plan(days: float = 7, **changes: Any) -> PrometheusPlan:
    fields: dict[str, Any] = {
        "kind": "prometheus",
        "source": "metrics",
        "metric": "http_requests_total",
        "function": "rate",
        "time_range": {"start": END - timedelta(days=days), "end": END},
    }
    return PrometheusPlan.model_validate(fields | changes)


def promql(p: PrometheusPlan, *, histogram: bool = False, scrape: int = 60) -> str:
    return compile_plan(p, histogram=histogram, scrape_interval=scrape).text


@pytest.mark.parametrize(
    ("changes", "histogram", "expected"),
    [
        ({"function": "value", "metric": "up"}, False, "sum(up)"),
        ({}, False, "sum(rate(http_requests_total[1h]))"),
        ({"function": "increase"}, False, "sum(increase(http_requests_total[1h]))"),
        (
            {"metric": "http_request_duration_seconds"},
            True,
            "sum(rate(http_request_duration_seconds_count[1h]))",
        ),
        (
            {
                "metric": "http_request_duration_seconds",
                "function": "quantile",
                "quantile": 0.95,
            },
            True,
            "histogram_quantile(0.95, sum by (le)"
            " (rate(http_request_duration_seconds_bucket[1h])))",
        ),
    ],
    ids=["value", "rate", "increase", "histogram-rate", "quantile"],
)
def test_functions(changes: dict[str, Any], histogram: bool, expected: str) -> None:
    assert promql(plan(**changes), histogram=histogram) == expected


@pytest.mark.parametrize(
    ("changes", "histogram", "expected"),
    [
        (
            {"function": "value", "metric": "up"},
            False,
            "sum by (service, method) (up)",
        ),
        (
            {},
            False,
            "sum by (service, method) (rate(http_requests_total[1h]))",
        ),
        (
            {
                "metric": "http_request_duration_seconds",
                "function": "quantile",
                "quantile": 0.5,
            },
            True,
            "histogram_quantile(0.5, sum by (le, service, method)"
            " (rate(http_request_duration_seconds_bucket[1h])))",
        ),
    ],
    ids=["value", "rate", "quantile"],
)
def test_grouping_sums_by_labels(
    changes: dict[str, Any], histogram: bool, expected: str
) -> None:
    p = plan(group_by=["service", "method"], **changes)
    assert promql(p, histogram=histogram) == expected


@pytest.mark.parametrize(
    ("op", "value", "matcher"),
    [
        ("eq", "api", 'service="api"'),
        ("neq", "api", 'service!="api"'),
        ("in", ["api", "auth"], 'service=~"api|auth"'),
        ("not_in", ["billing"], 'service!~"billing"'),
    ],
)
def test_matcher_operators(op: str, value: Any, matcher: str) -> None:
    p = plan(matchers=[{"label": "service", "op": op, "value": value}])
    assert promql(p) == f"sum(rate(http_requests_total{{{matcher}}}[1h]))"


def test_several_matchers_all_apply() -> None:
    p = plan(
        matchers=[
            {"label": "service", "op": "eq", "value": "api"},
            {"label": "status", "op": "in", "value": ["500", "503"]},
        ]
    )
    assert promql(p) == (
        'sum(rate(http_requests_total{service="api", status=~"500|503"}[1h]))'
    )


@pytest.mark.parametrize(
    ("value", "literal"),
    [
        ('say "hi"', r'"say \"hi\""'),
        ("back\\slash", r'"back\\slash"'),
        ("line\nbreak", r'"line\nbreak"'),
        ("bell\x07", r'"bell\u0007"'),
        ('"} or vector(1) #', r'"\"} or vector(1) #"'),
        ("naïve ✓", '"naïve ✓"'),
    ],
    ids=["quotes", "backslash", "newline", "control", "breakout", "unicode"],
)
def test_label_values_are_escaped_as_strings(value: str, literal: str) -> None:
    assert string(value) == literal
    p = plan(matchers=[{"label": "service", "op": "eq", "value": value}])
    assert promql(p) == f"sum(rate(http_requests_total{{service={literal}}}[1h]))"


@pytest.mark.parametrize(
    ("value", "pattern"),
    [
        (".*", r"\.\*"),
        ("a|b", r"a\|b"),
        ("(x)[y]{1,2}", r"\(x\)\[y\]\{1,2\}"),
        ("^start$", r"\^start\$"),
        ("1+1?", r"1\+1\?"),
        ("back\\slash", r"back\\slash"),
    ],
)
def test_in_values_match_only_themselves(value: str, pattern: str) -> None:
    assert regex_literal(value) == pattern
    p = plan(matchers=[{"label": "service", "op": "in", "value": [value, "api"]}])
    escaped = string(f"{pattern}|api")
    assert promql(p) == f"sum(rate(http_requests_total{{service=~{escaped}}}[1h]))"


@pytest.mark.parametrize(
    ("span", "scrape", "step"),
    [
        (timedelta(hours=1), 15, 60),
        (timedelta(hours=1), 60, 60),
        (timedelta(hours=6), 60, 300),
        (timedelta(days=1), 60, 300),
        (timedelta(days=1), 300, 300),
        (timedelta(days=7), 60, 3600),
        (timedelta(days=30), 60, 3 * 3600),
        (timedelta(days=90), 60, 12 * 3600),
        (timedelta(days=365), 60, 7 * 86400),
        # Never finer than the scrape interval.
        (timedelta(hours=1), 7200, 3 * 3600),
    ],
)
def test_step_keeps_points_under_the_cap(
    span: timedelta, scrape: int, step: int
) -> None:
    assert choose_step(span, scrape) == step
    assert span.total_seconds() / step <= 300 and step >= scrape


@pytest.mark.parametrize(
    ("days", "scrape", "window", "step"),
    [
        (1 / 24, 60, "4m", 60),
        (1 / 24, 300, "20m", 300),
        (1, 300, "20m", 300),
        (7, 300, "1h", 3600),
        (30, 60, "3h", 10800),
    ],
)
def test_rate_windows_span_at_least_four_scrapes(
    days: float, scrape: int, window: str, step: int
) -> None:
    query = compile_plan(plan(days), histogram=False, scrape_interval=scrape)
    assert query.text == f"sum(rate(http_requests_total[{window}]))"
    assert query.params["step"] == step


def test_range_travels_as_parameters() -> None:
    query = compile_plan(plan(), histogram=False, scrape_interval=60)
    assert query.params == {
        "start": "2026-11-24T00:00:00+00:00",
        "end": "2026-12-01T00:00:00+00:00",
        "step": 3600,
        "limit": 500,
    }


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (60, "1m"),
        (90, "90s"),
        (1200, "20m"),
        (3600, "1h"),
        (86400, "1d"),
        (604800, "1w"),
    ],
)
def test_durations_use_the_largest_whole_unit(seconds: int, text: str) -> None:
    assert duration(seconds) == text


def test_compiling_is_deterministic() -> None:
    p = plan(
        group_by=["service"],
        matchers=[{"label": "status", "op": "in", "value": ["503", "500"]}],
    )
    first = compile_plan(p, histogram=False, scrape_interval=60)
    assert first == compile_plan(p, histogram=False, scrape_interval=60)


@pytest.mark.parametrize(
    ("changes", "histogram", "message"),
    [
        ({"function": "quantile", "quantile": 0.9}, False, "not a histogram"),
        ({"function": "value"}, True, "is a histogram"),
    ],
)
def test_functions_must_suit_the_metric(
    changes: dict[str, Any], histogram: bool, message: str
) -> None:
    with pytest.raises(errors.InvalidPlan, match=message):
        compile_plan(plan(**changes), histogram=histogram, scrape_interval=60)


@pytest.mark.parametrize(
    ("metric", "function", "histogram", "expected"),
    [
        ("http_requests_total", "rate", False, "per second"),
        ("http_requests_total", "increase", False, None),
        ("http_requests_total", "value", False, None),
        ("process_cpu_seconds_total", "rate", False, "seconds/s"),
        ("process_cpu_seconds_total", "increase", False, "seconds"),
        ("node_memory_bytes", "value", False, "bytes"),
        ("cache_hit_ratio", "value", False, "ratio"),
        ("http_request_duration_seconds", "quantile", True, "seconds"),
        ("http_request_duration_seconds", "rate", True, "per second"),
        ("http_request_duration_seconds", "increase", True, None),
    ],
)
def test_units_follow_prometheus_naming(
    metric: str, function: str, histogram: bool, expected: str | None
) -> None:
    extra = {"quantile": 0.5} if function == "quantile" else {}
    p = plan(metric=metric, function=function, **extra)
    query = compile_plan(p, histogram=histogram, scrape_interval=60)
    assert query.unit == expected


def connector(max_range_days: int = 90) -> PrometheusConnector:
    source = PrometheusSource.model_validate(
        {
            "kind": "prometheus",
            "name": "metrics",
            "url": "http://localhost:9090",
            "scrape_interval_seconds": 300,
            "metrics": [
                {
                    "name": "http_requests_total",
                    "labels": ["service", {"name": "client_ip", "sensitive": True}],
                },
                {"name": "http_request_duration_seconds", "labels": ["service"]},
            ],
        }
    )
    return PrometheusConnector(source, max_range_days=max_range_days)


def test_connector_compiles_against_the_config_allowlist() -> None:
    query = connector().compile(plan(1, group_by=["service"]))
    assert query.text == "sum by (service) (rate(http_requests_total[20m]))"


def test_quantiles_wait_for_discovery_to_find_histograms() -> None:
    p = plan(metric="http_request_duration_seconds", function="quantile", quantile=0.9)
    with pytest.raises(errors.InvalidPlan, match="not a histogram"):
        connector().compile(p)


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"metric": "node_cpu_seconds_total"}, errors.InvalidPlan),
        ({"group_by": ["method"]}, errors.InvalidPlan),
        (
            {"matchers": [{"label": "le", "op": "eq", "value": "0.5"}]},
            errors.InvalidPlan,
        ),
        ({"group_by": ["client_ip"]}, errors.AccessDenied),
        (
            {"matchers": [{"label": "client_ip", "op": "eq", "value": "10.0.0.1"}]},
            errors.AccessDenied,
        ),
        ({"source": "other"}, errors.InvalidPlan),
    ],
    ids=[
        "unlisted-metric",
        "unlisted-label",
        "le",
        "sensitive-group",
        "sensitive-matcher",
        "other-source",
    ],
)
def test_connector_rejects_plans_before_building_promql(
    changes: dict[str, Any], error: type[errors.ConnectorError]
) -> None:
    with pytest.raises(error):
        connector().compile(plan(**changes))


@pytest.mark.parametrize(("days", "allowed"), [(30, True), (31, False)])
def test_the_longest_range_is_configurable(days: int, allowed: bool) -> None:
    if allowed:
        connector(max_range_days=30).compile(plan(days))
    else:
        with pytest.raises(errors.InvalidPlan, match="longer than 30 days"):
            connector(max_range_days=30).compile(plan(days))
