"""POST /api/v1/query and `metricist query` against the demo stack, no model.

Each answer is checked against a hand-written reference query run
directly on the demo databases.
"""

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import httpx2
import pytest
from test_demo_prometheus import PROMETHEUS_URL, api
from test_postgres_connector import ADMIN_DSN, RO_DSN, anchor
from typer.testing import CliRunner

from metricist.api.app import create_app
from metricist.app.runtime import Runtime
from metricist.cli import main
from metricist.config import load_config
from metricist.store.db import create_engine, store_url, upgrade
from metricist.store.keys import KeyStore

pytestmark = pytest.mark.integration

CONFIG = """\
version: 1
sources:
  - name: app
    kind: postgres
    dsn: ${DEMO_DSN}
    tables:
      - name: logins
        time_column: occurred_at
        columns: [occurred_at, region, success, method]
  - name: metrics
    kind: prometheus
    url: %s
    scrape_interval_seconds: 300
    metrics:
      - name: http_request_duration_seconds
        labels: [service, method]
store:
  path: app.db
policy:
  # A calendar quarter can be 92 days.
  max_time_range_days: 92
"""


@pytest.fixture
def setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Path, str]]:
    """A config file with a migrated store, and an API key for it."""
    monkeypatch.setenv("DEMO_DSN", RO_DSN)
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG % PROMETHEUS_URL)

    async def prepare() -> str:
        engine = create_engine(store_url(load_config(path).store))
        try:
            await upgrade(engine)
            created = await KeyStore(engine).create(
                name="tests", kind="human", principal_id="analyst"
            )
            return created.secret
        finally:
            await engine.dispose()

    yield path, asyncio.run(prepare())


def last_quarter() -> tuple[datetime, datetime]:
    """The calendar quarter before the one the demo data ends in."""
    end = anchor() - timedelta(days=1)
    first_month = 3 * ((end.month - 1) // 3) + 1
    quarter_start = datetime(end.year, first_month, 1, tzinfo=UTC)
    previous = quarter_start - timedelta(days=1)
    start_month = 3 * ((previous.month - 1) // 3) + 1
    return datetime(previous.year, start_month, 1, tzinfo=UTC), quarter_start


def post(config: Path, key: str, plan: dict[str, Any]) -> httpx2.Response:
    async def go() -> httpx2.Response:
        runtime = await Runtime.open(load_config(config))
        try:
            transport = httpx2.ASGITransport(app=create_app(runtime=runtime))
            async with httpx2.AsyncClient(
                transport=transport, base_url="http://t"
            ) as c:
                return await c.post(
                    "/api/v1/query",
                    json=plan,
                    headers={"Authorization": f"Bearer {key}"},
                )
        finally:
            await runtime.close()

    return asyncio.run(go())


def login_count_plan() -> dict[str, Any]:
    start, end = last_quarter()
    return {
        "kind": "postgres",
        "source": "app",
        "table": "logins",
        "aggregation": "count",
        "time_range": {"start": start.isoformat(), "end": end.isoformat()},
    }


def reference_login_count() -> float:
    start, end = last_quarter()

    async def count() -> int:
        conn = await asyncpg.connect(ADMIN_DSN)
        try:
            return await conn.fetchval(
                "SELECT count(*) FROM logins"
                " WHERE occurred_at >= $1 AND occurred_at < $2",
                start,
                end,
            )
        finally:
            await conn.close()

    return float(asyncio.run(count()))


def test_last_quarter_login_count_matches_reference_sql(
    setup: tuple[Path, str],
) -> None:
    config, key = setup
    response = post(config, key, login_count_plan())
    assert response.status_code == 200, response.text
    (series,) = response.json()["series"]
    (point,) = series["points"]
    expected = reference_login_count()
    assert expected > 0
    assert point["value"] == expected


def test_p95_latency_for_a_service_matches_reference_promql(
    setup: tuple[Path, str],
) -> None:
    config, key = setup
    end = anchor()
    start = end - timedelta(days=7)
    response = post(
        config,
        key,
        {
            "kind": "prometheus",
            "source": "metrics",
            "metric": "http_request_duration_seconds",
            "function": "quantile",
            "quantile": 0.95,
            "matchers": [{"label": "service", "op": "eq", "value": "api"}],
            "time_range": {"start": start.isoformat(), "end": end.isoformat()},
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["unit"] == "seconds"
    (series,) = body["series"]
    got = {
        datetime.fromisoformat(p["timestamp"]).timestamp(): p["value"]
        for p in series["points"]
    }

    reference = api(
        "query_range",
        query="histogram_quantile(0.95, sum by (le) (rate("
        'http_request_duration_seconds_bucket{service="api"}[1h])))',
        start=str(start.timestamp()),
        end=str(end.timestamp()),
        step="3600",
    )["result"][0]["values"]
    expected = {float(t): float(v) for t, v in reference}
    assert len(expected) > 100
    assert got == expected


def test_the_cli_gives_the_same_answer(
    setup: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, key = setup
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(login_count_plan()))
    monkeypatch.setenv("METRICIST_API_KEY", key)
    result = CliRunner().invoke(
        main.app, ["query", "-c", str(config), "--plan", str(plan)]
    )
    assert result.exit_code == 0, result.output
    (series,) = json.loads(result.output)["series"]
    assert series["points"][0]["value"] == reference_login_count()


def test_unauthenticated_requests_never_reach_the_sources(
    setup: tuple[Path, str],
) -> None:
    config, _ = setup
    response = post(config, "mtr_not_a_real_key", login_count_plan())
    assert response.status_code == 401
