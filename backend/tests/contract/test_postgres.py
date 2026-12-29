"""The Postgres connector run through the shared contract on the demo database."""

import os
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from contract import ConnectorContract, Failing
from sqlalchemy import make_url

from metricist.config import PostgresSource
from metricist.connectors.base import Connector
from metricist.connectors.postgres import PostgresConnector
from metricist.domain.plan import PostgresPlan, QueryPlan
from metricist.domain.time_range import TimeRange

pytestmark = pytest.mark.integration

DSN = os.environ.get(
    "METRICIST_DEMO_RO_DSN",
    "postgresql://metricist_ro:changeme-local-only@127.0.0.1:5433/app",
)
# Only to read where the seeded data ends; never for the connector.
ADMIN_DSN = os.environ.get(
    "METRICIST_DEMO_ADMIN_DSN",
    "postgresql://metricist_admin:changeme-local-only@127.0.0.1:5433/app",
)
TABLES: list[dict[str, Any]] = [
    {
        "name": "logins",
        "time_column": "occurred_at",
        "columns": ["occurred_at", "region", {"name": "user_id", "sensitive": True}],
    }
]


def build(dsn: str = DSN, **settings: Any) -> PostgresConnector:
    source = PostgresSource.model_validate(
        {"kind": "postgres", "name": "app", "dsn": "${DSN}", "tables": TABLES}
        | settings,
        context={"env": {"DSN": dsn}},
    )
    return PostgresConnector(source)


class TestPostgres(ConnectorContract):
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
        return PostgresPlan(
            kind="postgres",
            source="app",
            table="logins",
            aggregation="count",
            time_range=TimeRange(start=end - timedelta(days=7), end=end),
            bucket="day",
            group_by=["region"],
        )

    @pytest.fixture
    def unlisted_plan(self, valid_plan: QueryPlan) -> QueryPlan:
        return valid_plan.model_copy(update={"table": "users"})

    @pytest.fixture
    def sensitive_plan(self, valid_plan: QueryPlan) -> QueryPlan:
        return valid_plan.model_copy(update={"group_by": ["user_id"]})

    @pytest.fixture
    async def failing(self) -> AsyncGenerator[Failing]:
        built: list[PostgresConnector] = []

        # A timeout or a refusal can't be forced with the shared plan; the
        # integration tests cover both with plans made to trigger them.
        def broken(fault: str) -> Connector | None:
            if fault == "unavailable":
                url = make_url(DSN).set(port=1)
                built.append(build(url.render_as_string(hide_password=False)))
            elif fault == "too_large":
                built.append(build(max_cost=1))
            else:
                return None
            return built[-1]

        yield broken
        for connector in built:
            await connector.close()

    @pytest.fixture
    def secrets(self) -> list[str]:
        url = make_url(DSN)
        return [str(url.password), str(url.username), str(url.host)]
