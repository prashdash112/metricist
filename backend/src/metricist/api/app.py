"""HTTP application factory."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping

from fastapi import FastAPI
from fastapi.responses import JSONResponse

import metricist
from metricist.api.middleware import RequestIdMiddleware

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


def create_app(readiness_checks: Mapping[str, ReadinessCheck] | None = None) -> FastAPI:
    """Build the API. Readiness checks are keyed by dependency name."""
    checks = dict(readiness_checks or {})
    app = FastAPI(title="Metricist", version=metricist.__version__)
    app.add_middleware(RequestIdMiddleware)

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
