"""The Prometheus connector run through the shared contract on the demo Prometheus."""

import os
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from contract import ConnectorContract, Failing

from metricist.config import PrometheusSource
from metricist.connectors.base import Connector
from metricist.connectors.prometheus import PrometheusConnector
from metricist.domain.plan import PrometheusPlan, QueryPlan
from metricist.domain.time_range import TimeRange

pytestmark = pytest.mark.integration

URL = os.environ.get("METRICIST_DEMO_PROMETHEUS_URL", "http://127.0.0.1:9090")
# Only to read where the seeded data ends; never for the connector.
ADMIN_DSN = os.environ.get(
    "METRICIST_DEMO_ADMIN_DSN",
    "postgresql://metricist_admin:changeme-local-only@127.0.0.1:5433/app",
)
METRICS: list[dict[str, Any]] = [
    {
        "name": "errors_total",
        "labels": ["service", {"name": "kind", "sensitive": True}],
    }
]


def build(
    url: str = URL, max_response_bytes: int = 32 * 1024 * 1024
) -> PrometheusConnector:
    source = PrometheusSource.model_validate(
        {
            "kind": "prometheus",
            "name": "metrics",
            "url": url,
            "metrics": METRICS,
            "scrape_interval_seconds": 300,
        }
    )
    return PrometheusConnector(source, max_response_bytes=max_response_bytes)


class TestPrometheus(ConnectorContract):
    @pytest.fixture
    async def connector(self) -> AsyncGenerator[Connector]:
        connector = build()
        yield connector
        await connector.close()

    @pytest.fixture
    async def valid_plan(self) -> QueryPlan:
        # The week before the seed's anchor always has data.
        conn = await asyncpg.connect(ADMIN_DSN)
        try:
            day = await conn.fetchval("SELECT anchor FROM meta.seed")
        finally:
            await conn.close()
        end = datetime(day.year, day.month, day.day, tzinfo=UTC)
        return PrometheusPlan(
            kind="prometheus",
            source="metrics",
            metric="errors_total",
            function="rate",
            time_range=TimeRange(start=end - timedelta(days=7), end=end),
            group_by=["service"],
        )

    @pytest.fixture
    def unlisted_plan(self, valid_plan: QueryPlan) -> QueryPlan:
        return valid_plan.model_copy(update={"metric": "http_requests_total"})

    @pytest.fixture
    def sensitive_plan(self, valid_plan: QueryPlan) -> QueryPlan:
        return valid_plan.model_copy(update={"group_by": ["kind"]})

    @pytest.fixture
    async def failing(self) -> AsyncGenerator[Failing]:
        built: list[PrometheusConnector] = []

        # Prometheus answers the shared plan quickly and has no access
        # control of its own, so a timeout or refusal can't be forced here.
        def broken(fault: str) -> Connector | None:
            if fault == "unavailable":
                built.append(build(URL.replace(":9090", ":1")))
            elif fault == "too_large":
                built.append(build(max_response_bytes=256))
            else:
                return None
            return built[-1]

        yield broken
        for connector in built:
            await connector.close()

    @pytest.fixture
    def secrets(self) -> list[str]:
        return ["127.0.0.1", ":9090"]
