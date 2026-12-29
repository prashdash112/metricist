"""Policy decides from config alone whether a plan may run."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from metricist.config import Config
from metricist.domain.plan import PostgresPlan, PrometheusPlan, QueryPlan
from metricist.domain.principal import Principal
from metricist.policy import Policy, PolicyViolation

CONFIG = Config.model_validate(
    {
        "version": 1,
        "sources": [
            {
                "kind": "postgres",
                "name": "app",
                "dsn": "${DSN}",
                "tables": [
                    {
                        "name": "logins",
                        "time_column": "occurred_at",
                        "columns": [
                            "occurred_at",
                            "region",
                            {"name": "user_id", "sensitive": True},
                        ],
                    },
                    {"name": "plans", "columns": ["name"]},
                ],
            },
            {
                "kind": "prometheus",
                "name": "metrics",
                "url": "http://localhost:9090",
                "metrics": [
                    {
                        "name": "http_requests_total",
                        "labels": ["service", {"name": "client_ip", "sensitive": True}],
                    }
                ],
            },
        ],
        "policy": {
            "max_time_range_days": 30,
            "max_rows": 2000,
            "max_series": 50,
            "query_timeout_seconds": 12,
        },
    },
    context={"env": {"DSN": "postgresql://u:changeme-local-only@h/app"}},
)
ALICE = Principal(id="alice", kind="human")
BOT = Principal(id="bot1", kind="agent", on_behalf_of="alice")
END = datetime(2026, 12, 1, tzinfo=UTC)


def window(days: float) -> dict[str, datetime]:
    return {"start": END - timedelta(days=days), "end": END}


def sql(**changes: Any) -> PostgresPlan:
    fields: dict[str, Any] = {
        "kind": "postgres",
        "source": "app",
        "table": "logins",
        "aggregation": "count",
        "time_range": window(7),
    }
    return PostgresPlan.model_validate(fields | changes)


def promql(**changes: Any) -> PrometheusPlan:
    fields: dict[str, Any] = {
        "kind": "prometheus",
        "source": "metrics",
        "metric": "http_requests_total",
        "function": "rate",
        "time_range": window(7),
    }
    return PrometheusPlan.model_validate(fields | changes)


@pytest.mark.parametrize("principal", [ALICE, BOT], ids=["human", "agent"])
def test_allowed_plans_get_the_configured_limits(principal: Principal) -> None:
    ctx = Policy(CONFIG).validate(sql(group_by=["region"]), principal)
    assert ctx.principal == principal
    assert ctx.timeout_seconds == 12 and ctx.max_rows == 2000


def test_counting_a_sensitive_column_distinct_is_allowed() -> None:
    plan = sql(aggregation="count_distinct", column="user_id")
    Policy(CONFIG).validate(plan, ALICE)


@pytest.mark.parametrize(
    ("plan", "reason"),
    [
        (sql(source="billing"), "unknown source 'billing'"),
        (promql(source="app"), "plan is for prometheus source 'app'"),
        (sql(table="signups"), "'signups' is not allowlisted"),
        (sql(group_by=["method"]), "logins.method is not allowlisted"),
        (sql(group_by=["user_id"]), "logins.user_id is sensitive"),
        (
            sql(filters=[{"field": "user_id", "op": "eq", "value": 7}]),
            "logins.user_id is sensitive",
        ),
        (sql(aggregation="max", column="user_id"), "logins.user_id is sensitive"),
        (sql(table="plans"), "plans has no time column"),
        (sql(time_range=window(31)), "longer than 30 days"),
        (sql(limit=2001), "limit is above the allowed 2000"),
        (promql(metric="up"), "'up' is not allowlisted"),
        (promql(group_by=["client_ip"]), "http_requests_total.client_ip is sensitive"),
        (promql(limit=51), "limit is above the allowed 50"),
        (promql(time_range=window(30.5)), "longer than 30 days"),
    ],
    ids=[
        "unknown-source",
        "wrong-kind",
        "unlisted-table",
        "unlisted-column",
        "sensitive-group",
        "sensitive-filter",
        "sensitive-aggregate",
        "no-time-column",
        "long-range",
        "row-limit",
        "unlisted-metric",
        "sensitive-label",
        "series-limit",
        "long-prometheus-range",
    ],
)
def test_disallowed_plans_are_rejected_with_a_reason(
    plan: QueryPlan, reason: str
) -> None:
    with pytest.raises(PolicyViolation) as caught:
        Policy(CONFIG).validate(plan, BOT)
    assert reason in caught.value.reason


def test_ranges_at_the_limit_are_allowed() -> None:
    Policy(CONFIG).validate(sql(time_range=window(30)), ALICE)
    Policy(CONFIG).validate(promql(limit=50), ALICE)
