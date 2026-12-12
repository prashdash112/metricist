"""An in-memory connector for tests and offline development.

It follows the full contract: the same allowlist checks as a real
connector, deterministic synthetic results, and a `fault` switch that makes
it fail the way a real source can.
"""

import asyncio
from datetime import datetime, timedelta
from typing import Literal

from metricist.connectors.base import (
    Capabilities,
    Connector,
    Discovery,
    ExecutionContext,
    Health,
    NativeQuery,
    check_plan,
)
from metricist.connectors.errors import (
    AccessDenied,
    ConnectorTimeout,
    ConnectorUnavailable,
    InvalidPlan,
    ResultTooLarge,
)
from metricist.domain.catalog import SourceKind
from metricist.domain.evidence import Evidence, Point, Series
from metricist.domain.plan import QueryPlan

Fault = Literal["timeout", "unavailable", "denied", "too_large"]

_OPERATIONS: dict[SourceKind, frozenset[str]] = {
    "postgres": frozenset(
        {"count", "count_distinct", "sum", "avg", "min", "max", "percentile"}
    ),
    "prometheus": frozenset({"value", "rate", "increase", "quantile"}),
}
_GROUPS = 3
_POINTS = 6


class FakeConnector(Connector):
    def __init__(
        self,
        discovery: Discovery,
        kind: SourceKind,
        *,
        fault: Fault | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        self._discovery = discovery
        self._kind: SourceKind = kind
        self._fault = fault
        self._delay = delay_seconds

    @property
    def name(self) -> str:
        return self._discovery.source

    def capabilities(self) -> Capabilities:
        return Capabilities(
            kind=self._kind, operations=_OPERATIONS[self._kind], time_buckets=True
        )

    async def health(self) -> Health:
        if self._fault == "unavailable":
            return Health(ok=False, detail="source is unreachable")
        return Health(ok=True)

    async def discover(self) -> Discovery:
        if self._fault == "unavailable":
            raise ConnectorUnavailable(self.name, "source is unreachable")
        return self._discovery

    def compile(self, plan: QueryPlan) -> NativeQuery:
        check_plan(plan, source=self.name, kind=self._kind, discovery=self._discovery)
        # The plan is the query: its canonical JSON is deterministic, and the
        # time range travels as parameters like a real connector's values.
        body = plan.model_dump(
            mode="json", exclude={"kind", "version", "source", "time_range"}
        )
        text = " ".join(f"{key}={body[key]}" for key in sorted(body))
        return NativeQuery(
            source=self.name,
            text=f"FAKE {text}",
            params={
                "start": plan.time_range.start.isoformat(),
                "end": plan.time_range.end.isoformat(),
                "groups": len(plan.group_by),
            },
        )

    async def execute(self, query: NativeQuery, ctx: ExecutionContext) -> Evidence:
        if query.source != self.name:
            raise InvalidPlan(self.name, f"query is for source {query.source!r}")
        if self._fault == "unavailable":
            raise ConnectorUnavailable(self.name, "source is unreachable")
        if self._fault == "denied":
            raise AccessDenied(self.name, "the source refused the query")
        if self._fault == "too_large":
            raise ResultTooLarge(self.name, "the result exceeds the size limit")
        try:
            async with asyncio.timeout(ctx.timeout_seconds):
                if self._fault == "timeout":
                    await asyncio.Event().wait()
                await asyncio.sleep(self._delay)
        except TimeoutError:
            raise ConnectorTimeout(
                self.name, f"query exceeded {ctx.timeout_seconds:g}s"
            ) from None
        return self._evidence(query, ctx.max_rows)

    def _evidence(self, query: NativeQuery, max_rows: int) -> Evidence:
        start = query.params["start"]
        if not isinstance(start, str):
            raise InvalidPlan(self.name, "query has no start time")
        first = datetime.fromisoformat(start)
        groups = _GROUPS if query.params["groups"] else 1
        series: list[Series] = []
        budget = max_rows
        total = groups * _POINTS
        for g in range(groups):
            take = min(_POINTS, budget)
            budget -= take
            points = [
                Point(timestamp=first + timedelta(hours=i), value=float(10 * g + i))
                for i in range(take)
            ]
            labels = {"group": f"g{g + 1}"} if groups > 1 else {}
            if points:
                series.append(Series(labels=labels, points=points))
        truncated = total > max_rows
        return Evidence(
            source=self.name,
            query=self.explain(query),
            series=series,
            truncated=truncated,
            caveats=[f"only the first {max_rows} of {total} rows"] if truncated else [],
        )
