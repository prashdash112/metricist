"""Checks the demo Prometheus backfilled by `make demo-up`."""

import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Any

import pytest
from test_demo_postgres import ADMIN_DSN, TEST_ANCHOR, fetchrow

pytestmark = pytest.mark.integration

PROMETHEUS_URL = os.environ.get(
    "METRICIST_DEMO_PROMETHEUS_URL", "http://127.0.0.1:9090"
)
STEP = timedelta(minutes=5)

# Totals at the last sample. Like the Postgres fingerprints, they hold
# only for TEST_ANCHOR. Update them only when the generator is changed on
# purpose.
EXPECTED_TOTALS = {
    "errors_total": 2_216_713,
    'http_request_duration_seconds_bucket{le="0.25"}': 403_716_315,
    "http_requests_total": 434_092_319,
}


def api(path: str, **params: str) -> Any:
    url = f"{PROMETHEUS_URL}/api/v1/{path}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=10) as response:
        body = json.load(response)
    assert body["status"] == "success", body
    return body["data"]


def query(promql: str, at: datetime) -> list[Any]:
    return api("query", query=promql, time=str(at.timestamp()))["result"]


def scalar(promql: str, at: datetime) -> float:
    result = query(promql, at)
    assert len(result) == 1, result
    return float(result[0]["value"][1])


def anchor() -> datetime:
    (value,) = fetchrow("SELECT anchor FROM meta.seed", ADMIN_DSN)
    return value


def incident(name: str) -> tuple[datetime, datetime]:
    starts_at, ends_at = fetchrow(
        f"SELECT starts_at, ends_at FROM meta.incidents WHERE name = '{name}'",
        ADMIN_DSN,
    )
    return starts_at, ends_at


def test_seeded_for_the_same_anchor_as_postgres() -> None:
    t0 = anchor()
    assert scalar("demo_seed_anchor_timestamp_seconds", t0 - STEP) == t0.timestamp()


def test_quarter_long_range_query_returns_data() -> None:
    t0 = anchor()
    data = api(
        "query_range",
        query="sum(rate(http_requests_total[1h]))",
        start=str((t0 - timedelta(days=90)).timestamp()),
        end=str(t0.timestamp()),
        step="86400",
    )
    (series,) = data["result"]
    values = [float(value) for _, value in series["values"]]
    assert len(values) == 91
    assert all(value > 0 for value in values)


def test_histogram_quantile_works_on_the_demo_histogram() -> None:
    at = anchor() - timedelta(days=10) + timedelta(hours=15)
    p50, p95 = (
        scalar(
            f"histogram_quantile({q}, sum by (le) ("
            'rate(http_request_duration_seconds_bucket{service="api"}[10m])))',
            at,
        )
        for q in (0.5, 0.95)
    )
    assert 0.05 < p50 < p95 < 0.5


def test_series_count() -> None:
    at = anchor() - STEP
    assert scalar('count({__name__=~"http_.*|errors_total"})', at) == 79


def test_backfill_is_deterministic() -> None:
    t0 = anchor()
    if t0.date().isoformat() != TEST_ANCHOR:
        pytest.skip(f"seeded for {t0.date()}; reseed with DEMO_ANCHOR={TEST_ANCHOR}")
    totals = {name: scalar(f"sum({name})", t0 - STEP) for name in EXPECTED_TOTALS}
    assert totals == EXPECTED_TOTALS


def ratio_and_p95(start: datetime, end: datetime) -> tuple[float, float]:
    window = f"{int((end - start).total_seconds())}s"
    errors = scalar(
        f'sum(increase(http_requests_total{{service="api",status="500"}}[{window}]))'
        f' / sum(increase(http_requests_total{{service="api"}}[{window}]))',
        end,
    )
    p95 = scalar(
        "histogram_quantile(0.95, sum by (le) (increase("
        f'http_request_duration_seconds_bucket{{service="api"}}[{window}])))',
        end,
    )
    return errors, p95


def test_api_errors_window_matches_postgres() -> None:
    start, end = incident("api_errors")
    day = timedelta(days=1)
    errors, p95 = ratio_and_p95(start, end)
    normal_errors, normal_p95 = ratio_and_p95(start - day, end - day)
    assert errors > 0.15 and normal_errors < 0.02
    assert p95 > 3 * normal_p95


def test_sso_outage_window_matches_postgres() -> None:
    start, end = incident("sso_outage")
    window = f"{int((end - start).total_seconds())}s"
    promql = f'sum(increase(errors_total{{service="auth",kind="upstream"}}[{window}]))'
    during = scalar(promql, end)
    day_before = scalar(promql, end - timedelta(days=1))
    assert during > 10 * day_before
