"""The port every data source implements.

A connector compiles a validated plan into its native query without doing
any I/O, then runs that query read-only and returns `Evidence`. It knows
only the sources, tables and metrics its config allows; anything else is
rejected with a typed error from `connectors.errors`.
"""

from abc import ABC, abstractmethod
from typing import Annotated

from pydantic import Field, PositiveFloat, PositiveInt

from metricist.connectors.errors import AccessDenied, InvalidPlan
from metricist.domain.base import DomainModel
from metricist.domain.catalog import SourceKind
from metricist.domain.evidence import Evidence
from metricist.domain.names import Identifier
from metricist.domain.plan import MAX_VALUES, QueryPlan, Scalar
from metricist.domain.principal import Principal


class Capabilities(DomainModel):
    """What a source supports, so planning never asks for the impossible."""

    kind: SourceKind
    # Aggregations (Postgres) or functions (Prometheus) from the plan's
    # closed lists.
    operations: frozenset[str] = Field(min_length=1)
    time_buckets: bool


class Health(DomainModel):
    ok: bool
    # Safe to show: never connection details or driver errors.
    detail: str | None = None


class DiscoveredField(DomainModel):
    name: str = Field(min_length=1)
    sensitive: bool = False


class DiscoveredEntity(DomainModel):
    """An allowlisted table and its columns, or a metric and its labels."""

    name: str = Field(min_length=1)
    fields: list[DiscoveredField] = []
    # The column a plan's time range filters on. Tables without one can't
    # answer time-series questions.
    time_column: str | None = None

    def field(self, name: str) -> DiscoveredField | None:
        return next((f for f in self.fields if f.name == name), None)


class Discovery(DomainModel):
    source: Identifier
    entities: list[DiscoveredEntity]

    def entity(self, name: str) -> DiscoveredEntity | None:
        return next((e for e in self.entities if e.name == name), None)


Param = Scalar | Annotated[list[Scalar], Field(max_length=MAX_VALUES)]


class NativeQuery(DomainModel):
    """A compiled query. Values travel as bound parameters, not in the text."""

    source: Identifier
    text: str = Field(min_length=1)
    params: dict[str, Param] = {}
    # The unit of the values the query returns, when the compiler knows it.
    unit: str | None = None


class ExecutionContext(DomainModel):
    """Per-call limits, already reduced to what policy allows."""

    principal: Principal
    timeout_seconds: PositiveFloat
    max_rows: PositiveInt
    request_id: str | None = None


class Connector(ABC):
    """One configured data source."""

    @property
    @abstractmethod
    def name(self) -> str:
        """The source name from config."""

    @abstractmethod
    def capabilities(self) -> Capabilities: ...

    @abstractmethod
    async def health(self) -> Health:
        """Report reachability. Never raises for an unreachable source."""

    @abstractmethod
    async def discover(self) -> Discovery:
        """List only what config allowlists, with sensitive fields marked."""

    @abstractmethod
    def compile(self, plan: QueryPlan) -> NativeQuery:
        """Pure: no I/O, and the same plan always gives the same query."""

    @abstractmethod
    async def execute(self, query: NativeQuery, ctx: ExecutionContext) -> Evidence:
        """Run read-only within ctx limits; extra rows mark Evidence truncated."""

    def explain(self, query: NativeQuery) -> str:
        """The query as shown to users, and as recorded in `Evidence.query`."""
        return query.text

    async def close(self) -> None:
        """Release connections and clients. Safe to call more than once."""
        return None


def check_plan(
    plan: QueryPlan, *, source: str, kind: SourceKind, discovery: Discovery
) -> DiscoveredEntity:
    """Reject plans for another source, or that reach past the allowlist.

    Sensitive fields may only be counted distinct: grouping by them, other
    aggregates (min or max would print values) and filters (which can
    probe for one person) are denied.
    """
    if plan.kind != kind or plan.source != source:
        raise InvalidPlan(source, f"plan is for {plan.kind} source {plan.source!r}")
    target = plan.table if plan.kind == "postgres" else plan.metric
    entity = discovery.entity(target)
    if entity is None:
        raise InvalidPlan(source, f"{target!r} is not allowlisted")

    if plan.kind == "postgres":
        filtered = [f.field for f in plan.filters]
        aggregated = [plan.column] if plan.column else []
    else:
        filtered = [m.label for m in plan.matchers]
        aggregated = []
    for name in [*aggregated, *filtered, *plan.group_by]:
        if entity.field(name) is None:
            raise InvalidPlan(source, f"{target}.{name} is not allowlisted")

    def sensitive(name: str) -> bool:
        found = entity.field(name)
        return found is not None and found.sensitive

    for name in [*filtered, *plan.group_by]:
        if sensitive(name):
            raise AccessDenied(source, f"{target}.{name} is sensitive")
    if plan.kind == "postgres" and plan.column and sensitive(plan.column):
        if plan.aggregation != "count_distinct":
            raise AccessDenied(source, f"{target}.{plan.column} is sensitive")
    return entity
