"""Prometheus client, health and discovery against a mock transport."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest

from metricist.config import PrometheusSource
from metricist.connectors import errors
from metricist.connectors.base import Health
from metricist.connectors.prometheus import PrometheusConnector
from metricist.connectors.prometheus.connector import server_timeout

SECRET = "changeme-local-only"
URL = f"http://metricist:{SECRET}@prom.internal:9090"

SERIES: dict[str, set[str]] = {
    "http_requests_total": {"__name__", "service", "method", "status"},
    "http_request_duration_seconds_bucket": {"__name__", "service", "le"},
}

Handler = Callable[[httpx2.Request], httpx2.Response]


def ok(data: Any) -> httpx2.Response:
    return httpx2.Response(200, json={"status": "success", "data": data})


def fake_prometheus(request: httpx2.Request) -> httpx2.Response:
    if request.url.path == "/-/ready":
        return httpx2.Response(200, text="Prometheus Server is Ready.")
    selectors = request.url.params.get_list("match[]")
    if request.url.path == "/api/v1/labels":
        found = set[str]().union(*(SERIES.get(s, set()) for s in selectors))
        return ok(sorted(found))
    if request.url.path == "/api/v1/series":
        return ok([{"__name__": s} for s in selectors if s in SERIES])
    if request.url.path in ("/api/v1/query", "/api/v1/query_range"):
        return ok(
            {"resultType": "vector", "result": [], "params": dict(request.url.params)}
        )
    return httpx2.Response(404)


def connector(handler: Handler = fake_prometheus) -> PrometheusConnector:
    source = PrometheusSource.model_validate(
        {
            "kind": "prometheus",
            "name": "metrics",
            "url": URL,
            "metrics": [
                {
                    "name": "http_requests_total",
                    "labels": [
                        "service",
                        "status",
                        "region",
                        {"name": "method", "sensitive": True},
                    ],
                },
                # le belongs to the histogram's buckets, not to questions.
                {"name": "http_request_duration_seconds", "labels": ["service", "le"]},
                {"name": "errors_total", "labels": ["service"]},
            ],
        }
    )
    return PrometheusConnector(source, transport=httpx2.MockTransport(handler))


def run[T](
    use: Callable[[PrometheusConnector], Awaitable[T]],
    handler: Handler = fake_prometheus,
) -> T:
    async def go() -> T:
        c = connector(handler)
        try:
            return await use(c)
        finally:
            await c.close()

    return asyncio.run(go())


def test_capabilities_use_prometheus_functions() -> None:
    caps = connector().capabilities()
    assert caps.kind == "prometheus" and "rate" in caps.operations


def test_ready_prometheus_is_healthy() -> None:
    assert run(lambda c: c.health()) == Health(ok=True)


def test_discovery_keeps_configured_metrics_and_labels_that_exist() -> None:
    async def discover(c: PrometheusConnector) -> Any:
        return await c.discover(), c.histograms

    discovery, histograms = run(discover)
    assert [e.name for e in discovery.entities] == [
        "http_requests_total",
        "http_request_duration_seconds",
    ]
    counter, histogram = discovery.entities
    # region isn't on any series; le and __name__ are never offered.
    assert [(f.name, f.sensitive) for f in counter.fields] == [
        ("service", False),
        ("status", False),
        ("method", True),
    ]
    assert [f.name for f in histogram.fields] == ["service"]
    assert histograms == {"http_request_duration_seconds"}


def test_queries_send_a_server_side_timeout() -> None:
    at = datetime(2026, 11, 30, tzinfo=UTC)

    async def both(c: PrometheusConnector) -> tuple[Any, Any]:
        instant = await c.query("up", at, timeout=5)
        ranged = await c.query_range("up", at.replace(day=29), at, 300, timeout=5)
        return instant["params"], ranged["params"]

    instant, ranged = run(both)
    assert instant == {"query": "up", "time": at.isoformat(), "timeout": "5000ms"}
    assert ranged["step"] == "300s" and ranged["timeout"] == "5000ms"
    assert ranged["start"] == "2026-11-29T00:00:00+00:00"


def respond(status: int, body: Any = None) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if isinstance(body, str):
            return httpx2.Response(status, text=body)
        return httpx2.Response(status, json=body)

    return handler


def error(error_type: str, message: str) -> dict[str, str]:
    return {"status": "error", "errorType": error_type, "error": message}


def raises(exception: Exception) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise exception

    return handler


FAILURES: dict[str, tuple[Handler, type[errors.ConnectorError]]] = {
    "client-timeout": (raises(httpx2.ReadTimeout("slow")), errors.ConnectorTimeout),
    "refused": (
        raises(httpx2.ConnectError(f"refused {URL}")),
        errors.ConnectorUnavailable,
    ),
    "server-timeout": (
        respond(503, error("timeout", "query timed out")),
        errors.ConnectorTimeout,
    ),
    "gateway-timeout": (respond(504, "gateway timeout"), errors.ConnectorTimeout),
    "too-many-samples": (
        respond(
            422,
            error(
                "execution", "query processing would load too many samples into memory"
            ),
        ),
        errors.ResultTooLarge,
    ),
    "unauthorized": (respond(401, "unauthorized"), errors.AccessDenied),
    "forbidden": (respond(403, "forbidden"), errors.AccessDenied),
    "bad-query": (
        respond(400, error("bad_data", f"parse error near {SECRET}")),
        errors.InvalidPlan,
    ),
    "server-error": (respond(500, "boom"), errors.ConnectorUnavailable),
    "redirect": (respond(302, "elsewhere"), errors.ConnectorUnavailable),
    "not-json": (respond(200, "<html>proxy login</html>"), errors.ConnectorUnavailable),
    "not-success": (respond(200, {"status": "error"}), errors.ConnectorUnavailable),
}


@pytest.mark.parametrize("failure", FAILURES)
def test_failures_are_typed_and_secret_free(failure: str) -> None:
    handler, expected = FAILURES[failure]
    at = datetime(2026, 11, 30, tzinfo=UTC)
    with pytest.raises(expected) as caught:
        run(lambda c: c.query("up", at), handler)
    # Neither the cause nor the context, which can hold the URL, is kept.
    shown_error = caught.value
    assert shown_error.__cause__ is None
    assert shown_error.__context__ is None or shown_error.__suppress_context__
    health: Health = run(lambda c: c.health(), handler)
    for shown in (str(caught.value), health.detail or ""):
        assert not any(
            leak in shown for leak in (SECRET, "prom.internal", "metricist:")
        ), shown


def test_unhealthy_prometheus_reports_why_without_raising() -> None:
    health: Health = run(lambda c: c.health(), respond(503, "not ready"))
    assert not health.ok and health.detail == "Prometheus returned an error"


def test_redirects_are_not_followed() -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.host)
        return httpx2.Response(302, headers={"Location": "http://elsewhere.example/"})

    with pytest.raises(errors.ConnectorUnavailable):
        run(lambda c: c.query("up", datetime(2026, 11, 30, tzinfo=UTC)), handler)
    assert seen == ["prom.internal"]


def test_discovery_errors_are_typed() -> None:
    with pytest.raises(errors.ConnectorUnavailable):
        run(lambda c: c.discover(), raises(httpx2.ConnectError("refused")))


def test_requests_carry_no_plan_text_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    at = datetime(2026, 11, 30, tzinfo=UTC)
    with pytest.raises(errors.InvalidPlan):
        run(
            lambda c: c.query('up{x="private"}', at),
            respond(400, error("bad_data", 'bad: up{x="private"}')),
        )
    assert "private" not in json.dumps(
        [r.__dict__ for r in caplog.records], default=str
    )


@pytest.mark.parametrize(
    ("seconds", "duration"), [(30, "30000ms"), (0.05, "50ms"), (0.0001, "1ms")]
)
def test_server_timeouts_are_whole_milliseconds(seconds: float, duration: str) -> None:
    assert server_timeout(seconds) == duration
