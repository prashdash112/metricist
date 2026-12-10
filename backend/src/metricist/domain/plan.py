"""Typed query plans: what the model or a client asks for, never how.

A plan names an aggregation from a closed list and fields by allowlisted
name. Connectors compile it to SQL or PromQL; nothing here is executed.
"""

from typing import Annotated, Literal, Self

from pydantic import (
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    model_validator,
)

from metricist.domain.base import DomainModel
from metricist.domain.names import (
    Identifier,
    LabelName,
    MetricName,
    TableName,
    require_unique,
)
from metricist.domain.time_range import TimeRange

# Absolute ceilings. Deployments set lower limits in config; policy
# enforces those.
MAX_LIMIT = 10_000
MAX_FILTERS = 20
MAX_GROUP_BY = 5
MAX_VALUES = 100

Scalar = StrictStr | StrictInt | StrictFloat | StrictBool
Fraction = Annotated[float, Field(gt=0, lt=1)]
Limit = Annotated[int, Field(gt=0, le=MAX_LIMIT)]

PostgresAggregation = Literal[
    "count", "count_distinct", "sum", "avg", "min", "max", "percentile"
]
PrometheusFunction = Literal["value", "rate", "increase", "quantile"]
Bucket = Literal["minute", "hour", "day", "week", "month"]


def _check_value_shape(op: str, value: object) -> None:
    if op in ("in", "not_in"):
        if not isinstance(value, list) or not value:
            raise ValueError(f"{op} needs a non-empty list of values")
    elif isinstance(value, list):
        raise ValueError(f"{op} needs a single value")


class Filter(DomainModel):
    field: Identifier
    op: Literal["eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in"]
    value: Scalar | Annotated[list[Scalar], Field(max_length=MAX_VALUES)]

    @model_validator(mode="after")
    def _check_value(self) -> Self:
        _check_value_shape(self.op, self.value)
        return self


class LabelMatcher(DomainModel):
    """Regex matchers are deliberately absent; `in` is built and escaped in code."""

    label: LabelName
    op: Literal["eq", "neq", "in", "not_in"]
    value: StrictStr | Annotated[list[StrictStr], Field(max_length=MAX_VALUES)]

    @model_validator(mode="after")
    def _check_value(self) -> Self:
        _check_value_shape(self.op, self.value)
        return self


class PostgresPlan(DomainModel):
    kind: Literal["postgres"]
    version: Literal[1] = 1
    source: Identifier
    table: TableName
    aggregation: PostgresAggregation
    column: Identifier | None = None
    percentile: Fraction | None = None
    time_range: TimeRange
    bucket: Bucket | None = None
    filters: list[Filter] = Field(default=[], max_length=MAX_FILTERS)
    group_by: list[Identifier] = Field(default=[], max_length=MAX_GROUP_BY)
    limit: Limit = 1000

    @model_validator(mode="after")
    def _check_shape(self) -> Self:
        if self.aggregation != "count" and self.column is None:
            raise ValueError(f"{self.aggregation} needs a column")
        if (self.aggregation == "percentile") != (self.percentile is not None):
            raise ValueError(
                "percentile is set if and only if aggregation is percentile"
            )
        require_unique(self.group_by, "group_by fields")
        return self


class PrometheusPlan(DomainModel):
    kind: Literal["prometheus"]
    version: Literal[1] = 1
    source: Identifier
    metric: MetricName
    function: PrometheusFunction
    quantile: Fraction | None = None
    time_range: TimeRange
    matchers: list[LabelMatcher] = Field(default=[], max_length=MAX_FILTERS)
    group_by: list[LabelName] = Field(default=[], max_length=MAX_GROUP_BY)
    limit: Limit = 500

    @model_validator(mode="after")
    def _check_shape(self) -> Self:
        if (self.function == "quantile") != (self.quantile is not None):
            raise ValueError("quantile is set if and only if function is quantile")
        require_unique(self.group_by, "group_by labels")
        return self


QueryPlan = Annotated[PostgresPlan | PrometheusPlan, Field(discriminator="kind")]
