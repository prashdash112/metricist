"""Compiled SQL for every plan shape, compared against exact expected text."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from metricist.config import PostgresSource
from metricist.connectors import errors
from metricist.connectors.base import DiscoveredEntity, DiscoveredField
from metricist.connectors.postgres import PostgresConnector
from metricist.connectors.postgres.compiler import compile_plan, driver_params
from metricist.domain.plan import PostgresPlan

LOGINS = DiscoveredEntity(
    name="logins",
    time_column="occurred_at",
    fields=[
        DiscoveredField(name=name)
        for name in ("occurred_at", "user_id", "success", "method", "region")
    ],
)
WINDOW = "WHERE logins.occurred_at >= :start AND logins.occurred_at < :end"
END = datetime(2026, 12, 1, tzinfo=UTC)
TIMES = {"start": "2026-11-01T00:00:00+00:00", "end": "2026-12-01T00:00:00+00:00"}


def plan(**changes: Any) -> PostgresPlan:
    fields: dict[str, Any] = {
        "kind": "postgres",
        "source": "app",
        "table": "logins",
        "aggregation": "count",
        "time_range": {
            "start": datetime(2026, 11, 1, tzinfo=UTC),
            "end": datetime(2026, 12, 1, tzinfo=UTC),
        },
    }
    return PostgresPlan.model_validate(fields | changes)


def sql(p: PostgresPlan, entity: DiscoveredEntity = LOGINS, **kw: bool) -> str:
    return compile_plan(p, entity, **kw).text


@pytest.mark.parametrize(
    ("changes", "selected"),
    [
        ({}, "count(*)"),
        ({"column": "user_id"}, "count(logins.user_id)"),
        (
            {"aggregation": "count_distinct", "column": "user_id"},
            "count(DISTINCT logins.user_id)",
        ),
        ({"aggregation": "sum", "column": "user_id"}, "sum(logins.user_id)"),
        ({"aggregation": "avg", "column": "user_id"}, "avg(logins.user_id)"),
        ({"aggregation": "min", "column": "user_id"}, "min(logins.user_id)"),
        ({"aggregation": "max", "column": "user_id"}, "max(logins.user_id)"),
        (
            {"aggregation": "percentile", "column": "user_id", "percentile": 0.95},
            "percentile_cont(:fraction) WITHIN GROUP (ORDER BY logins.user_id)",
        ),
    ],
    ids=["count", "count-column", "distinct", "sum", "avg", "min", "max", "pXX"],
)
def test_aggregations(changes: dict[str, Any], selected: str) -> None:
    assert sql(plan(**changes)) == (
        f"SELECT {selected} AS value FROM logins {WINDOW} LIMIT :limit"
    )


def test_percentile_fraction_is_a_parameter() -> None:
    query = compile_plan(
        plan(aggregation="percentile", column="user_id", percentile=0.95), LOGINS
    )
    assert query.params == {**TIMES, "fraction": 0.95, "limit": 1000}


@pytest.mark.parametrize("unit", ["minute", "hour", "day", "week", "month"])
def test_buckets_use_date_trunc(unit: str) -> None:
    bucket = f"date_trunc('{unit}', logins.occurred_at)"
    assert sql(plan(bucket=unit)) == (
        f"SELECT {bucket} AS bucket, count(*) AS value FROM logins {WINDOW}"
        f" GROUP BY {bucket} ORDER BY bucket LIMIT :limit"
    )


@pytest.mark.parametrize("unit", ["minute", "hour", "day", "week", "month"])
def test_buckets_use_time_bucket_on_timescaledb(unit: str) -> None:
    bucket = f"time_bucket(INTERVAL '1 {unit}', logins.occurred_at)"
    assert sql(plan(bucket=unit), timescale=True) == (
        f"SELECT {bucket} AS bucket, count(*) AS value FROM logins {WINDOW}"
        f" GROUP BY {bucket} ORDER BY bucket LIMIT :limit"
    )


def test_bucketed_groups_are_ordered_by_time_then_group() -> None:
    bucket = "date_trunc('hour', logins.occurred_at)"
    assert sql(plan(bucket="hour", group_by=["region"])) == (
        f"SELECT {bucket} AS bucket, logins.region, count(*) AS value"
        f" FROM logins {WINDOW} GROUP BY {bucket}, logins.region"
        " ORDER BY bucket, logins.region LIMIT :limit"
    )


def test_groups_without_a_bucket_are_top_n_by_value() -> None:
    query = compile_plan(plan(group_by=["region", "method"], limit=5), LOGINS)
    assert query.text == (
        "SELECT logins.region, logins.method, count(*) AS value"
        f" FROM logins {WINDOW} GROUP BY logins.region, logins.method"
        " ORDER BY value DESC NULLS LAST, logins.region, logins.method"
        " LIMIT :limit"
    )
    assert query.params["limit"] == 5


@pytest.mark.parametrize(
    ("op", "field", "value", "condition", "params"),
    [
        ("eq", "region", "eu-west", "logins.region = :f0", {"f0": "eu-west"}),
        ("neq", "region", "eu-west", "logins.region != :f0", {"f0": "eu-west"}),
        ("gt", "user_id", 10, "logins.user_id > :f0", {"f0": 10}),
        ("gte", "user_id", 10, "logins.user_id >= :f0", {"f0": 10}),
        ("lt", "user_id", 10, "logins.user_id < :f0", {"f0": 10}),
        ("lte", "user_id", 10, "logins.user_id <= :f0", {"f0": 10}),
        (
            "in",
            "region",
            ["eu-west", "us-east"],
            "logins.region IN (:f0_1, :f0_2)",
            {"f0_1": "eu-west", "f0_2": "us-east"},
        ),
        (
            "not_in",
            "method",
            ["sso"],
            "(logins.method NOT IN (:f0_1))",
            {"f0_1": "sso"},
        ),
    ],
)
def test_filter_operators(
    op: str, field: str, value: Any, condition: str, params: dict[str, Any]
) -> None:
    query = compile_plan(
        plan(filters=[{"field": field, "op": op, "value": value}]), LOGINS
    )
    assert query.text == (
        f"SELECT count(*) AS value FROM logins {WINDOW} AND {condition} LIMIT :limit"
    )
    assert query.params == {**TIMES, **params, "limit": 1000}


def test_several_filters_are_combined_with_and() -> None:
    filters = [
        {"field": "success", "op": "eq", "value": False},
        {"field": "method", "op": "eq", "value": "sso"},
    ]
    assert sql(plan(filters=filters)) == (
        f"SELECT count(*) AS value FROM logins {WINDOW}"
        " AND logins.success = :f0 AND logins.method = :f1 LIMIT :limit"
    )


def test_schema_qualified_and_reserved_names_are_quoted() -> None:
    users = DiscoveredEntity(
        name="auth.user",
        time_column="order",
        fields=[DiscoveredField(name="plan"), DiscoveredField(name="order")],
    )
    assert sql(plan(table="auth.user", group_by=["plan"]), users) == (
        'SELECT auth."user".plan, count(*) AS value FROM auth."user"'
        ' WHERE auth."user"."order" >= :start AND auth."user"."order" < :end'
        ' GROUP BY auth."user".plan ORDER BY value DESC NULLS LAST,'
        ' auth."user".plan LIMIT :limit'
    )


@pytest.mark.parametrize("bucket", [None, "day"])
def test_every_query_needs_a_time_column(bucket: str | None) -> None:
    untimed = LOGINS.model_copy(update={"time_column": None})
    with pytest.raises(errors.InvalidPlan, match="no time column"):
        compile_plan(plan(bucket=bucket), untimed)


@pytest.mark.parametrize("name", ["value", "bucket"])
def test_groups_cant_share_a_name_with_an_output_column(name: str) -> None:
    entity = LOGINS.model_copy(
        update={"fields": [*LOGINS.fields, DiscoveredField(name=name)]}
    )
    with pytest.raises(errors.InvalidPlan, match=f"can't group by {name}"):
        compile_plan(plan(group_by=[name]), entity)


def test_compiling_is_deterministic() -> None:
    p = plan(
        bucket="day",
        group_by=["region"],
        filters=[
            {"field": "region", "op": "in", "value": ["b", "a"]},
        ],
    )
    assert compile_plan(p, LOGINS) == compile_plan(p, LOGINS)


@pytest.mark.parametrize(
    "hostile",
    ["'; DROP TABLE users; --", "eu-west' OR '1'='1", "1; SELECT pg_sleep(9)", "$1"],
)
def test_filter_values_never_reach_the_sql_text(hostile: str) -> None:
    query = compile_plan(
        plan(filters=[{"field": "region", "op": "eq", "value": hostile}]), LOGINS
    )
    assert hostile not in query.text
    assert query.params["f0"] == hostile


def test_driver_params_turn_the_time_range_back_into_datetimes() -> None:
    params = driver_params(compile_plan(plan(), LOGINS))
    assert params["start"] == datetime(2026, 11, 1, tzinfo=UTC)
    assert params["end"] == datetime(2026, 12, 1, tzinfo=UTC)
    assert params["limit"] == 1000


def connector(**options: int) -> PostgresConnector:
    source = PostgresSource.model_validate(
        {
            "kind": "postgres",
            "name": "app",
            "dsn": "${DSN}",
            "tables": [
                {
                    "name": "logins",
                    "time_column": "occurred_at",
                    "columns": ["occurred_at", "region"],
                },
                {
                    "name": "users",
                    "time_column": "created_at",
                    "columns": ["created_at", {"name": "email", "sensitive": True}],
                },
                {"name": "plans", "columns": ["name"]},
            ],
        },
        context={"env": {"DSN": "postgresql://u:changeme-local-only@localhost/app"}},
    )
    return PostgresConnector(source, **options)


def test_connector_compiles_against_the_config_allowlist() -> None:
    query = connector().compile(plan(bucket="day", group_by=["region"]))
    assert query.source == "app"
    assert query.text.startswith("SELECT date_trunc('day', logins.occurred_at)")


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"table": "signups"}, errors.InvalidPlan),
        ({"group_by": ["method"]}, errors.InvalidPlan),
        ({"table": "users", "group_by": ["email"]}, errors.AccessDenied),
        ({"source": "other"}, errors.InvalidPlan),
        ({"table": "plans"}, errors.InvalidPlan),
        (
            {"time_range": {"start": datetime(2025, 1, 1, tzinfo=UTC), "end": END}},
            errors.InvalidPlan,
        ),
    ],
    ids=[
        "unlisted-table",
        "unlisted-column",
        "sensitive",
        "other-source",
        "no-time-column",
        "huge-range",
    ],
)
def test_connector_rejects_plans_before_building_sql(
    changes: dict[str, Any], error: type[errors.ConnectorError]
) -> None:
    with pytest.raises(error):
        connector().compile(plan(**changes))


@pytest.mark.parametrize(("days", "allowed"), [(30, True), (31, False)])
def test_the_longest_range_is_configurable(days: int, allowed: bool) -> None:
    p = plan(time_range={"start": END - timedelta(days=days), "end": END})
    if allowed:
        connector(max_range_days=30).compile(p)
    else:
        with pytest.raises(errors.InvalidPlan, match="longer than 30 days"):
            connector(max_range_days=30).compile(p)
