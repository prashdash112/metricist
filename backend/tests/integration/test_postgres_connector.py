"""The Postgres connector against the demo database from `make demo-up`."""

import asyncio
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import make_url, text

from metricist.config import PostgresSource
from metricist.connectors.base import Discovery, Health
from metricist.connectors.errors import (
    ConnectorError,
    ConnectorTimeout,
    ConnectorUnavailable,
)
from metricist.connectors.postgres import PostgresConnector
from metricist.connectors.postgres.compiler import driver_params
from metricist.domain.plan import PostgresPlan

pytestmark = pytest.mark.integration

RO_DSN = os.environ.get(
    "METRICIST_DEMO_RO_DSN",
    "postgresql://metricist_ro:changeme-local-only@127.0.0.1:5433/app",
)
# The owner role has no read-only default or timeout of its own, so it
# shows whether the connector sets them. Tests only; never for metricist.
ADMIN_DSN = os.environ.get(
    "METRICIST_DEMO_ADMIN_DSN",
    "postgresql://metricist_admin:changeme-local-only@127.0.0.1:5433/app",
)
DEMO = make_url(RO_DSN)

TABLES: list[dict[str, Any]] = [
    {
        "name": "logins",
        "time_column": "occurred_at",
        # failure_reason exists but isn't allowlisted; no_such_column doesn't.
        "columns": ["occurred_at", "region", "success", "method", "no_such_column"],
    },
    {
        "name": "users",
        "time_column": "created_at",
        "columns": ["created_at", "plan", {"name": "email", "sensitive": True}],
    },
    {
        "name": "api_requests",
        "time_column": "occurred_at",
        "columns": ["occurred_at", "service", "status", "duration_ms"],
    },
    {"name": "no_such_table", "columns": ["id"]},
]


def connector(dsn: str = RO_DSN) -> PostgresConnector:
    source = PostgresSource.model_validate(
        {"kind": "postgres", "name": "app", "dsn": "${DSN}", "tables": TABLES},
        context={"env": {"DSN": dsn}},
    )
    return PostgresConnector(source)


def run[T](use: Callable[[PostgresConnector], Awaitable[T]], dsn: str = RO_DSN) -> T:
    async def go() -> T:
        conn = connector(dsn)
        try:
            return await use(conn)
        finally:
            await conn.close()

    return asyncio.run(go())


def broken(**parts: Any) -> str:
    return DEMO.set(**parts).render_as_string(hide_password=False)


def test_healthy_database_reports_ok() -> None:
    assert run(lambda c: c.health()) == Health(ok=True)


def test_discovery_lists_only_allowlisted_columns_that_exist() -> None:
    discovery: Discovery = run(lambda c: c.discover())
    names = [entity.name for entity in discovery.entities]
    assert names == ["logins", "users", "api_requests"]
    logins, users, _ = discovery.entities
    assert [f.name for f in logins.fields] == [
        "occurred_at",
        "region",
        "success",
        "method",
    ]
    assert logins.time_column == "occurred_at"
    email = users.field("email")
    assert email is not None and email.sensitive
    assert users.field("id") is None


def test_the_connector_makes_sessions_read_only_with_a_timeout() -> None:
    async def settings(c: PostgresConnector) -> tuple[Any, Any]:
        async with c.connect() as conn:
            read_only = await conn.scalar(text("SHOW default_transaction_read_only"))
            timeout = await conn.scalar(text("SHOW statement_timeout"))
            return read_only, timeout

    assert run(settings, ADMIN_DSN) == ("on", "30s")


def test_writes_are_refused_even_for_a_role_that_may_write() -> None:
    async def write(c: PostgresConnector) -> None:
        async with c.connect() as conn:
            await conn.execute(text("CREATE TEMP TABLE probe (x int)"))

    with pytest.raises(ConnectorError) as caught:
        run(write, ADMIN_DSN)
    assert caught.value.code == "denied"


@pytest.mark.parametrize(
    ("dsn", "message"),
    [
        (broken(password="wrong-password-123"), "rejected the credentials"),
        (broken(database="no_such_db"), "does not exist"),
        (broken(port=1), "unreachable"),
    ],
    ids=["bad-password", "missing-database", "closed-port"],
)
def test_connection_failures_are_typed_and_secret_free(dsn: str, message: str) -> None:
    health: Health = run(lambda c: c.health(), dsn)
    assert not health.ok
    with pytest.raises((ConnectorUnavailable, ConnectorTimeout)) as caught:
        run(lambda c: c.discover(), dsn)
    assert message in caught.value.message
    assert caught.value.__cause__ is None
    leaks = [
        "wrong-password-123",
        str(DEMO.password),
        str(DEMO.username),
        str(DEMO.host),
    ]
    for shown in (health.detail or "", str(caught.value)):
        assert not any(leak in shown for leak in leaks), shown


def plan(**fields: Any) -> PostgresPlan:
    # The demo data ends yesterday, so the last 30 days are always seeded.
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    window = {"start": end - timedelta(days=30), "end": end}
    defaults: dict[str, Any] = {"kind": "postgres", "source": "app"}
    return PostgresPlan.model_validate(defaults | {"time_range": window} | fields)


SHAPES: dict[str, PostgresPlan] = {
    "count-by-day-and-region": plan(
        table="logins", aggregation="count", bucket="day", group_by=["region"]
    ),
    "failed-logins-top-methods": plan(
        table="logins",
        aggregation="count",
        group_by=["method"],
        limit=2,
        filters=[
            {"field": "success", "op": "eq", "value": False},
            {"field": "region", "op": "in", "value": ["eu-west", "us-east"]},
        ],
    ),
    "p95-latency-by-hour-and-service": plan(
        table="api_requests",
        aggregation="percentile",
        column="duration_ms",
        percentile=0.95,
        bucket="hour",
        group_by=["service"],
    ),
    "avg-latency-of-errors": plan(
        table="api_requests",
        aggregation="avg",
        column="duration_ms",
        filters=[
            {"field": "status", "op": "gte", "value": 500},
            {"field": "service", "op": "not_in", "value": ["billing"]},
        ],
    ),
    "max-latency-by-week": plan(
        table="api_requests", aggregation="max", column="duration_ms", bucket="week"
    ),
    "distinct-emails-by-month": plan(
        table="users", aggregation="count_distinct", column="email", bucket="month"
    ),
}


async def rows_for(c: PostgresConnector, p: PostgresPlan) -> list[dict[str, Any]]:
    await c.discover()
    query = c.compile(p)
    async with c.connect() as conn:
        result = await conn.execute(text(query.text), driver_params(query))
        return [dict(row) for row in result.mappings()]


@pytest.mark.parametrize("shape", SHAPES)
def test_compiled_shapes_run_on_the_demo_database(shape: str) -> None:
    p = SHAPES[shape]
    rows = run(lambda c: rows_for(c, p))
    assert rows
    expected = [*(["bucket"] if p.bucket else []), *p.group_by, "value"]
    assert all(list(row) == expected for row in rows)
    assert len(rows) <= p.limit


def test_top_n_returns_the_largest_groups_first() -> None:
    rows = run(lambda c: rows_for(c, SHAPES["failed-logins-top-methods"]))
    values = [row["value"] for row in rows]
    assert len(values) == 2 and values == sorted(values, reverse=True)


def test_hostile_filter_values_are_only_compared_as_data() -> None:
    hostile = plan(
        table="logins",
        aggregation="count",
        filters=[{"field": "region", "op": "eq", "value": "x'; DROP TABLE logins; --"}],
    )
    assert run(lambda c: rows_for(c, hostile)) == [{"value": 0}]
    assert run(lambda c: rows_for(c, SHAPES["count-by-day-and-region"]))
