from datetime import UTC, datetime
from typing import Any

import pytest

from metricist.connectors import errors
from metricist.connectors.base import (
    DiscoveredEntity,
    DiscoveredField,
    Discovery,
    check_plan,
)
from metricist.domain.plan import PostgresPlan
from metricist.domain.time_range import TimeRange

DISCOVERY = Discovery(
    source="app",
    entities=[
        DiscoveredEntity(
            name="users",
            fields=[
                DiscoveredField(name="plan"),
                DiscoveredField(name="email", sensitive=True),
            ],
        )
    ],
)


def plan(**changes: Any) -> PostgresPlan:
    fields: dict[str, Any] = {
        "kind": "postgres",
        "source": "app",
        "table": "users",
        "aggregation": "count",
        "time_range": TimeRange(
            start=datetime(2026, 11, 1, tzinfo=UTC),
            end=datetime(2026, 12, 1, tzinfo=UTC),
        ),
    }
    return PostgresPlan.model_validate(fields | changes)


def check(p: PostgresPlan) -> None:
    check_plan(p, source="app", kind="postgres", discovery=DISCOVERY)


def test_allowlisted_plan_passes() -> None:
    check(
        plan(group_by=["plan"], filters=[{"field": "plan", "op": "eq", "value": "pro"}])
    )


def test_counting_distinct_sensitive_values_is_allowed() -> None:
    check(plan(aggregation="count_distinct", column="email"))


@pytest.mark.parametrize(
    "changes",
    [
        {"aggregation": "max", "column": "email"},
        {"filters": [{"field": "email", "op": "eq", "value": "user1@example.com"}]},
        {"group_by": ["email"]},
    ],
    ids=["aggregate", "filter", "group_by"],
)
def test_other_uses_of_sensitive_fields_are_denied(changes: dict[str, Any]) -> None:
    with pytest.raises(errors.AccessDenied):
        check(plan(**changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"aggregation": "sum", "column": "password"},
        {"filters": [{"field": "region", "op": "eq", "value": "eu-west"}]},
        {"group_by": ["region"]},
    ],
    ids=["column", "filter", "group_by"],
)
def test_unlisted_columns_are_invalid(changes: dict[str, Any]) -> None:
    with pytest.raises(errors.InvalidPlan, match="not allowlisted"):
        check(plan(**changes))


def test_error_codes_are_distinct_and_messages_name_the_source() -> None:
    kinds = errors.ConnectorError.__subclasses__()
    assert len(kinds) == 5
    assert len({kind.code for kind in kinds}) == len(kinds)
    error = errors.ConnectorTimeout("app", "query exceeded 30s")
    assert str(error) == "app: query exceeded 30s"
    assert (error.source, error.message) == ("app", "query exceeded 30s")
