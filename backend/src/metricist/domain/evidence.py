from typing import Self

from pydantic import AwareDatetime, Field, model_validator

from metricist.domain.base import DomainModel
from metricist.domain.names import Identifier


class Point(DomainModel):
    """One value. A missing timestamp means a single or per-category value."""

    timestamp: AwareDatetime | None = None
    value: float | None


class Series(DomainModel):
    labels: dict[str, str] = {}
    points: list[Point]


class Evidence(DomainModel):
    """A normalized query result and the exact query that produced it."""

    source: Identifier
    query: str = Field(min_length=1)
    unit: str | None = None
    series: list[Series]
    truncated: bool = False
    caveats: list[str] = []

    @model_validator(mode="after")
    def _check_truncation(self) -> Self:
        if self.truncated and not self.caveats:
            raise ValueError("truncated evidence needs a caveat saying so")
        return self

    @property
    def is_empty(self) -> bool:
        return not any(series.points for series in self.series)
