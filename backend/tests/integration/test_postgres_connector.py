"""The Postgres connector against the demo database from `make demo-up`."""

import asyncio
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import Any

import asyncpg
import pytest
from sqlalchemy import make_url, text

from metricist.config import PostgresSource
from metricist.connectors.base import Discovery, ExecutionContext, Health
from metricist.connectors.errors import (
    AccessDenied,
    ConnectorError,
    ConnectorTimeout,
    ConnectorUnavailable,
    InvalidPlan,
    ResultTooLarge,
)
from metricist.connectors.postgres import PostgresConnector
from metricist.connectors.postgres.compiler import driver_params
from metricist.domain.evidence import Evidence
from metricist.domain.plan import PostgresPlan
from metricist.domain.principal import Principal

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
    # Exists, but the read-only role has no access to its schema.
    {"name": "meta.incidents", "time_column": "starts_at", "columns": ["starts_at"]},
]


def connector(dsn: str = RO_DSN, **settings: Any) -> PostgresConnector:
    source = PostgresSource.model_validate(
        {"kind": "postgres", "name": "app", "dsn": "${DSN}", "tables": TABLES}
        | settings,
        context={"env": {"DSN": dsn}},
    )
    return PostgresConnector(source)


def run[T](
    use: Callable[[PostgresConnector], Awaitable[T]],
    dsn: str = RO_DSN,
    **settings: Any,
) -> T:
    async def go() -> T:
        conn = connector(dsn, **settings)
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
    # meta.incidents is left out: the role can't see its columns.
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


@cache
def anchor() -> datetime:
    """Where the seeded data ends, which CI pins and a local seed may not."""

    async def read() -> datetime:
        conn = await asyncpg.connect(ADMIN_DSN)
        try:
            day = await conn.fetchval("SELECT anchor FROM meta.seed")
        finally:
            await conn.close()
        return datetime(day.year, day.month, day.day, tzinfo=UTC)

    return asyncio.run(read())


def plan(**fields: Any) -> PostgresPlan:
    # The 30 days before the anchor are always seeded.
    end = anchor()
    window = {"start": end - timedelta(days=30), "end": end}
    defaults: dict[str, Any] = {"kind": "postgres", "source": "app"}
    return PostgresPlan.model_validate(defaults | {"time_range": window} | fields)


def context(
    *, max_rows: int = 10_000, timeout_seconds: float = 5.0
) -> ExecutionContext:
    return ExecutionContext(
        principal=Principal(id="integration-tests", kind="human"),
        timeout_seconds=timeout_seconds,
        max_rows=max_rows,
    )


SHAPES: dict[str, dict[str, Any]] = {
    "count-by-day-and-region": {
        "table": "logins",
        "aggregation": "count",
        "bucket": "day",
        "group_by": ["region"],
    },
    "failed-logins-top-methods": {
        "table": "logins",
        "aggregation": "count",
        "group_by": ["method"],
        "limit": 2,
        "filters": [
            {"field": "success", "op": "eq", "value": False},
            {"field": "region", "op": "in", "value": ["eu-west", "us-east"]},
        ],
    },
    "p95-latency-by-hour-and-service": {
        "table": "api_requests",
        "aggregation": "percentile",
        "column": "duration_ms",
        "percentile": 0.95,
        "bucket": "hour",
        "group_by": ["service"],
        # 30 days of hours for three services is past the default limit.
        "limit": 5000,
    },
    "avg-latency-of-errors": {
        "table": "api_requests",
        "aggregation": "avg",
        "column": "duration_ms",
        "filters": [
            {"field": "status", "op": "gte", "value": 500},
            {"field": "service", "op": "not_in", "value": ["billing"]},
        ],
    },
    "max-latency-by-week": {
        "table": "api_requests",
        "aggregation": "max",
        "column": "duration_ms",
        "bucket": "week",
    },
    "distinct-emails-by-month": {
        "table": "users",
        "aggregation": "count_distinct",
        "column": "email",
        "bucket": "month",
    },
}


async def rows_for(c: PostgresConnector, p: PostgresPlan) -> list[dict[str, Any]]:
    await c.discover()
    query = c.compile(p)
    async with c.connect() as conn:
        result = await conn.execute(text(query.text), driver_params(query))
        return [dict(row) for row in result.mappings()]


@pytest.mark.parametrize("shape", SHAPES)
def test_compiled_shapes_run_on_the_demo_database(shape: str) -> None:
    p = plan(**SHAPES[shape])
    rows = run(lambda c: rows_for(c, p))
    assert rows
    expected = [*(["bucket"] if p.bucket else []), *p.group_by, "value"]
    assert all(list(row) == expected for row in rows)
    assert len(rows) <= p.limit


async def evidence_for(
    c: PostgresConnector, p: PostgresPlan, ctx: ExecutionContext | None = None
) -> Evidence:
    return await c.execute(c.compile(p), ctx or context())


@pytest.mark.parametrize("shape", SHAPES)
def test_shapes_come_back_as_evidence(shape: str) -> None:
    p = plan(**SHAPES[shape])
    result = run(lambda c: evidence_for(c, p))
    assert not result.is_empty
    # A top-N shape asks for fewer groups than exist.
    assert result.truncated == ("limit" in SHAPES[shape] and not p.bucket)
    assert all(list(s.labels) == p.group_by for s in result.series)
    timed = [point.timestamp is not None for s in result.series for point in s.points]
    assert all(timed) if p.bucket else not any(timed)


def test_top_n_returns_the_largest_groups_first() -> None:
    p = plan(**SHAPES["failed-logins-top-methods"])
    result = run(lambda c: evidence_for(c, p))
    values = [s.points[0].value or 0 for s in result.series]
    assert len(values) == 2 and values == sorted(values, reverse=True)
    # Two of three methods were asked for, so the third is reported missing.
    assert result.truncated


def test_the_row_cap_cuts_results_and_says_so() -> None:
    p = plan(**SHAPES["count-by-day-and-region"])
    result = run(lambda c: evidence_for(c, p, context(max_rows=5)))
    assert sum(len(s.points) for s in result.series) == 5
    assert result.truncated and result.caveats


def test_queries_past_the_time_limit_are_cancelled() -> None:
    p = plan(
        table="api_requests",
        aggregation="percentile",
        column="duration_ms",
        percentile=0.5,
        group_by=["service"],
    )
    with pytest.raises(ConnectorTimeout):
        run(lambda c: evidence_for(c, p, context(timeout_seconds=0.001)))


def test_the_time_limit_ends_with_the_query() -> None:
    async def after_query(c: PostgresConnector) -> Any:
        await evidence_for(
            c, plan(table="logins", aggregation="count"), context(timeout_seconds=2)
        )
        async with c.connect() as conn:
            return await conn.scalar(text("SHOW statement_timeout"))

    assert run(after_query) == "30s"


def test_costly_queries_are_refused_before_they_run() -> None:
    p = plan(table="logins", aggregation="count")
    with pytest.raises(ResultTooLarge):
        run(lambda c: evidence_for(c, p), max_cost=1)
    assert run(lambda c: evidence_for(c, p), max_cost=1_000_000)


def test_tables_the_role_cant_read_are_denied() -> None:
    # Compiled against the config allowlist, so the database is what refuses.
    p = plan(table="meta.incidents", aggregation="count")
    with pytest.raises(AccessDenied):
        run(lambda c: c.execute(c.compile(p), context()))


@pytest.mark.parametrize("value", ["500", 10**20, 1e300], ids=["text", "huge", "float"])
def test_filter_values_of_the_wrong_type_are_invalid(value: Any) -> None:
    p = plan(
        table="api_requests",
        aggregation="count",
        filters=[{"field": "status", "op": "eq", "value": value}],
    )
    with pytest.raises(InvalidPlan, match="doesn't fit"):
        run(lambda c: evidence_for(c, p))


def test_hostile_filter_values_are_only_compared_as_data() -> None:
    hostile = plan(
        table="logins",
        aggregation="count",
        filters=[{"field": "region", "op": "eq", "value": "x'; DROP TABLE logins; --"}],
    )
    assert run(lambda c: rows_for(c, hostile)) == [{"value": 0}]
    assert run(lambda c: rows_for(c, plan(**SHAPES["count-by-day-and-region"])))
