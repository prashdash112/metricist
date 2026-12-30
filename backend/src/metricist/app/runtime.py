"""Everything a running server or CLI command needs, built from config."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from metricist.app.ask import AskService
from metricist.app.query import QueryService
from metricist.catalog.context import ContextBuilder
from metricist.catalog.loader import Catalog, load_catalog
from metricist.config import Config, PostgresSource
from metricist.connectors.base import Connector
from metricist.connectors.errors import ConnectorError
from metricist.connectors.postgres import PostgresConnector
from metricist.connectors.prometheus import PrometheusConnector
from metricist.llm.base import LLMProvider
from metricist.llm.factory import provider_from
from metricist.llm.planner import Planner
from metricist.llm.writer import AnswerWriter
from metricist.policy import Policy
from metricist.store.audit import AuditLog
from metricist.store.db import check_current, create_engine, store_url
from metricist.store.keys import KeyStore

logger = logging.getLogger(__name__)

ReadinessCheck = Callable[[], Awaitable[bool]]


def connectors_from(config: Config) -> dict[str, Connector]:
    """One connector per configured source, with policy limits applied."""
    limits = config.policy
    connectors: dict[str, Connector] = {}
    for source in config.sources:
        if isinstance(source, PostgresSource):
            connectors[source.name] = PostgresConnector(
                source, max_range_days=limits.max_time_range_days
            )
        else:
            connectors[source.name] = PrometheusConnector(
                source,
                max_range_days=limits.max_time_range_days,
                max_series=limits.max_series,
            )
    return connectors


@dataclass(frozen=True)
class Runtime:
    engine: AsyncEngine
    connectors: Mapping[str, Connector]
    keys: KeyStore
    queries: QueryService
    # Only when a catalog is configured.
    catalog: Catalog | None = None
    context: ContextBuilder | None = None
    # Only when a model and a catalog are configured.
    asks: AskService | None = None
    llm: LLMProvider | None = None

    @classmethod
    async def open(cls, config: Config) -> Runtime:
        """Connect to the app database and every source.

        Raises StoreError if the app database isn't migrated, and
        CatalogError or ValueError for a bad catalog or model config.
        Sources that are down are logged and retried on each query, so one
        outage doesn't stop the server.
        """
        engine = create_engine(store_url(config.store))
        try:
            await check_current(engine)
        except Exception:
            await engine.dispose()
            raise
        connectors = connectors_from(config)
        queries = QueryService(Policy(config), connectors, AuditLog(engine))
        catalog: Catalog | None = None
        context: ContextBuilder | None = None
        llm: LLMProvider | None = None
        asks: AskService | None = None
        try:
            if config.catalog.path is not None:
                catalog = load_catalog(config.catalog.path, config)
                context = ContextBuilder(catalog, config)
            if config.llm is not None and catalog is not None and context is not None:
                llm = provider_from(config.llm)
                timezone = ZoneInfo(config.planner.timezone)
                asks = AskService(
                    Planner(llm, context, timezone=timezone),
                    AnswerWriter(llm, timezone=timezone),
                    queries,
                    catalog,
                )
        except Exception:
            await engine.dispose()
            raise
        await asyncio.gather(*(_discover(c) for c in connectors.values()))
        return cls(
            engine=engine,
            connectors=connectors,
            keys=KeyStore(engine),
            queries=queries,
            catalog=catalog,
            context=context,
            asks=asks,
            llm=llm,
        )

    def readiness_checks(self) -> dict[str, ReadinessCheck]:
        checks: dict[str, ReadinessCheck] = {"store": self._store_ready}
        for name, connector in self.connectors.items():
            checks[f"source:{name}"] = _healthy(connector)
        return checks

    async def close(self) -> None:
        await asyncio.gather(*(c.close() for c in self.connectors.values()))
        if self.llm is not None:
            await self.llm.close()
        await self.engine.dispose()

    async def _store_ready(self) -> bool:
        async with self.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True


async def _discover(connector: Connector) -> None:
    try:
        await connector.discover()
    except ConnectorError as error:
        logger.warning(
            "discovery failed; using the config allowlist",
            extra={"source": connector.name, "code": error.code},
        )


def _healthy(connector: Connector) -> ReadinessCheck:
    async def check() -> bool:
        return (await connector.health()).ok

    return check
