from typing import Annotated, Literal, Self

from pydantic import Field, PositiveInt, model_validator

from metricist.domain.base import DomainModel
from metricist.domain.names import Identifier, LabelName, require_unique
from metricist.domain.plan import PlanTemplate

SourceKind = Literal["postgres", "prometheus"]


class Source(DomainModel):
    """A data source as clients see it. Connection details stay in config."""

    name: Identifier
    kind: SourceKind


class MetricDefinition(DomainModel):
    """A named, versioned metric that answers can cite.

    `plan` is the fixed part of the query; a question adds the time range,
    a group-by from `dimensions` and filters on them.
    """

    name: Identifier
    version: PositiveInt
    description: str = Field(min_length=1, max_length=500)
    unit: str = Field(min_length=1, max_length=32)
    source: Identifier
    dimensions: list[LabelName] = []
    # Other words people use for this metric, to find it from a question.
    synonyms: list[Annotated[str, Field(min_length=1, max_length=50)]] = Field(
        default=[], max_length=20
    )
    plan: PlanTemplate

    @model_validator(mode="after")
    def _check_dimensions(self) -> Self:
        require_unique(self.dimensions, "dimensions")
        if self.plan.source != self.source:
            raise ValueError("plan.source must match the definition's source")
        return self


class DefinitionRef(DomainModel):
    """Pins the definition version an answer or panel was built from."""

    name: Identifier
    version: PositiveInt
