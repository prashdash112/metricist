from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from metricist.domain.plan import (
    MAX_LIMIT,
    Filter,
    PostgresPlan,
    PostgresTemplate,
    PrometheusPlan,
    PrometheusTemplate,
    QueryPlan,
)
from metricist.domain.time_range import TimeRange

PLAN: TypeAdapter[PostgresPlan | PrometheusPlan] = TypeAdapter(QueryPlan)
WINDOW = {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"}


def postgres(**changes: Any) -> dict[str, Any]:
    return {
        "kind": "postgres",
        "source": "app_db",
        "table": "logins",
        "aggregation": "count",
        "time_range": WINDOW,
        "bucket": "day",
        "filters": [{"field": "success", "op": "eq", "value": False}],
        "group_by": ["region"],
        **changes,
    }


def prometheus(**changes: Any) -> dict[str, Any]:
    return {
        "kind": "prometheus",
        "source": "metrics",
        "metric": "http_request_duration_seconds",
        "function": "quantile",
        "quantile": 0.95,
        "time_range": WINDOW,
        "matchers": [{"label": "service", "op": "in", "value": ["api", "auth"]}],
        "group_by": ["service"],
        **changes,
    }


def error_for(data: dict[str, Any]) -> str:
    with pytest.raises(ValidationError) as info:
        PLAN.validate_python(data)
    return str(info.value)


def test_kind_selects_the_plan_variant() -> None:
    assert isinstance(PLAN.validate_python(postgres()), PostgresPlan)
    assert isinstance(PLAN.validate_python(prometheus()), PrometheusPlan)


def test_plans_round_trip_through_json() -> None:
    for data in (postgres(), prometheus()):
        plan = PLAN.validate_python(data)
        assert PLAN.validate_json(PLAN.dump_json(plan)) == plan


def test_time_range_accepts_offsets_and_reports_duration() -> None:
    window = TimeRange.model_validate(
        {"start": "2026-11-01T00:00:00+05:30", "end": "2026-11-02T00:00:00+05:30"}
    )
    assert window.duration.days == 1


@pytest.mark.parametrize(
    ("window", "expected"),
    [
        (
            {"start": "2026-12-01T00:00:00Z", "end": "2026-11-01T00:00:00Z"},
            "start must be before end",
        ),
        (
            {"start": "2026-11-01T00:00:00Z", "end": "2026-11-01T00:00:00Z"},
            "start must be before end",
        ),
        (
            {"start": "2026-11-01T00:00:00", "end": "2026-12-01T00:00:00Z"},
            "Input should have timezone info",
        ),
        ({"start": "yesterday", "end": "2026-12-01T00:00:00Z"}, "datetime"),
        ({"start": "2026-11-01T00:00:00Z"}, "Field required"),
    ],
)
def test_rejects_bad_time_ranges(window: dict[str, str], expected: str) -> None:
    assert expected in error_for(postgres(time_range=window))


def test_rejects_a_naive_datetime_object() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        TimeRange(start=datetime(2026, 11, 1), end=datetime(2026, 12, 1, tzinfo=UTC))


@pytest.mark.parametrize(
    "data",
    [
        postgres(aggregation="median", column="duration_ms"),
        postgres(aggregation="raw_sql"),
        prometheus(function="topk", quantile=None),
        prometheus(function="label_replace", quantile=None),
    ],
)
def test_rejects_unknown_aggregations(data: dict[str, Any]) -> None:
    assert "Input should be" in error_for(data)


@pytest.mark.parametrize(
    "data",
    [
        postgres(limit=MAX_LIMIT + 1),
        postgres(limit=0),
        prometheus(limit=10**9),
        postgres(group_by=["a", "b", "c", "d", "e", "f"]),
        postgres(filters=[{"field": "region", "op": "eq", "value": "eu"}] * 21),
        postgres(filters=[{"field": "region", "op": "in", "value": ["x"] * 101}]),
    ],
)
def test_rejects_oversized_limits(data: dict[str, Any]) -> None:
    error_for(data)


def test_accepts_the_largest_allowed_limit() -> None:
    assert PLAN.validate_python(postgres(limit=MAX_LIMIT)).limit == MAX_LIMIT


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (postgres(aggregation="sum"), "sum needs a column"),
        (
            postgres(aggregation="percentile", column="duration_ms"),
            "percentile is set if and only if",
        ),
        (postgres(percentile=0.9), "percentile is set if and only if"),
        (
            postgres(aggregation="percentile", column="duration_ms", percentile=95),
            "less than 1",
        ),
        (prometheus(quantile=None), "quantile is set if and only if"),
        (prometheus(function="rate"), "quantile is set if and only if"),
        (postgres(group_by=["region", "region"]), "duplicate group_by fields"),
    ],
)
def test_rejects_inconsistent_shapes(data: dict[str, Any], expected: str) -> None:
    assert expected in error_for(data)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (postgres(table="logins; drop table users"), "String should match pattern"),
        (postgres(group_by=["region) --"]), "String should match pattern"),
        (prometheus(metric='up{job="x"}'), "String should match pattern"),
        (
            prometheus(matchers=[{"label": "service", "op": "regex", "value": ".*"}]),
            "Input should be",
        ),
        (postgres(kind="mysql"), "does not match any of the expected tags"),
        (postgres(host="db.internal"), "Extra inputs are not permitted"),
        (prometheus(url="http://evil"), "Extra inputs are not permitted"),
    ],
)
def test_rejects_hostile_or_unknown_fields(data: dict[str, Any], expected: str) -> None:
    assert expected in error_for(data)


@pytest.mark.parametrize(
    ("op", "value", "expected"),
    [
        ("in", "eu", "in needs a non-empty list"),
        ("not_in", [], "not_in needs a non-empty list"),
        ("eq", ["eu", "us"], "eq needs a single value"),
        ("eq", {"$ne": 1}, "Input should be"),
    ],
)
def test_filter_values_match_their_operator(
    op: str, value: object, expected: str
) -> None:
    data = postgres(filters=[{"field": "region", "op": op, "value": value}])
    assert expected in error_for(data)


def test_filter_values_are_not_coerced() -> None:
    plan = PLAN.validate_python(
        postgres(filters=[{"field": "attempts", "op": "gt", "value": "3"}])
    )
    assert isinstance(plan, PostgresPlan)
    assert plan.filters[0].value == "3"


def test_templates_build_full_plans_with_the_questions_parts() -> None:
    window = TimeRange(
        start=datetime(2026, 11, 1, tzinfo=UTC), end=datetime(2026, 12, 1, tzinfo=UTC)
    )
    template = PostgresTemplate.model_validate(
        {
            "kind": "postgres",
            "source": "app_db",
            "table": "logins",
            "aggregation": "count",
            "filters": [{"field": "success", "op": "eq", "value": False}],
        }
    )
    plan = template.plan(
        time_range=window,
        group_by=["region"],
        filters=[Filter(field="method", op="eq", value="sso")],
        bucket="day",
        limit=10,
    )
    assert [f.field for f in plan.filters] == ["success", "method"]
    assert plan.group_by == ["region"] and plan.bucket == "day" and plan.limit == 10
    assert template.plan(time_range=window).limit == 1000

    prom = PrometheusTemplate.model_validate(
        {
            "kind": "prometheus",
            "source": "metrics",
            "metric": "http_request_duration_seconds",
            "function": "quantile",
            "quantile": 0.95,
        }
    )
    assert prom.plan(time_range=window, group_by=["service"]).quantile == 0.95


def test_templates_are_checked_like_plans() -> None:
    with pytest.raises(ValidationError, match="sum needs a column"):
        PostgresTemplate.model_validate(
            {"kind": "postgres", "source": "a", "table": "t", "aggregation": "sum"}
        )
