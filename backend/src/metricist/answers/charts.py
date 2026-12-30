"""Chart specs from evidence, by fixed rules. The model never picks one.

- Values over time (timestamps, and some series with more than one
  point) become a line chart.
- A single value with no group becomes a stat.
- Anything else, such as one value per region, becomes a bar chart.
- Evidence without a single value gets no chart.
"""

from metricist.domain.dashboard import ChartSpec
from metricist.domain.evidence import Evidence


def chart_for(evidence: Evidence, *, title: str, unit: str | None) -> ChartSpec | None:
    """How to draw the evidence, or None when there is nothing to draw."""
    if not any(p.value is not None for s in evidence.series for p in s.points):
        return None
    unit = evidence.unit or unit
    timed = any(p.timestamp is not None for s in evidence.series for p in s.points)
    if timed and any(len(s.points) > 1 for s in evidence.series):
        return ChartSpec(type="line", title=title, unit=unit)
    if len(evidence.series) == 1 and len(evidence.series[0].points) == 1:
        return ChartSpec(type="stat", title=title, unit=unit)
    return ChartSpec(type="bar", title=title, unit=unit)
