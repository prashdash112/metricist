"""The app database on SQLite: migrations, API keys and the audit log."""

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from pydantic import ValidationError
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from metricist.config import StoreConfig
from metricist.domain.audit import AuditRecord
from metricist.domain.catalog import DefinitionRef
from metricist.domain.plan import PostgresPlan
from metricist.domain.principal import Principal
from metricist.domain.time_range import TimeRange
from metricist.store.audit import AuditLog
from metricist.store.db import (
    StoreError,
    check_current,
    create_engine,
    downgrade,
    head_revision,
    store_url,
    upgrade,
)
from metricist.store.keys import KeyStore, hash_key
from metricist.store.tables import metadata


def run[T](
    path: Path, use: Callable[[AsyncEngine], Awaitable[T]], *, migrate: bool = True
) -> T:
    async def go() -> T:
        engine = create_engine(store_url(StoreConfig(path=path)))
        try:
            if migrate:
                await upgrade(engine)
            return await use(engine)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def tables(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        return {name for (name,) in rows}


def test_migrations_run_from_empty_and_back(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    run(db, lambda engine: asyncio.sleep(0))
    assert tables(db) == {"alembic_version", "api_keys", "audit_records"}
    run(db, lambda engine: downgrade(engine, "base"), migrate=False)
    assert tables(db) == {"alembic_version"}


def test_migrations_match_the_table_definitions(tmp_path: Path) -> None:
    async def differences(engine: AsyncEngine) -> list[Any]:
        async with engine.connect() as conn:
            return await conn.run_sync(
                lambda sync: compare_metadata(
                    MigrationContext.configure(sync), metadata
                )
            )

    assert run(tmp_path / "m.db", differences) == []


def test_an_unmigrated_database_is_refused(tmp_path: Path) -> None:
    with pytest.raises(StoreError, match="metricist db upgrade"):
        run(tmp_path / "m.db", check_current, migrate=False)
    run(tmp_path / "m.db", check_current)
    assert head_revision() == "0001"


def test_store_urls() -> None:
    assert (
        str(store_url(StoreConfig(path=Path("/data/m.db"))))
        == "sqlite+aiosqlite:////data/m.db"
    )
    pg = StoreConfig.model_validate(
        {"url": "${URL}"},
        context={"env": {"URL": "postgresql://u:changeme-local-only@db/metricist"}},
    )
    assert store_url(pg).drivername == "postgresql+asyncpg"


@pytest.mark.parametrize(
    "url", ["mysql://u:changeme-local-only@db/x", "not a url at all"]
)
def test_unsupported_store_urls_are_refused_without_echo(url: str) -> None:
    config = StoreConfig.model_validate(
        {"url": "${URL}"}, context={"env": {"URL": url}}
    )
    with pytest.raises(StoreError) as caught:
        store_url(config)
    assert "changeme" not in str(caught.value) and "db/x" not in str(caught.value)


def test_keys_authenticate_until_revoked(tmp_path: Path) -> None:
    async def flow(engine: AsyncEngine) -> list[Any]:
        keys = KeyStore(engine)
        created = await keys.create(name="laptop", kind="human", principal_id="alice")
        seen: list[Any] = [await keys.authenticate(created.secret)]
        seen.append(await keys.revoke(created.key.id))
        seen.append(await keys.authenticate(created.secret))
        seen.append(await keys.revoke(created.key.id))
        seen.append(await keys.list())
        return [created, *seen]

    created, before, revoked, after, again, listed = run(tmp_path / "m.db", flow)
    assert created.secret.startswith(f"mtr_{created.key.id}_")
    assert before == Principal(id="alice", kind="human")
    assert revoked and after is None and not again
    assert [k.id for k in listed] == [created.key.id]
    assert listed[0].revoked_at is not None


def test_agent_keys_carry_who_they_act_for(tmp_path: Path) -> None:
    async def flow(engine: AsyncEngine) -> Principal | None:
        keys = KeyStore(engine)
        created = await keys.create(
            name="bot", kind="agent", principal_id="bot1", on_behalf_of="alice"
        )
        return await keys.authenticate(created.secret)

    assert run(tmp_path / "m.db", flow) == Principal(
        id="bot1", kind="agent", on_behalf_of="alice"
    )


@pytest.mark.parametrize(
    ("kind", "on_behalf_of"),
    [("agent", None), ("human", "alice")],
    ids=["agent", "human"],
)
def test_delegation_rules_are_enforced_before_storing(
    tmp_path: Path, kind: Any, on_behalf_of: str | None
) -> None:
    async def create(engine: AsyncEngine) -> Any:
        return await KeyStore(engine).create(
            name="k", kind=kind, principal_id="bot1", on_behalf_of=on_behalf_of
        )

    with pytest.raises(ValidationError):
        run(tmp_path / "m.db", create)
    assert run(tmp_path / "m.db", lambda engine: KeyStore(engine).list()) == []


def test_the_database_rejects_an_agent_key_without_a_human(tmp_path: Path) -> None:
    async def insert(engine: AsyncEngine) -> None:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO api_keys (id, name, key_hash, prefix, kind,"
                    " principal_id, created_at) VALUES ('x', 'n', 'h', 'p', 'agent',"
                    " 'bot1', '2026-12-01')"
                )
            )

    with pytest.raises(IntegrityError):
        run(tmp_path / "m.db", insert)


def test_only_a_hash_of_the_key_is_stored(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    created = run(
        db, lambda e: KeyStore(e).create(name="k", kind="human", principal_id="alice")
    )
    secret_part = created.secret.rsplit("_", 1)[1]
    with closing(sqlite3.connect(db)) as conn:
        dump = "\n".join(conn.iterdump())
    assert secret_part not in dump and hash_key(created.secret) in dump


@pytest.mark.parametrize(
    "token", ["", "mtr_", "mtr_unknown_secret", "not-a-key", "mtr_' OR '1'='1"]
)
def test_unknown_tokens_authenticate_as_nobody(tmp_path: Path, token: str) -> None:
    async def check(engine: AsyncEngine) -> Principal | None:
        await KeyStore(engine).create(name="k", kind="human", principal_id="alice")
        return await KeyStore(engine).authenticate(token)

    assert run(tmp_path / "m.db", check) is None


def record(minutes: int, **changes: Any) -> AuditRecord:
    fields: dict[str, Any] = {
        "at": datetime(2026, 12, 1, tzinfo=UTC) + timedelta(minutes=minutes),
        "principal": Principal(id="bot1", kind="agent", on_behalf_of="alice"),
        "entry_point": "api",
        "plan": PostgresPlan(
            kind="postgres",
            source="app",
            table="logins",
            aggregation="count",
            time_range=TimeRange(
                start=datetime(2026, 11, 1, tzinfo=UTC),
                end=datetime(2026, 12, 1, tzinfo=UTC),
            ),
        ),
        "definitions": [DefinitionRef(name="logins", version=2)],
        "status": "ok",
        "duration_ms": 12.5,
    }
    return AuditRecord.model_validate(fields | changes)


def test_audit_records_round_trip_newest_first(tmp_path: Path) -> None:
    first = record(0)
    rejected = record(
        1, plan=None, definitions=[], status="rejected", reason="not allowlisted"
    )

    async def flow(engine: AsyncEngine) -> list[AuditRecord]:
        log = AuditLog(engine)
        await log.write(first)
        await log.write(rejected)
        return await log.recent()

    assert run(tmp_path / "m.db", flow) == [rejected, first]


def test_tables_are_inspectable(tmp_path: Path) -> None:
    async def columns(engine: AsyncEngine) -> list[str]:
        async with engine.connect() as conn:
            return await conn.run_sync(
                lambda sync: [c["name"] for c in inspect(sync).get_columns("api_keys")]
            )

    assert "key_hash" in run(tmp_path / "m.db", columns)
