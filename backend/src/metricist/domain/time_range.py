from datetime import timedelta
from typing import Self

from pydantic import AwareDatetime, model_validator

from metricist.domain.base import DomainModel


class TimeRange(DomainModel):
    """A half-open window [start, end). Both ends must carry a time zone."""

    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def _check_order(self) -> Self:
        if self.start >= self.end:
            raise ValueError("start must be before end")
        return self

    @property
    def duration(self) -> timedelta:
        return self.end - self.start
