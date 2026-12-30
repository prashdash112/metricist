"""Running a typed plan: the only path from a request to a connector.

Policy validates the plan first, then the plan's connector compiles and
runs it. Every attempt is audited, including requests that never became a
valid plan, plans policy rejected and queries that failed.
"""

import logging
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime

from metricist.connectors.base import Connector
from metricist.connectors.errors import (
    AccessDenied,
    ConnectorError,
    InvalidPlan,
)
from metricist.domain.audit import AuditRecord, EntryPoint
from metricist.domain.catalog import DefinitionRef
from metricist.domain.evidence import Evidence
from metricist.domain.plan import QueryPlan
from metricist.domain.principal import Principal
from metricist.policy import Policy, PolicyViolation
from metricist.store.audit import AuditLog

logger = logging.getLogger(__name__)


class QueryRejected(Exception):
    """Policy or the source refused the plan. The reason is safe to show."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class QueryFailed(Exception):
    """The source couldn't answer. `code` is the connector error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class QueryService:
    def __init__(
        self,
        policy: Policy,
        connectors: Mapping[str, Connector],
        audit: AuditLog,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._policy = policy
        self._connectors = connectors
        self._audit = audit
        self._clock = clock

    async def run(
        self,
        plan: QueryPlan,
        principal: Principal,
        entry_point: EntryPoint,
        *,
        definitions: list[DefinitionRef] | None = None,
    ) -> Evidence:
        """Evidence for an allowed plan; QueryRejected or QueryFailed otherwise."""
        at = self._clock()
        started = time.perf_counter()

        async def audit(status: str, reason: str | None = None) -> None:
            await self._audit.write(
                AuditRecord.model_validate(
                    {
                        "at": at,
                        "principal": principal,
                        "entry_point": entry_point,
                        "plan": plan,
                        "definitions": definitions or [],
                        "status": status,
                        "reason": reason,
                        "duration_ms": (time.perf_counter() - started) * 1000,
                    }
                )
            )

        try:
            ctx = self._policy.validate(plan, principal)
        except PolicyViolation as violation:
            await audit("rejected", violation.reason)
            raise QueryRejected(violation.reason) from None

        connector = self._connectors.get(plan.source)
        if connector is None:
            # Config lists the source but nothing serves it: a wiring bug.
            await audit("error", "unavailable: source is not connected")
            raise QueryFailed("unavailable", "source is not connected")
        try:
            evidence = await connector.execute(connector.compile(plan), ctx)
        except (InvalidPlan, AccessDenied) as error:
            await audit("rejected", error.message)
            raise QueryRejected(error.message) from None
        except ConnectorError as error:
            await audit("error", f"{error.code}: {error.message}")
            raise QueryFailed(error.code, error.message) from None
        except Exception:
            logger.exception("query failed", extra={"source": plan.source})
            await audit("error", "internal error")
            raise
        await audit("ok")
        return evidence

    async def reject(
        self, reason: str, principal: Principal, entry_point: EntryPoint
    ) -> None:
        """Audit a request that never became a valid plan."""
        await self._audit.write(
            AuditRecord(
                at=self._clock(),
                principal=principal,
                entry_point=entry_point,
                plan=None,
                status="rejected",
                reason=reason[:500],
                duration_ms=0,
            )
        )
