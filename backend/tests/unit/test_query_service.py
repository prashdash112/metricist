"""Every query goes through policy and leaves an audit record."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_policy import ALICE, BOT, CONFIG, sql

from metricist.app.query import QueryRejected, QueryService
from metricist.config import StoreConfig
from metricist.connectors.base import (
    Connector,
    ExecutionContext,
    NativeQuery,
)
from metricist.connectors.errors import ConnectorUnavailable
from metricist.connectors.fake import FakeConnector, Fault
from metricist.domain.audit import AuditRecord
from metricist.domain.evidence import Evidence
from metricist.domain.plan import QueryPlan
from metricist.policy import Policy
from metricist.policy.engine import allowlist
from metricist.store.audit import AuditLog
from metricist.store.db import create_engine, store_url, upgrade

NOW = datetime(2026, 12, 2, 9, 30, tzinfo=UTC)


class Spy(FakeConnector):
    """A fake that records what reached it."""

    def __init__(self, fault: Fault | None = None) -> None:
        super().__init__(allowlist(CONFIG.sources[0]), "postgres", fault=fault)
        self.compiled: list[QueryPlan] = []
        self.contexts: list[ExecutionContext] = []

    def compile(self, plan: QueryPlan) -> NativeQuery:
        self.compiled.append(plan)
        return super().compile(plan)

    async def execute(self, query: NativeQuery, ctx: ExecutionContext) -> Evidence:
        self.contexts.append(ctx)
        return await super().execute(query, ctx)


def run[T](
    tmp_path: Path,
    use: Callable[[QueryService], Awaitable[T]],
    connectors: dict[str, Connector],
) -> tuple[T | BaseException, list[AuditRecord]]:
    async def go() -> tuple[T | BaseException, list[AuditRecord]]:
        engine = create_engine(store_url(StoreConfig(path=tmp_path / "audit.db")))
        try:
            await upgrade(engine)
            log = AuditLog(engine)
            service = QueryService(Policy(CONFIG), connectors, log, clock=lambda: NOW)
            try:
                outcome: T | BaseException = await use(service)
            except Exception as error:
                outcome = error
            return outcome, await log.recent()
        finally:
            await engine.dispose()

    return asyncio.run(go())


def test_allowed_plans_run_with_policy_limits_and_are_audited(tmp_path: Path) -> None:
    spy = Spy()
    plan = sql(group_by=["region"])
    evidence, (record,) = run(tmp_path, lambda s: s.run(plan, BOT, "api"), {"app": spy})
    assert isinstance(evidence, Evidence) and not evidence.is_empty
    assert spy.compiled == [plan]
    assert spy.contexts[0].max_rows == 2000 and spy.contexts[0].principal == BOT
    assert record.status == "ok" and record.plan == plan and record.reason is None
    assert record.principal == BOT and record.entry_point == "api" and record.at == NOW


@pytest.mark.parametrize(
    "plan",
    [sql(table="signups"), sql(group_by=["user_id"]), sql(source="billing")],
    ids=["unlisted", "sensitive", "unknown-source"],
)
def test_rejected_plans_never_reach_a_connector(
    tmp_path: Path, plan: QueryPlan
) -> None:
    spy = Spy()
    error, (record,) = run(tmp_path, lambda s: s.run(plan, ALICE, "cli"), {"app": spy})
    assert isinstance(error, QueryRejected)
    assert spy.compiled == [] and spy.contexts == []
    assert record.status == "rejected" and record.reason == error.reason
    assert record.plan == plan and record.entry_point == "cli"


def test_source_refusals_are_audited_as_rejections(tmp_path: Path) -> None:
    error, (record,) = run(
        tmp_path, lambda s: s.run(sql(), ALICE, "api"), {"app": Spy(fault="denied")}
    )
    assert isinstance(error, QueryRejected)
    assert (
        record.status == "rejected" and record.reason == "the source refused the query"
    )


def test_source_failures_are_audited_as_errors_and_raised(tmp_path: Path) -> None:
    error, (record,) = run(
        tmp_path,
        lambda s: s.run(sql(), ALICE, "api"),
        {"app": Spy(fault="unavailable")},
    )
    assert isinstance(error, ConnectorUnavailable)
    assert record.status == "error"
    assert record.reason == "unavailable: source is unreachable"


def test_unexpected_failures_are_audited_without_details(tmp_path: Path) -> None:
    class Broken(Spy):
        def compile(self, plan: QueryPlan) -> NativeQuery:
            raise RuntimeError("secret detail from a bug")

    error, (record,) = run(
        tmp_path, lambda s: s.run(sql(), ALICE, "api"), {"app": Broken()}
    )
    assert isinstance(error, RuntimeError)
    assert record.status == "error" and record.reason == "internal error"


def test_a_configured_source_without_a_connector_is_an_error(tmp_path: Path) -> None:
    error, (record,) = run(tmp_path, lambda s: s.run(sql(), ALICE, "api"), {})
    assert isinstance(error, ConnectorUnavailable)
    assert record.status == "error"


def test_requests_that_never_became_a_plan_are_audited(tmp_path: Path) -> None:
    outcome, (record,) = run(
        tmp_path, lambda s: s.reject("x" * 900, BOT, "api"), {"app": Spy()}
    )
    assert outcome is None
    assert record.plan is None and record.status == "rejected"
    assert record.reason == "x" * 500


def test_every_attempt_is_one_record(tmp_path: Path) -> None:
    async def several(s: QueryService) -> Any:
        await s.run(sql(), ALICE, "api")
        with pytest.raises(QueryRejected):
            await s.run(sql(table="signups"), ALICE, "api")
        await s.run(sql(group_by=["region"]), BOT, "cli")

    _, records = run(tmp_path, several, {"app": Spy()})
    assert sorted(r.status for r in records) == ["ok", "ok", "rejected"]
