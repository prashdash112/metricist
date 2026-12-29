"""The contract every connector must pass.

To test a connector, subclass `ConnectorContract` in a module named
`test_<connector>.py`, name the class `Test...`, and override the fixtures
below. `failing` may return None for faults a backend can't simulate; those
tests are skipped. Real backends mark their module `integration`. Every
test is async so fixtures can be async too, and close what they open on
the test's event loop.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import get_args

import pytest

from metricist.connectors.base import Connector, ExecutionContext
from metricist.connectors.errors import (
    AccessDenied,
    ConnectorError,
    ConnectorTimeout,
    ConnectorUnavailable,
    InvalidPlan,
    ResultTooLarge,
)
from metricist.domain.evidence import Evidence
from metricist.domain.plan import (
    PostgresAggregation,
    PostgresPlan,
    PrometheusFunction,
    PrometheusPlan,
    QueryPlan,
)
from metricist.domain.principal import Principal
from metricist.domain.time_range import TimeRange

Failing = Callable[[str], Connector | None]

FAULTS: dict[str, type[ConnectorError]] = {
    "timeout": ConnectorTimeout,
    "unavailable": ConnectorUnavailable,
    "denied": AccessDenied,
    "too_large": ResultTooLarge,
}


def context(*, max_rows: int = 1000, timeout_seconds: float = 5.0) -> ExecutionContext:
    return ExecutionContext(
        principal=Principal(id="contract-tests", kind="human"),
        timeout_seconds=timeout_seconds,
        max_rows=max_rows,
    )


def a_week() -> TimeRange:
    end = datetime(2026, 12, 1, tzinfo=UTC)
    return TimeRange(start=end - timedelta(days=7), end=end)


def other_kind(plan: QueryPlan) -> QueryPlan:
    """A valid plan of the other kind, aimed at the same source name."""
    if isinstance(plan, PostgresPlan):
        return PrometheusPlan(
            kind="prometheus",
            source=plan.source,
            metric="up",
            function="value",
            time_range=plan.time_range,
        )
    return PostgresPlan(
        kind="postgres",
        source=plan.source,
        table="t",
        aggregation="count",
        time_range=plan.time_range,
    )


async def run(
    connector: Connector,
    plan: QueryPlan,
    *,
    max_rows: int = 1000,
    timeout_seconds: float = 5.0,
) -> Evidence:
    ctx = context(max_rows=max_rows, timeout_seconds=timeout_seconds)
    return await connector.execute(connector.compile(plan), ctx)


class ConnectorContract:
    @pytest.fixture
    def connector(self) -> Connector:
        raise NotImplementedError

    @pytest.fixture
    def valid_plan(self) -> QueryPlan:
        """Allowlisted, grouped by one non-sensitive field, more than one row."""
        raise NotImplementedError

    @pytest.fixture
    def unlisted_plan(self) -> QueryPlan:
        """Names a table or metric the allowlist doesn't contain."""
        raise NotImplementedError

    @pytest.fixture
    def sensitive_plan(self) -> QueryPlan:
        """Groups by a field the allowlist marks sensitive."""
        raise NotImplementedError

    @pytest.fixture
    def failing(self) -> Failing:
        """Build a connector that fails with the named fault, or None."""
        raise NotImplementedError

    @pytest.fixture
    def secrets(self) -> list[str]:
        """Strings (passwords, DSNs, hosts) no error may contain."""
        raise NotImplementedError

    @pytest.mark.anyio
    async def test_capabilities_use_the_plan_vocabulary(
        self, connector: Connector, valid_plan: QueryPlan
    ) -> None:
        caps = connector.capabilities()
        assert caps.kind == valid_plan.kind
        vocabulary = (
            PostgresAggregation if caps.kind == "postgres" else PrometheusFunction
        )
        assert caps.operations <= set(get_args(vocabulary))

    @pytest.mark.anyio
    async def test_healthy_source_reports_ok(self, connector: Connector) -> None:
        assert (await connector.health()).ok

    @pytest.mark.anyio
    async def test_discovery_covers_the_valid_plan(
        self, connector: Connector, valid_plan: QueryPlan
    ) -> None:
        discovery = await connector.discover()
        assert discovery.source == connector.name
        names = [entity.name for entity in discovery.entities]
        assert len(names) == len(set(names))
        target = (
            valid_plan.table if valid_plan.kind == "postgres" else valid_plan.metric
        )
        assert target in names

    @pytest.mark.anyio
    async def test_compile_is_deterministic(
        self, connector: Connector, valid_plan: QueryPlan
    ) -> None:
        first = connector.compile(valid_plan)
        assert first == connector.compile(valid_plan)
        assert first.source == connector.name

    @pytest.mark.anyio
    async def test_compile_rejects_unlisted_targets(
        self, connector: Connector, unlisted_plan: QueryPlan
    ) -> None:
        with pytest.raises(InvalidPlan):
            connector.compile(unlisted_plan)

    @pytest.mark.anyio
    async def test_compile_rejects_other_sources_and_kinds(
        self, connector: Connector, valid_plan: QueryPlan
    ) -> None:
        with pytest.raises(InvalidPlan):
            connector.compile(valid_plan.model_copy(update={"source": "elsewhere"}))
        with pytest.raises(InvalidPlan):
            connector.compile(other_kind(valid_plan))

    @pytest.mark.anyio
    async def test_compile_refuses_sensitive_outputs(
        self, connector: Connector, sensitive_plan: QueryPlan
    ) -> None:
        with pytest.raises(AccessDenied):
            connector.compile(sensitive_plan)

    @pytest.mark.anyio
    async def test_execute_returns_explained_evidence(
        self, connector: Connector, valid_plan: QueryPlan
    ) -> None:
        query = connector.compile(valid_plan)
        evidence = await connector.execute(query, context())
        assert evidence.source == connector.name
        assert evidence.query == connector.explain(query)
        assert not evidence.is_empty
        assert not evidence.truncated

    @pytest.mark.anyio
    async def test_execute_rejects_queries_for_other_sources(
        self, connector: Connector, valid_plan: QueryPlan
    ) -> None:
        query = connector.compile(valid_plan).model_copy(update={"source": "elsewhere"})
        with pytest.raises(InvalidPlan):
            await connector.execute(query, context())

    @pytest.mark.anyio
    async def test_row_cap_truncates_with_a_caveat(
        self, connector: Connector, valid_plan: QueryPlan
    ) -> None:
        evidence = await run(connector, valid_plan, max_rows=1)
        assert sum(len(series.points) for series in evidence.series) <= 1
        assert evidence.truncated and evidence.caveats

    @pytest.mark.anyio
    @pytest.mark.parametrize("fault", FAULTS)
    async def test_failures_are_typed(
        self, failing: Failing, valid_plan: QueryPlan, fault: str
    ) -> None:
        broken = failing(fault)
        if broken is None:
            pytest.skip(f"{fault} can't be simulated for this backend")
        with pytest.raises(FAULTS[fault]):
            await run(broken, valid_plan, timeout_seconds=0.05)

    @pytest.mark.anyio
    async def test_unavailable_source_reports_unhealthy(self, failing: Failing) -> None:
        broken = failing("unavailable")
        if broken is None:
            pytest.skip("unavailable can't be simulated for this backend")
        assert not (await broken.health()).ok

    @pytest.mark.anyio
    async def test_errors_carry_no_secrets(
        self, failing: Failing, valid_plan: QueryPlan, secrets: list[str]
    ) -> None:
        messages: list[str] = []
        for fault in FAULTS:
            broken = failing(fault)
            if broken is None:
                continue
            health = await broken.health()
            messages.append(health.detail or "")
            try:
                await run(broken, valid_plan, timeout_seconds=0.05)
            except ConnectorError as error:
                messages.append(str(error))
        assert messages
        for secret in secrets:
            assert not any(secret in message for message in messages), secret
