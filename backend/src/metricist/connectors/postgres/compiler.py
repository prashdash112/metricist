"""Postgres plans to SQL, built with SQLAlchemy Core.

The SQL text holds only allowlisted names and fixed keywords; every value
from the plan is a bound parameter. Bucket units are the one exception:
they come from the plan's closed list and are written into the text,
because Postgres can't match a bound parameter in GROUP BY to the same
expression in SELECT.

Every query filters on the table's time column, so a table without one
can't be queried. Results come back ordered: by bucket when there is one,
otherwise by value from largest with empty values last, so LIMIT gives the
top N groups.
"""

import operator
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Select,
    bindparam,
    column,
    distinct,
    func,
    literal_column,
    select,
    table,
)
from sqlalchemy.dialects.postgresql.base import PGDialect
from sqlalchemy.sql.expression import BindParameter, ColumnClause, TableClause

from metricist.connectors.base import DiscoveredEntity, NativeQuery
from metricist.connectors.errors import InvalidPlan
from metricist.domain.plan import Bucket, Filter, PostgresPlan

# The base dialect renders plain named parameters, without the driver-
# specific casts asyncpg's dialect would add to the text.
_DIALECT = PGDialect(paramstyle="named")

_TIMESCALE_INTERVALS: dict[Bucket, str] = {
    "minute": "1 minute",
    "hour": "1 hour",
    "day": "1 day",
    "week": "1 week",
    "month": "1 month",
}

_COMPARE: dict[str, Callable[[Any, Any], ColumnElement[bool]]] = {
    "eq": operator.eq,
    "neq": operator.ne,
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
}

# Parameters holding the time range; the driver needs them as datetimes.
TIME_PARAMS = ("start", "end")
# Output column names; a group named the same would be unreadable.
RESERVED = frozenset({"bucket", "value"})


def compile_plan(
    plan: PostgresPlan, entity: DiscoveredEntity, *, timescale: bool = False
) -> NativeQuery:
    """Compile a plan already checked against `entity`. Pure and deterministic."""
    if entity.time_column is None:
        raise InvalidPlan(plan.source, f"{plan.table} has no time column to filter on")
    clashes = RESERVED.intersection(plan.group_by)
    if clashes:
        raise InvalidPlan(plan.source, f"can't group by {', '.join(sorted(clashes))}")
    schema, _, name = plan.table.rpartition(".")
    columns: list[ColumnClause[Any]] = [column(field.name) for field in entity.fields]
    source = table(name, *columns, schema=schema or None)
    time = source.c[entity.time_column]
    groups = [source.c[field] for field in plan.group_by]
    value = _aggregate(plan, source).label("value")
    bucket = (
        None
        if plan.bucket is None
        else _bucket(plan.bucket, time, timescale).label("bucket")
    )

    keys = [*([bucket] if bucket is not None else []), *groups]
    query: Select[Any] = (
        select(*keys, value)
        .select_from(source)
        .where(
            time >= bindparam("start", plan.time_range.start.isoformat()),
            time < bindparam("end", plan.time_range.end.isoformat()),
        )
    )
    for index, condition in enumerate(plan.filters):
        query = query.where(_filter(source, condition, f"f{index}"))
    if keys:
        query = query.group_by(*keys)
    if bucket is not None:
        query = query.order_by(bucket, *groups)
    elif groups:
        query = query.order_by(value.desc().nulls_last(), *groups)
    query = query.limit(bindparam("limit", plan.limit))

    compiled = query.compile(
        dialect=_DIALECT, compile_kwargs={"render_postcompile": True}
    )
    return NativeQuery(
        source=plan.source,
        text=" ".join(compiled.string.split()),
        params=dict(sorted(compiled.params.items())),
    )


def driver_params(query: NativeQuery) -> dict[str, Any]:
    """The query's parameters as the driver needs them."""
    params: dict[str, Any] = dict(query.params)
    for name in TIME_PARAMS:
        value = params.get(name)
        if isinstance(value, str):
            params[name] = datetime.fromisoformat(value)
    return params


def _aggregate(plan: PostgresPlan, source: TableClause) -> ColumnElement[Any]:
    # The plan model guarantees a column for every aggregation but count.
    if plan.column is None:
        return func.count()
    target = source.c[plan.column]
    match plan.aggregation:
        case "count":
            return func.count(target)
        case "count_distinct":
            return func.count(distinct(target))
        case "sum":
            return func.sum(target)
        case "avg":
            return func.avg(target)
        case "min":
            return func.min(target)
        case "max":
            return func.max(target)
        case "percentile":
            fraction: BindParameter[Any] = bindparam("fraction", plan.percentile)
            return func.percentile_cont(fraction).within_group(target)


def _bucket(
    unit: Bucket, time: ColumnElement[Any], timescale: bool
) -> ColumnElement[Any]:
    if timescale:
        interval: ColumnClause[Any] = literal_column(
            f"INTERVAL '{_TIMESCALE_INTERVALS[unit]}'"
        )
        return func.time_bucket(interval, time)
    return func.date_trunc(literal_column(f"'{unit}'"), time)


def _filter(source: TableClause, condition: Filter, name: str) -> ColumnElement[bool]:
    target = source.c[condition.field]
    match condition.op:
        case "in":
            return target.in_(bindparam(name, condition.value, expanding=True))
        case "not_in":
            return target.not_in(bindparam(name, condition.value, expanding=True))
        case _:
            return _COMPARE[condition.op](target, bindparam(name, condition.value))
