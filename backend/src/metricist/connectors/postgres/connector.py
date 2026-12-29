"""One Postgres source: connections, discovery, compiling and running queries.

Every pooled connection is opened read-only with a statement timeout, so
nothing sent through it can write or run unbounded, whatever the compiler
produces. Each query also runs in its own transaction with the caller's
shorter timeout, after the planner's cost estimate is checked. Driver
errors are translated into typed connector errors; their text never
leaves this module because it can include hosts and user names.
"""

import asyncio
import logging
import math
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any, get_args

from sqlalchemy import URL, bindparam, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from metricist.config import PostgresSource
from metricist.connectors.base import (
    Capabilities,
    Connector,
    DiscoveredEntity,
    DiscoveredField,
    Discovery,
    ExecutionContext,
    Health,
    NativeQuery,
    check_plan,
)
from metricist.connectors.errors import (
    AccessDenied,
    ConnectorError,
    ConnectorTimeout,
    ConnectorUnavailable,
    InvalidPlan,
    ResultTooLarge,
)
from metricist.connectors.postgres.compiler import compile_plan, driver_params
from metricist.connectors.postgres.results import to_evidence
from metricist.domain.evidence import Evidence
from metricist.domain.plan import PostgresAggregation, PostgresPlan, QueryPlan

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 5.0
STATEMENT_TIMEOUT_SECONDS = 30
POOL_SIZE = 5
DEFAULT_MAX_RANGE_DAYS = 90

_SCHEMES = {"postgres", "postgresql", "postgresql+asyncpg"}

# information_schema only lists columns the role holds a privilege on, so
# discovery also reflects what the database itself will allow.
_COLUMNS = text(
    "SELECT table_schema, table_name, column_name"
    " FROM information_schema.columns"
    " WHERE (table_schema || '.' || table_name) IN :tables"
).bindparams(bindparam("tables", expanding=True))
_TIMESCALE = text("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
# is_local=true: the setting ends with the query's transaction.
_TIMEOUT = text("SELECT set_config('statement_timeout', :timeout, true)")


def engine_url(dsn: str) -> URL:
    """The DSN with the asyncpg driver, or ValueError without echoing it."""
    try:
        url = make_url(dsn)
    except ArgumentError:
        raise ValueError("the connection string is not a valid URL") from None
    if url.drivername not in _SCHEMES:
        raise ValueError("the connection string must start with postgresql://")
    return url.set(drivername="postgresql+asyncpg")


def qualified(table: str) -> str:
    """Unqualified table names live in the public schema."""
    return table if "." in table else f"public.{table}"


def build_discovery(
    source: PostgresSource, present: Mapping[str, set[str]]
) -> Discovery:
    """The configured tables and columns that exist and are readable.

    `present` maps schema-qualified table names to their visible columns.
    Anything configured but missing is left out and logged by name.
    """
    entities: list[DiscoveredEntity] = []
    for table in source.tables:
        visible = present.get(qualified(table.name), set())
        fields = [
            DiscoveredField(name=column.name, sensitive=column.sensitive)
            for column in table.columns
            if column.name in visible
        ]
        missing = [
            column.name for column in table.columns if column.name not in visible
        ]
        if missing:
            logger.warning(
                "configured columns are missing or not readable",
                extra={"source": source.name, "table": table.name, "columns": missing},
            )
        if not fields:
            continue
        time_column = table.time_column if table.time_column in visible else None
        entities.append(
            DiscoveredEntity(name=table.name, fields=fields, time_column=time_column)
        )
    return Discovery(source=source.name, entities=entities)


def sqlstate(error: BaseException) -> str | None:
    """The Postgres error code, wherever SQLAlchemy or asyncpg put it."""
    seen: BaseException | None = error
    while seen is not None:
        for candidate in (seen, getattr(seen, "orig", None)):
            code = getattr(candidate, "sqlstate", None)
            if isinstance(code, str):
                return code
        seen = seen.__cause__
    return None


def translate_error(source: str, error: BaseException) -> ConnectorError:
    """A typed error with a safe message for a driver or network failure."""
    code = sqlstate(error)
    # Only the code is logged: driver messages can include hosts and roles.
    logger.warning(
        "postgres error",
        extra={"source": source, "sqlstate": code, "error": type(error).__name__},
    )
    if code is None:
        return ConnectorUnavailable(source, "the database is unreachable")
    if code.startswith("28"):
        return ConnectorUnavailable(source, "the database rejected the credentials")
    if code == "3D000":
        return ConnectorUnavailable(source, "the configured database does not exist")
    if code == "57014":
        return ConnectorTimeout(source, "the query exceeded its time limit")
    if code.startswith("22"):
        # asyncpg reports values it can't encode for a column this way too.
        return InvalidPlan(source, "a filter value doesn't fit its column's type")
    if code in ("42501", "25006"):
        return AccessDenied(source, "the database refused the query")
    if code == "53300":
        return ConnectorUnavailable(source, "the database has no free connections")
    if code.startswith(("08", "57P")):
        return ConnectorUnavailable(source, "the database is unreachable")
    return ConnectorUnavailable(source, "the database returned an error")


class PostgresConnector(Connector):
    def __init__(
        self, source: PostgresSource, *, max_range_days: int = DEFAULT_MAX_RANGE_DAYS
    ) -> None:
        """`max_range_days` is the longest time range a plan may cover."""
        self._source = source
        self._max_range = timedelta(days=max_range_days)
        # Until discover() narrows it to what exists, plans are checked
        # against the config allowlist alone.
        self._discovery = build_discovery(
            source,
            {qualified(t.name): {c.name for c in t.columns} for t in source.tables},
        )
        self._timescale = False
        try:
            url = engine_url(source.dsn.get_secret_value())
        except ValueError as error:
            raise ConnectorUnavailable(source.name, str(error)) from None
        self._engine = create_async_engine(
            url,
            pool_size=POOL_SIZE,
            max_overflow=0,
            pool_timeout=CONNECT_TIMEOUT_SECONDS,
            pool_pre_ping=True,
            connect_args={
                "timeout": CONNECT_TIMEOUT_SECONDS,
                "server_settings": {
                    "application_name": "metricist",
                    "default_transaction_read_only": "on",
                    "statement_timeout": f"{STATEMENT_TIMEOUT_SECONDS}s",
                },
            },
        )

    @property
    def name(self) -> str:
        return self._source.name

    def capabilities(self) -> Capabilities:
        return Capabilities(
            kind="postgres",
            operations=frozenset(get_args(PostgresAggregation)),
            time_buckets=True,
        )

    async def health(self) -> Health:
        try:
            async with self.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except ConnectorError as error:
            return Health(ok=False, detail=error.message)
        return Health(ok=True)

    async def discover(self) -> Discovery:
        tables = sorted({qualified(table.name) for table in self._source.tables})
        async with self.connect() as conn:
            rows = (await conn.execute(_COLUMNS, {"tables": tables})).all()
            timescale = (await conn.scalar(_TIMESCALE)) is not None
        present: dict[str, set[str]] = {}
        for schema, table, column in rows:
            present.setdefault(f"{schema}.{table}", set()).add(column)
        self._discovery = build_discovery(self._source, present)
        self._timescale = timescale
        return self._discovery

    def compile(self, plan: QueryPlan) -> NativeQuery:
        entity = check_plan(
            plan, source=self.name, kind="postgres", discovery=self._discovery
        )
        if not isinstance(plan, PostgresPlan):  # check_plan already ensures this
            raise InvalidPlan(self.name, "not a Postgres plan")
        if plan.time_range.duration > self._max_range:
            raise InvalidPlan(
                self.name, f"time range is longer than {self._max_range.days} days"
            )
        return compile_plan(plan, entity, timescale=self._timescale)

    async def execute(self, query: NativeQuery, ctx: ExecutionContext) -> Evidence:
        """Run a compiled query within ctx limits, refusing costly plans first."""
        if query.source != self.name:
            raise InvalidPlan(self.name, f"query is for source {query.source!r}")
        params = driver_params(query)
        limit = params.get("limit")
        if not isinstance(limit, int):
            raise InvalidPlan(self.name, "query has no row limit")
        cap = min(limit, ctx.max_rows)
        # One extra row shows whether anything was cut off.
        params["limit"] = cap + 1
        seconds = min(ctx.timeout_seconds, STATEMENT_TIMEOUT_SECONDS)
        timeout = f"{max(1, math.ceil(seconds * 1000))}ms"
        statement = text(query.text)
        async with self.connect() as conn, conn.begin():
            await conn.execute(_TIMEOUT, {"timeout": timeout})
            cost = await self._estimate(conn, query.text, params)
            if cost > self._source.max_cost:
                raise ResultTooLarge(
                    self.name, "the query would scan too much data; narrow it"
                )
            rows = (await conn.execute(statement, params)).mappings().all()
        return to_evidence(self.name, self.explain(query), rows, cap=cap)

    async def close(self) -> None:
        await self._engine.dispose()

    async def _estimate(
        self, conn: AsyncConnection, query: str, params: dict[str, Any]
    ) -> float:
        """The planner's total cost estimate, without running the query."""
        explained = await conn.scalar(text(f"EXPLAIN (FORMAT JSON) {query}"), params)
        try:
            return float(explained[0]["Plan"]["Total Cost"])
        except TypeError, KeyError, IndexError, ValueError:
            raise ConnectorUnavailable(
                self.name, "the database returned an unreadable query plan"
            ) from None

    @asynccontextmanager
    async def connect(self) -> AsyncGenerator[AsyncConnection]:
        """A pooled read-only connection; driver errors come out typed."""
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
                conn = await self._engine.connect()
        except TimeoutError:
            raise ConnectorTimeout(
                self.name, f"connecting took longer than {CONNECT_TIMEOUT_SECONDS:g}s"
            ) from None
        except (DBAPIError, OSError) as error:
            raise translate_error(self.name, error) from None
        try:
            yield conn
        except DBAPIError as error:
            raise translate_error(self.name, error) from None
        finally:
            await conn.close()
