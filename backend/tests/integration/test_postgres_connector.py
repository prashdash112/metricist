"""The Postgres connector against the demo database from `make demo-up`."""

import asyncio
import os
from collections.abc import Awaitable, Callable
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
    assert [entity.name for entity in discovery.entities] == ["logins", "users"]
    logins, users = discovery.entities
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
