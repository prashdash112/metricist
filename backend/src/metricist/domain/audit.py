from typing import Literal, Self
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, NonNegativeFloat, model_validator

from metricist.domain.base import DomainModel
from metricist.domain.catalog import DefinitionRef
from metricist.domain.plan import QueryPlan
from metricist.domain.principal import Principal

EntryPoint = Literal["api", "cli", "mcp", "dashboard", "demo"]


class AuditRecord(DomainModel):
    """One execution attempt, written whether it ran, was rejected or failed."""

    id: UUID = Field(default_factory=uuid4)
    at: AwareDatetime
    principal: Principal
    entry_point: EntryPoint
    # None when the request never became a valid plan.
    plan: QueryPlan | None
    definitions: list[DefinitionRef] = []
    status: Literal["ok", "rejected", "error"]
    reason: str | None = Field(default=None, max_length=500)
    duration_ms: NonNegativeFloat

    @model_validator(mode="after")
    def _check_reason(self) -> Self:
        if self.status != "ok" and not self.reason:
            raise ValueError(f"a {self.status} record needs a reason")
        return self
