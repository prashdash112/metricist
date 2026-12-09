"""Command-line interface."""

from enum import StrEnum
from typing import Annotated

import typer
import uvicorn

import metricist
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
