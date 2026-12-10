"""Command-line interface."""

from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer
import uvicorn

import metricist
from metricist.config import ConfigError, load_config
from metricist.telemetry.logging import configure_logging

app = typer.Typer(no_args_is_help=True, add_completion=False)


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
    typer.echo(f"{path}: ok")
    for source in config.sources:
        typer.echo(f"  source {source.name} ({source.kind})")
    typer.echo(f"  llm: {config.llm.provider if config.llm else 'not configured'}")


@app.command()
def serve(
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
    uvicorn.run(
        "metricist.api.app:create_app",
        factory=True,
        host=host,
        port=port,
        log_config=None,
        log_level=log_level.value,
    )
