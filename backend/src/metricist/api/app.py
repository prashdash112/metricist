"""HTTP application factory."""

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse

import metricist
from metricist.api import query
from metricist.api.middleware import RequestIdMiddleware
from metricist.app.runtime import Runtime
from metricist.config import CONFIG_ENV, Config, load_config

ReadinessCheck = Callable[[], Awaitable[bool]]

READINESS_TIMEOUT_SECONDS = 2.0

logger = logging.getLogger(__name__)


async def _passes(name: str, check: ReadinessCheck) -> bool:
    try:
        async with asyncio.timeout(READINESS_TIMEOUT_SECONDS):
            return await check()
    except Exception:
        # Details go to the log only; /readyz is unauthenticated.
        logger.exception("readiness check failed", extra={"check": name})
        return False


def create_app(
    readiness_checks: Mapping[str, ReadinessCheck] | None = None,
    *,
    config: Config | None = None,
    runtime: Runtime | None = None,
) -> FastAPI:
    """Build the API. Readiness checks are keyed by dependency name.

    With `config`, the app opens its runtime (sources, app database) on
    startup and closes it on shutdown; tests pass a `runtime` directly.
    Without either, only the health endpoints exist.
    """
    checks = dict(readiness_checks or {})

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        if config is None:
            yield
            return
        opened = await Runtime.open(config)
        app.state.runtime = opened
        checks.update(opened.readiness_checks())
        try:
            yield
        finally:
            await opened.close()

    app = FastAPI(title="Metricist", version=metricist.__version__, lifespan=lifespan)
    app.add_middleware(RequestIdMiddleware)
    if runtime is not None:
        app.state.runtime = runtime
        checks.update(runtime.readiness_checks())
    if config is not None or runtime is not None:
        query.install(app)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        """Liveness: the process is up. Never checks dependencies."""
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        """Readiness: every dependency check passes."""
        failed = [
            name for name, check in checks.items() if not await _passes(name, check)
        ]
        if failed:
            return JSONResponse(
                {"status": "not_ready", "failed": failed}, status_code=503
            )
        return JSONResponse({"status": "ready"})

    return app


def create_configured_app() -> FastAPI:
    """The app for `metricist serve --config`, which sets METRICIST_CONFIG."""
    return create_app(config=load_config(Path(os.environ[CONFIG_ENV])))
