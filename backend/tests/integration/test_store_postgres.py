"""The app database on Postgres, in a fresh database on the demo server."""

import asyncio
import os
import secrets
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import asyncpg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import make_url, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from metricist.config import StoreConfig
from metricist.domain.principal import Principal
from metricist.store.db import (
    check_current,
    create_engine,
    downgrade,
    store_url,
    upgrade,
)
from metricist.store.keys import KeyStore
from metricist.store.tables import metadata

pytestmark = pytest.mark.integration

ADMIN_DSN = os.environ.get(
    "METRICIST_DEMO_ADMIN_DSN",
    "postgresql://metricist_admin:changeme-local-only@127.0.0.1:5433/app",
)


@pytest.fixture
def database() -> Iterator[str]:
    """A URL for an empty database, dropped afterwards."""
    name = f"store_test_{secrets.token_hex(4)}"

    async def admin(sql: str) -> None:
        conn = await asyncpg.connect(ADMIN_DSN)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    asyncio.run(admin(f'CREATE DATABASE "{name}"'))
    try:
        yield (
            make_url(ADMIN_DSN).set(database=name).render_as_string(hide_password=False)
        )
    finally:
        asyncio.run(admin(f'DROP DATABASE "{name}" WITH (FORCE)'))


def run[T](url: str, use: Callable[[AsyncEngine], Awaitable[T]]) -> T:
    async def go() -> T:
        config = StoreConfig.model_validate(
            {"url": "${URL}"}, context={"env": {"URL": url}}
        )
        engine = create_engine(store_url(config))
        try:
            return await use(engine)
        finally:
            await engine.dispose()

    return asyncio.run(go())


async def table_names(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        )
        return {name for (name,) in rows}


def test_migrations_run_from_empty_and_back(database: str) -> None:
    assert run(database, table_names) == set()
    run(database, upgrade)
    run(database, check_current)
    assert run(database, table_names) == {
        "alembic_version",
        "api_keys",
        "audit_records",
    }
    run(database, lambda engine: downgrade(engine, "base"))
    assert run(database, table_names) == {"alembic_version"}


def test_migrations_match_the_table_definitions(database: str) -> None:
    async def differences(engine: AsyncEngine) -> list[Any]:
        await upgrade(engine)
        async with engine.connect() as conn:
            return await conn.run_sync(
                lambda sync: compare_metadata(
                    MigrationContext.configure(sync), metadata
                )
            )

    assert run(database, differences) == []


def test_keys_work_and_agents_need_a_human(database: str) -> None:
    async def flow(engine: AsyncEngine) -> Principal | None:
        await upgrade(engine)
        keys = KeyStore(engine)
        created = await keys.create(
            name="bot", kind="agent", principal_id="bot1", on_behalf_of="alice"
        )
        async with engine.begin() as conn:
            with pytest.raises(IntegrityError):
                await conn.execute(
                    text(
                        "INSERT INTO api_keys (id, name, key_hash, prefix, kind,"
                        " principal_id, created_at) VALUES ('x', 'n', 'h', 'p',"
                        " 'agent', 'bot1', now())"
                    )
                )
        return await keys.authenticate(created.secret)

    assert run(database, flow) == Principal(
        id="bot1", kind="agent", on_behalf_of="alice"
    )
