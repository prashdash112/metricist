from typing import Literal, Self

from pydantic import Field, PositiveInt, model_validator

from metricist.domain.base import DomainModel
from metricist.domain.names import Identifier, LabelName, require_unique

SourceKind = Literal["postgres", "prometheus"]


class Source(DomainModel):
    """A data source as clients see it. Connection details stay in config."""

    name: Identifier
    kind: SourceKind


class MetricDefinition(DomainModel):
    """A named, versioned metric that answers can cite."""

    name: Identifier
    version: PositiveInt
    description: str = Field(min_length=1, max_length=500)
    unit: str = Field(min_length=1, max_length=32)
    source: Identifier
    dimensions: list[LabelName] = []

    @model_validator(mode="after")
    def _check_dimensions(self) -> Self:
        require_unique(self.dimensions, "dimensions")
        return self


class DefinitionRef(DomainModel):
    """Pins the definition version an answer or panel was built from."""

    name: Identifier
    version: PositiveInt
