"""Checks the demo Postgres seeded by `make demo-up`."""

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg
import pytest
from asyncpg import Connection

pytestmark = pytest.mark.integration

ADMIN_DSN = os.environ.get(
    "METRICIST_DEMO_ADMIN_DSN",
    "postgresql://metricist_admin:changeme-local-only@127.0.0.1:5433/app",
)
RO_DSN = os.environ.get(
    "METRICIST_DEMO_RO_DSN",
    "postgresql://metricist_ro:changeme-local-only@127.0.0.1:5433/app",
)
TABLES = ["users", "signups", "logins", "api_requests"]


def run[T](query: Callable[[Connection], Awaitable[T]], dsn: str = RO_DSN) -> T:
    async def go() -> T:
        conn = await asyncpg.connect(dsn)
        try:
            return await query(conn)
        finally:
            await conn.close()

    return asyncio.run(go())


def fetchval(sql: str, dsn: str = RO_DSN) -> Any:
    return run(lambda conn: conn.fetchval(sql), dsn)


def fetchrow(sql: str, dsn: str = RO_DSN) -> tuple[Any, ...]:
    row = run(lambda conn: conn.fetchrow(sql), dsn)
    assert row is not None
    return tuple(row.values())


WRITES = [
    "INSERT INTO users (id, created_at, email, plan, region)"
    " VALUES (999999, now(), 'x@example.com', 'free', 'us-east')",
    "UPDATE logins SET success = true WHERE id = 1",
    "DELETE FROM signups WHERE id = 1",
    "TRUNCATE api_requests",
    "CREATE TABLE scratch (id int)",
    "CREATE TEMP TABLE scratch (id int)",
    "DROP TABLE logins",
    "ALTER TABLE users ADD COLUMN extra int",
]


@pytest.mark.parametrize("sql", WRITES)
def test_read_only_role_cannot_write(sql: str) -> None:
    with pytest.raises(asyncpg.PostgresError):
        fetchval(sql)


@pytest.mark.parametrize("sql", WRITES)
def test_read_only_role_cannot_write_even_with_the_default_turned_off(
    sql: str,
) -> None:
    async def attempt(conn: Connection) -> None:
        await conn.execute("SET default_transaction_read_only = off")
        await conn.execute(sql)

    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        run(attempt)


def test_read_only_role_session_defaults() -> None:
    assert fetchval("SHOW default_transaction_read_only") == "on"
    assert fetchval("SHOW statement_timeout") == "30s"


def test_read_only_role_reads_the_app_tables_but_not_seed_metadata() -> None:
    for table in TABLES:
        assert fetchval(f"SELECT count(*) FROM {table}") > 0
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        fetchval("SELECT anchor FROM meta.seed")


# Times are hashed as offsets from the anchor. Users and signups don't
# depend on the weekday, so they match for any anchor; login and request
# volume follows real weekends, so those match only for TEST_ANCHOR (what
# CI seeds with). Update these only when the seed is changed on purpose.
TEST_ANCHOR = "2026-12-01"
EXPECTED = {
    "users": (2000, "c91b651e97aff16c465cceef54bb78ea"),
    "signups": (1600, "01bdf9d92efac95bd6ad3c0efecb07b8"),
    "logins": (323506, "bfb26a5835fb65d0dd3420b2e8aef17f"),
    "api_requests": (343737, "0809c526d3480137937703a21aebfe44"),
}
ANCHOR_INDEPENDENT = {"users", "signups"}
FINGERPRINT_SQL = {
    "users": "concat_ws('|', id, extract(epoch FROM created_at - s.anchor),"
    " email, plan, region)",
    "signups": "concat_ws('|', id, extract(epoch FROM occurred_at - s.anchor),"
    " user_id, source, completed)",
    "logins": "concat_ws('|', id, extract(epoch FROM occurred_at - s.anchor),"
    " user_id, success, method, region, failure_reason)",
    "api_requests": "concat_ws('|', id, extract(epoch FROM occurred_at - s.anchor),"
    " service, endpoint, method, status, duration_ms)",
}


def fingerprint(table: str) -> tuple[int, str]:
    sql = (
        f"SELECT count(*), md5(string_agg({FINGERPRINT_SQL[table]}, ',' ORDER BY id))"
        f" FROM {table}, meta.seed AS s"
    )
    count, digest = fetchrow(sql, ADMIN_DSN)
    return count, digest


@pytest.mark.parametrize("table", TABLES)
def test_seed_is_deterministic(table: str) -> None:
    anchor = fetchval("SELECT to_char(anchor, 'YYYY-MM-DD') FROM meta.seed", ADMIN_DSN)
    if table not in ANCHOR_INDEPENDENT and anchor != TEST_ANCHOR:
        pytest.skip(f"seeded for {anchor}; reseed with DEMO_ANCHOR={TEST_ANCHOR}")
    assert fingerprint(table) == EXPECTED[table]


def test_data_ends_on_the_anchor_day() -> None:
    sql = (
        "SELECT max(occurred_at) < s.anchor"
        " AND max(occurred_at) >= s.anchor - interval '1 day'"
        " AND min(occurred_at) >= s.anchor - interval '120 days'"
        " FROM logins, meta.seed AS s GROUP BY s.anchor"
    )
    assert fetchval(sql, ADMIN_DSN) is True


def failure_rates(
    incident: str, rate: str, table: str, where: str
) -> tuple[float, float]:
    sql = (
        f"SELECT avg(({rate})::int) FILTER (WHERE t.occurred_at >= i.starts_at"
        f"   AND t.occurred_at < i.ends_at),"
        f" avg(({rate})::int) FILTER (WHERE t.occurred_at < i.starts_at"
        f"   OR t.occurred_at >= i.ends_at)"
        f" FROM {table} AS t, meta.incidents AS i"
        f" WHERE i.name = '{incident}' AND {where}"
    )
    during, otherwise = fetchrow(sql, ADMIN_DSN)
    return float(during), float(otherwise)


def test_incident_windows_show_in_the_data() -> None:
    during, otherwise = failure_rates(
        "sso_outage", "NOT success", "logins", "region = 'eu-west' AND method = 'sso'"
    )
    assert during > 0.5 and otherwise < 0.1

    during, otherwise = failure_rates(
        "api_errors", "status >= 500", "api_requests", "service = 'api'"
    )
    assert during > 0.15 and otherwise < 0.02
