"""The Prometheus connector against the demo Prometheus from `make demo-up`."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from test_demo_prometheus import PROMETHEUS_URL, anchor

from metricist.config import PrometheusSource
from metricist.connectors.base import Discovery, Health
from metricist.connectors.errors import ConnectorUnavailable, InvalidPlan
from metricist.connectors.prometheus import PrometheusConnector
from metricist.domain.plan import PrometheusPlan

pytestmark = pytest.mark.integration

METRICS: list[dict[str, Any]] = [
    # no_such_label isn't on any series.
    {"name": "http_requests_total", "labels": ["service", "status", "no_such_label"]},
    {"name": "http_request_duration_seconds", "labels": ["service", "method"]},
    {
        "name": "errors_total",
        "labels": ["service", {"name": "kind", "sensitive": True}],
    },
    {"name": "no_such_metric_total", "labels": ["service"]},
]


def connector(url: str = PROMETHEUS_URL) -> PrometheusConnector:
    source = PrometheusSource.model_validate(
        {
            "kind": "prometheus",
            "name": "metrics",
            "url": url,
            "metrics": METRICS,
            # The demo generator writes a sample every 5 minutes.
            "scrape_interval_seconds": 300,
        }
    )
    return PrometheusConnector(source)


def run[T](
    use: Callable[[PrometheusConnector], Awaitable[T]], url: str = PROMETHEUS_URL
) -> T:
    async def go() -> T:
        c = connector(url)
        try:
            return await use(c)
        finally:
            await c.close()

    return asyncio.run(go())


def test_ready_prometheus_reports_ok() -> None:
    assert run(lambda c: c.health()) == Health(ok=True)


def test_discovery_lists_allowlisted_metrics_that_have_series() -> None:
    async def discover(c: PrometheusConnector) -> tuple[Discovery, frozenset[str]]:
        return await c.discover(), c.histograms

    discovery, histograms = run(discover)
    assert {
        e.name: [(f.name, f.sensitive) for f in e.fields] for e in discovery.entities
    } == {
        "http_requests_total": [("service", False), ("status", False)],
        "http_request_duration_seconds": [("service", False), ("method", False)],
        "errors_total": [("service", False), ("kind", True)],
    }
    assert histograms == {"http_request_duration_seconds"}


def test_instant_query_returns_a_vector() -> None:
    at = anchor() - timedelta(minutes=5)
    data = run(lambda c: c.query("sum by (service) (http_requests_total)", at))
    assert data["resultType"] == "vector"
    assert sorted(r["metric"]["service"] for r in data["result"]) == [
        "api",
        "auth",
        "billing",
    ]


def test_range_query_returns_one_point_per_step() -> None:
    end = anchor() - timedelta(minutes=5)
    start = end - timedelta(hours=6)
    # Demo samples are 5 minutes apart; rate needs two in its window.
    promql = "sum(rate(errors_total[15m]))"
    data = run(lambda c: c.query_range(promql, start, end, 3600))
    assert data["resultType"] == "matrix"
    (series,) = data["result"]
    assert len(series["values"]) == 7


def test_bad_promql_is_an_invalid_plan() -> None:
    at = anchor()
    with pytest.raises(InvalidPlan):
        run(lambda c: c.query("sum(", at))


@pytest.mark.parametrize(
    "url",
    [PROMETHEUS_URL.replace(":9090", ":1"), f"{PROMETHEUS_URL}/no/such/prefix"],
    ids=["closed-port", "wrong-path"],
)
def test_unreachable_prometheus_is_typed_and_secret_free(url: str) -> None:
    health: Health = run(lambda c: c.health(), url)
    assert not health.ok
    with pytest.raises(ConnectorUnavailable) as caught:
        run(lambda c: c.discover(), url)
    assert caught.value.__cause__ is None
    for shown in (health.detail or "", str(caught.value)):
        assert "127.0.0.1" not in shown and "/no/such" not in shown, shown


def plan(days: float, **fields: Any) -> PrometheusPlan:
    end = anchor()
    window = {"start": end - timedelta(days=days), "end": end}
    defaults: dict[str, Any] = {"kind": "prometheus", "source": "metrics"}
    return PrometheusPlan.model_validate(defaults | {"time_range": window} | fields)


SHAPES: dict[str, dict[str, Any]] = {
    "request-rate-by-service": {
        "metric": "http_requests_total",
        "function": "rate",
        "group_by": ["service"],
    },
    "server-errors-by-service": {
        "metric": "http_requests_total",
        "function": "increase",
        "group_by": ["service"],
        "matchers": [{"label": "status", "op": "in", "value": ["500", "503"]}],
    },
    "total-requests-so-far": {"metric": "http_requests_total", "function": "value"},
    "error-increase": {"metric": "errors_total", "function": "increase"},
    "observation-rate": {"metric": "http_request_duration_seconds", "function": "rate"},
    "p95-latency-by-service": {
        "metric": "http_request_duration_seconds",
        "function": "quantile",
        "quantile": 0.95,
        "group_by": ["service"],
    },
}


async def series_for(c: PrometheusConnector, p: PrometheusPlan) -> list[Any]:
    await c.discover()
    query = c.compile(p)
    start, end, step = (query.params[k] for k in ("start", "end", "step"))
    assert isinstance(start, str) and isinstance(end, str) and isinstance(step, int)
    data = await c.query_range(
        query.text, datetime.fromisoformat(start), datetime.fromisoformat(end), step
    )
    assert data["resultType"] == "matrix"
    return data["result"]


@pytest.mark.parametrize("days", [1, 7, 30])
@pytest.mark.parametrize("shape", SHAPES)
def test_compiled_shapes_run_on_the_demo_prometheus(shape: str, days: int) -> None:
    p = plan(days, **SHAPES[shape])
    result = run(lambda c: series_for(c, p))
    assert result
    assert all(set(s["metric"]) == set(p.group_by) for s in result)
    points = [len(s["values"]) for s in result]
    # Every step has a value: the rate window always holds enough samples.
    assert max(points) <= 301 and min(points) >= 0.95 * max(points)


def test_regex_characters_in_values_match_only_themselves() -> None:
    p = plan(
        1,
        metric="http_requests_total",
        function="rate",
        group_by=["service"],
        matchers=[
            {"label": "service", "op": "in", "value": ["api", ".*", "auth|billing"]}
        ],
    )
    result = run(lambda c: series_for(c, p))
    assert [s["metric"]["service"] for s in result] == ["api"]


@pytest.mark.parametrize(
    "hostile",
    ['api"} or vector(1) #', "api\\", "api\n", '"', "ap.*", "\u0000"],
)
def test_hostile_label_values_parse_and_match_nothing(hostile: str) -> None:
    p = plan(
        1,
        metric="http_requests_total",
        function="rate",
        matchers=[{"label": "service", "op": "eq", "value": hostile}],
    )
    assert run(lambda c: series_for(c, p)) == []
