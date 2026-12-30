"""Command-line interface."""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

import typer
import uvicorn
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import TypeAdapter, ValidationError
from rich.console import Console
from sqlalchemy.ext.asyncio import AsyncEngine

import metricist
from metricist.app.ask import AskResult
from metricist.app.query import QueryFailed, QueryRejected
from metricist.app.runtime import Runtime
from metricist.catalog.loader import CatalogError, load_catalog
from metricist.cli.render import render
from metricist.config import CONFIG_ENV, Config, ConfigError, load_config
from metricist.domain.evidence import Evidence
from metricist.domain.plan import QueryPlan
from metricist.llm.errors import LLMError
from metricist.llm.planner import PlanningFailed
from metricist.mcp.server import authenticate, build_server
from metricist.store.db import (
    StoreError,
    check_current,
    create_engine,
    store_url,
    upgrade,
)
from metricist.store.keys import CreatedKey, KeyStore
from metricist.telemetry.logging import configure_logging

app = typer.Typer(no_args_is_help=True, add_completion=False)
db_app = typer.Typer(no_args_is_help=True, help="Manage the app database.")
keys_app = typer.Typer(no_args_is_help=True, help="Create, list and revoke API keys.")
app.add_typer(db_app, name="db")
app.add_typer(keys_app, name="keys")

API_KEY_ENV = "METRICIST_API_KEY"

ConfigPath = Annotated[
    Path,
    typer.Option(
        "--config",
        "-c",
        envvar=CONFIG_ENV,
        help="Path to the YAML config file.",
    ),
]


class KeyKind(StrEnum):
    HUMAN = "human"
    AGENT = "agent"


def _fail(message: str) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(code=1)


def _config(path: Path) -> Config:
    try:
        return load_config(path)
    except ConfigError as exc:
        raise _fail(str(exc)) from None


def _problems(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or 'plan'}: "
        f"{e['msg'].removeprefix('Value error, ')}"
        for e in error.errors(include_input=False, include_url=False)
    )


def _with_store[T](
    config: Config, use: Callable[[AsyncEngine], Awaitable[T]], *, migrated: bool = True
) -> T:
    async def go() -> T:
        try:
            url = store_url(config.store)
        except StoreError as exc:
            raise _fail(str(exc)) from None
        engine = create_engine(url)
        try:
            if migrated:
                await check_current(engine)
            return await use(engine)
        except StoreError as exc:
            raise _fail(str(exc)) from None
        finally:
            await engine.dispose()

    return asyncio.run(go())


class LogLevel(StrEnum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


@app.command()
def version() -> None:
    """Print the installed version."""
    typer.echo(metricist.__version__)


@app.command("check-config")
def check_config(
    path: Annotated[Path, typer.Argument(help="Path to the YAML config file.")],
) -> None:
    """Validate a config file and summarize it."""
    try:
        config = load_config(path)
    except ConfigError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from None
    catalog = None
    if config.catalog.path is not None:
        try:
            catalog = load_catalog(config.catalog.path, config)
        except CatalogError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from None
    typer.echo(f"{path}: ok")
    for source in config.sources:
        typer.echo(f"  source {source.name} ({source.kind})")
    if catalog is not None:
        typer.echo(f"  catalog: {len(catalog.definitions)} metrics")
    typer.echo(f"  llm: {config.llm.provider if config.llm else 'not configured'}")


@app.command()
def serve(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            envvar=CONFIG_ENV,
            help="Config file. Without one, only the health endpoints run.",
        ),
    ] = None,
    host: Annotated[
        str,
        typer.Option(help="Interface to bind. Only use 0.0.0.0 behind a proxy."),
    ] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8000,
    log_level: Annotated[LogLevel, typer.Option(help="Minimum log level.")] = (
        LogLevel.INFO
    ),
) -> None:
    """Run the HTTP API."""
    configure_logging(log_level.upper())
    factory = "metricist.api.app:create_app"
    if config is not None:
        _config(config)  # Fail here, with a readable message, not in a worker.
        os.environ[CONFIG_ENV] = str(config.resolve())
        factory = "metricist.api.app:create_configured_app"
    uvicorn.run(
        factory,
        factory=True,
        host=host,
        port=port,
        log_config=None,
        log_level=log_level.value,
    )


@db_app.command("upgrade")
def db_upgrade(config: ConfigPath) -> None:
    """Create or update the app database tables."""
    _with_store(_config(config), upgrade, migrated=False)
    typer.echo("app database is up to date")


@keys_app.command("create")
def keys_create(
    config: ConfigPath,
    name: Annotated[str, typer.Option(help="What the key is for.")],
    principal: Annotated[str, typer.Option(help="Who the key belongs to.")],
    kind: Annotated[KeyKind, typer.Option(help="human, or agent.")] = KeyKind.HUMAN,
    on_behalf_of: Annotated[
        str | None,
        typer.Option(help="The human an agent key acts for. Required for agents."),
    ] = None,
) -> None:
    """Create a key. It's printed once and can't be shown again."""
    key_kind: Literal["human", "agent"] = "agent" if kind is KeyKind.AGENT else "human"

    async def create(engine: AsyncEngine) -> CreatedKey:
        return await KeyStore(engine).create(
            name=name, kind=key_kind, principal_id=principal, on_behalf_of=on_behalf_of
        )

    try:
        created = _with_store(_config(config), create)
    except ValidationError as exc:
        reasons = "; ".join(
            e["msg"].removeprefix("Value error, ")
            for e in exc.errors(include_input=False, include_url=False)
        )
        raise _fail(f"can't create key: {reasons}") from None
    typer.echo(f"created key {created.key.id}. Store it now; it won't be shown again:")
    typer.echo(created.secret)


@keys_app.command("list")
def keys_list(config: ConfigPath) -> None:
    """List keys. Secrets are never stored, so they can't be listed."""
    keys = _with_store(_config(config), lambda engine: KeyStore(engine).list())
    if not keys:
        typer.echo("no keys")
        return
    for key in keys:
        p = key.principal
        acting = f" for {p.on_behalf_of}" if p.on_behalf_of else ""
        status = "revoked" if key.revoked_at else "active"
        typer.echo(
            f"{key.id}  {key.prefix}…  {p.kind} {p.id}{acting}  {status}"
            f"  {key.created_at:%Y-%m-%d}  {key.name}"
        )


@keys_app.command("revoke")
def keys_revoke(
    config: ConfigPath,
    key_id: Annotated[str, typer.Argument(help="The key's id, from `keys list`.")],
) -> None:
    """Revoke a key. Requests using it are rejected from then on."""
    revoked = _with_store(
        _config(config), lambda engine: KeyStore(engine).revoke(key_id)
    )
    if not revoked:
        raise _fail(f"no active key with id {key_id}")
    typer.echo(f"revoked key {key_id}")


@app.command("query")
def query_command(
    config: ConfigPath,
    plan: Annotated[
        Path, typer.Option("--plan", help="JSON file holding one query plan.")
    ],
) -> None:
    """Run a typed query plan through policy and print the evidence as JSON.

    Authenticates with the API key in METRICIST_API_KEY, like the HTTP API.
    """
    token = os.environ.get(API_KEY_ENV, "")
    if not token:
        raise _fail(f"set {API_KEY_ENV} to an API key from `metricist keys create`")
    settings = _config(config)
    try:
        raw = json.loads(plan.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise _fail(f"{plan}: file not found") from None
    except OSError, ValueError:
        raise _fail(f"{plan}: not readable JSON") from None

    async def run() -> Evidence:
        try:
            runtime = await Runtime.open(settings)
        except StoreError as exc:
            raise _fail(str(exc)) from None
        try:
            caller = await runtime.keys.authenticate(token)
            if caller is None:
                raise _fail(f"{API_KEY_ENV} is not a valid API key")
            try:
                parsed: QueryPlan = TypeAdapter(QueryPlan).validate_python(raw)
            except ValidationError as exc:
                reason = f"invalid plan: {_problems(exc)}"
                await runtime.queries.reject(reason, caller, "cli")
                raise _fail(reason) from None
            try:
                return await runtime.queries.run(parsed, caller, "cli")
            except QueryRejected as rejected:
                raise _fail(f"rejected: {rejected.reason}") from None
            except QueryFailed as failed:
                raise _fail(f"{failed.code}: {failed.message}") from None
        finally:
            await runtime.close()

    typer.echo(asyncio.run(run()).model_dump_json(indent=2))


@app.command("ask")
def ask_command(
    config: ConfigPath,
    question: Annotated[str, typer.Argument(help="The question, in quotes.")],
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the full result as JSON.")
    ] = False,
) -> None:
    """Answer a question in plain English, with the query behind it.

    Authenticates with the API key in METRICIST_API_KEY, like the HTTP API.
    """
    token = os.environ.get(API_KEY_ENV, "")
    if not token:
        raise _fail(f"set {API_KEY_ENV} to an API key from `metricist keys create`")
    settings = _config(config)

    async def run() -> AskResult:
        try:
            runtime = await Runtime.open(settings)
        except (StoreError, CatalogError, ValueError) as exc:
            raise _fail(str(exc)) from None
        try:
            caller = await runtime.keys.authenticate(token)
            if caller is None:
                raise _fail(f"{API_KEY_ENV} is not a valid API key")
            if runtime.asks is None:
                raise _fail("asking needs `llm` and `catalog` in the config")
            try:
                return await runtime.asks.ask(question, caller, "cli")
            except QueryRejected as rejected:
                raise _fail(f"rejected: {rejected.reason}") from None
            except QueryFailed as failed:
                raise _fail(f"{failed.code}: {failed.message}") from None
            except PlanningFailed as failed:
                raise _fail(str(failed)) from None
            except LLMError as error:
                raise _fail(f"model error ({error.code}): {error.message}") from None
        finally:
            await runtime.close()

    result = asyncio.run(run())
    if as_json:
        typer.echo(result.model_dump_json(indent=2))
    else:
        render(result, Console())


@app.command("mcp")
def mcp_command(
    config: ConfigPath,
    http: Annotated[
        bool,
        typer.Option("--http", help="Serve streamable HTTP at /mcp instead of stdio."),
    ] = False,
    host: Annotated[
        str,
        typer.Option(help="With --http: interface to bind."),
    ] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="With --http: port to listen on.")] = 8001,
) -> None:
    """Run the MCP server for AI agents.

    Over stdio, every call uses the agent key in METRICIST_API_KEY. Over
    HTTP, each request sends its own as a bearer token.
    """
    token = os.environ.get(API_KEY_ENV, "")
    if not http and not token:
        raise _fail(f"set {API_KEY_ENV} to an agent key from `metricist keys create`")
    settings = _config(config)
    # stdout carries the protocol over stdio, so logs go to stderr.
    configure_logging("WARNING")

    async def run() -> None:
        try:
            runtime = await Runtime.open(settings)
        except (StoreError, CatalogError, ValueError) as exc:
            raise _fail(str(exc)) from None
        try:
            if not http:
                try:
                    await authenticate(runtime, token)
                except ToolError as error:
                    raise _fail(str(error)) from None
            server = build_server(runtime, stdio_key=None if http else token)
            if http:
                await server.run_streamable_http_async(host=host, port=port)
            else:
                await server.run_stdio_async()
        finally:
            await runtime.close()

    asyncio.run(run())
