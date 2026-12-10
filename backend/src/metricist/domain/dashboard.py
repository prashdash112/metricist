"""Dashboards store plans and definition versions, never result data."""

from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, model_validator

from metricist.domain.base import DomainModel
from metricist.domain.catalog import DefinitionRef
from metricist.domain.names import PrincipalId, require_unique
from metricist.domain.plan import QueryPlan

ChartType = Literal["line", "bar", "stat"]
Title = Annotated[str, Field(min_length=1, max_length=200)]


class ChartSpec(DomainModel):
    """How to draw one piece of evidence. Derived in code, never by the model."""

    type: ChartType
    title: Title
    unit: str | None = None


class Panel(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    title: Title
    plan: QueryPlan
    definitions: list[DefinitionRef] = []
    chart: ChartType | None = None


class Dashboard(DomainModel):
    id: UUID = Field(default_factory=uuid4)
    title: Title
    owner: PrincipalId
    created_at: AwareDatetime
    panels: list[Panel] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _check_panels(self) -> Self:
        require_unique([str(panel.id) for panel in self.panels], "panel ids")
        return self
