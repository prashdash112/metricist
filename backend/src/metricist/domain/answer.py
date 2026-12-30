from typing import Literal

from pydantic import Field

from metricist.domain.base import DomainModel
from metricist.domain.dashboard import ChartSpec


class Answer(DomainModel):
    """The text and chart for one piece of evidence.

    `written_by` is "code" when the answer was built from the evidence
    directly: for empty results, or when the model's text failed the
    numeric check or the model couldn't be reached.
    """

    status: Literal["answered", "insufficient_data"]
    text: str = Field(min_length=1)
    chart: ChartSpec | None
    written_by: Literal["model", "code"]
