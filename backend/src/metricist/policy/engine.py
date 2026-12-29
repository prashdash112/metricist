"""One place that decides whether a plan may run, and within which limits.

Every execution path calls `Policy.validate` before a connector sees the
plan. It checks the plan against the server config alone, so a source
that's down or a connector bug can't widen what's allowed. Per-principal
rules come later; today every principal gets the same allowlist.
"""

from metricist.config import Config, PostgresSource, PrometheusSource, Source
from metricist.connectors.base import (
    DiscoveredEntity,
    DiscoveredField,
    Discovery,
    ExecutionContext,
    check_plan,
)
from metricist.connectors.errors import ConnectorError
from metricist.domain.plan import PostgresPlan, QueryPlan
from metricist.domain.principal import Principal


class PolicyViolation(Exception):
    """The plan isn't allowed. The reason is safe to show the caller."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def allowlist(source: Source) -> Discovery:
    """What config allows for a source, in the shape connectors check against."""
    if isinstance(source, PostgresSource):
        entities = [
            DiscoveredEntity(
                name=table.name,
                time_column=table.time_column,
                fields=[
                    DiscoveredField(name=c.name, sensitive=c.sensitive)
                    for c in table.columns
                ],
            )
            for table in source.tables
        ]
    else:
        entities = [
            DiscoveredEntity(
                name=metric.name,
                fields=[
                    DiscoveredField(name=label.name, sensitive=label.sensitive)
                    for label in metric.labels
                ],
            )
            for metric in source.metrics
        ]
    return Discovery(source=source.name, entities=entities)


class Policy:
    def __init__(self, config: Config) -> None:
        self._limits = config.policy
        self._sources: dict[str, Source] = {s.name: s for s in config.sources}
        self._allowlists = {s.name: allowlist(s) for s in config.sources}

    def validate(self, plan: QueryPlan, principal: Principal) -> ExecutionContext:
        """The limits to run `plan` with, or PolicyViolation."""
        source = self._sources.get(plan.source)
        if source is None:
            raise PolicyViolation(f"unknown source {plan.source!r}")
        try:
            entity = check_plan(
                plan,
                source=source.name,
                kind=source.kind,
                discovery=self._allowlists[source.name],
            )
        except ConnectorError as error:
            raise PolicyViolation(error.message) from None

        if isinstance(plan, PostgresPlan) and entity.time_column is None:
            raise PolicyViolation(
                f"{plan.table} has no time column, and every query needs a time range"
            )
        days = self._limits.max_time_range_days
        if plan.time_range.duration.total_seconds() > days * 86400:
            raise PolicyViolation(f"time range is longer than {days} days")
        cap = (
            self._limits.max_series
            if isinstance(source, PrometheusSource)
            else self._limits.max_rows
        )
        if plan.limit > cap:
            raise PolicyViolation(f"limit is above the allowed {cap}")

        return ExecutionContext(
            principal=principal,
            timeout_seconds=self._limits.query_timeout_seconds,
            max_rows=self._limits.max_rows,
        )
