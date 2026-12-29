"""Engine creation and migrations for the app database."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import URL, event
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from metricist.config import StoreConfig

_DRIVERS = {
    "sqlite": "sqlite+aiosqlite",
    "sqlite+aiosqlite": "sqlite+aiosqlite",
    "postgres": "postgresql+asyncpg",
    "postgresql": "postgresql+asyncpg",
    "postgresql+asyncpg": "postgresql+asyncpg",
}
MIGRATIONS = Path(__file__).parent / "migrations"


class StoreError(Exception):
    """The app database can't be opened or migrated. Never includes the URL."""


def store_url(config: StoreConfig) -> URL:
    """The async driver URL for the configured store."""
    if config.url is None:
        return URL.create("sqlite+aiosqlite", database=str(config.path))
    try:
        url = make_url(config.url.get_secret_value())
    except ArgumentError:
        raise StoreError("store.url is not a valid database URL") from None
    driver = _DRIVERS.get(url.drivername)
    if driver is None:
        raise StoreError("store.url must be a sqlite:// or postgresql:// URL")
    return url.set(drivername=driver)


def create_engine(url: URL) -> AsyncEngine:
    engine = create_async_engine(url)
    if url.get_backend_name() == "sqlite":
        # The API and the CLI may write at the same time: WAL lets readers
        # continue during a write, and the busy timeout makes a second
        # writer wait instead of failing at once.
        @event.listens_for(engine.sync_engine, "connect")
        def _pragmas(dbapi_connection: Any, _: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode = WAL")
            cursor.execute("PRAGMA busy_timeout = 5000")
            cursor.close()

    return engine


def _alembic(connection: object) -> AlembicConfig:
    config = AlembicConfig()
    config.set_main_option("script_location", str(MIGRATIONS))
    config.attributes["connection"] = connection
    return config


async def upgrade(engine: AsyncEngine, revision: str = "head") -> None:
    """Bring the schema up to `revision`."""
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: command.upgrade(_alembic(sync), revision))


async def downgrade(engine: AsyncEngine, revision: str) -> None:
    """Take the schema back to `revision`; "base" removes every table."""
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: command.downgrade(_alembic(sync), revision))


async def current_revision(engine: AsyncEngine) -> str | None:
    """The applied migration, or None for an empty database."""
    async with engine.connect() as conn:
        return await conn.run_sync(
            lambda sync: MigrationContext.configure(sync).get_current_revision()
        )


def head_revision() -> str | None:
    """The newest migration shipped with this version."""
    return ScriptDirectory.from_config(_alembic(None)).get_current_head()


async def check_current(engine: AsyncEngine) -> None:
    """StoreError unless every migration has been applied."""
    try:
        current = await current_revision(engine)
    except DBAPIError, OSError:
        raise StoreError("the app database can't be opened") from None
    if current != head_revision():
        raise StoreError(
            "the app database isn't up to date; run `metricist db upgrade`"
        )


def as_utc(value: datetime) -> datetime:
    """A stored time as aware UTC. SQLite keeps no time zone, so it's naive."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
