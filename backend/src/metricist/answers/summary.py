"""Evidence as short text: the only data the answer writer sees.

Statistics are computed here, in code, so the model can quote a total or
a maximum instead of adding numbers up itself. Labels come from the data
source and are untrusted; the writer fences this text as data.
"""

import math
from datetime import datetime
from zoneinfo import ZoneInfo

from metricist.domain.catalog import MetricDefinition
from metricist.domain.evidence import Evidence, Series
from metricist.domain.time_range import TimeRange

MAX_SERIES = 20
# Units whose values can be added up across points and series.
ADDITIVE_UNITS = frozenset({"count"})


def number(value: float) -> str:
    """A value as text: integers whole, others to about four significant digits."""
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    decimals = max(2, 3 - math.floor(math.log10(abs(value))))
    return f"{value:.{decimals}f}".rstrip("0").rstrip(".")


def moment(at: datetime, timezone: ZoneInfo) -> str:
    return at.astimezone(timezone).strftime("%Y-%m-%d %H:%M")


def window(time_range: TimeRange, timezone: ZoneInfo) -> str:
    return (
        f"{moment(time_range.start, timezone)} to {moment(time_range.end, timezone)}"
        f" ({timezone.key})"
    )


def name(series: Series) -> str:
    if not series.labels:
        return "all"
    return ", ".join(f"{k}={v}" for k, v in sorted(series.labels.items()))


def _at(at: datetime | None, timezone: ZoneInfo) -> str:
    return "" if at is None else f" at {moment(at, timezone)}"


def describe(series: Series, unit: str, timezone: ZoneInfo) -> str:
    """One line of statistics for a series."""
    points = [
        (p.timestamp, value) for p in series.points if (value := p.value) is not None
    ]
    empty = len(series.points) - len(points)
    if not points:
        return f"{name(series)}: no values"
    if len(points) == 1:
        ((at, value),) = points
        text = f"{name(series)}: {number(value)}{_at(at, timezone)}"
    else:
        values = [v for _, v in points]
        low = min(points, key=lambda p: p[1])
        high = max(points, key=lambda p: p[1])
        parts = [
            f"{len(points)} points",
            f"first {number(values[0])}{_at(points[0][0], timezone)}",
            f"last {number(values[-1])}{_at(points[-1][0], timezone)}",
            f"min {number(low[1])}{_at(low[0], timezone)}",
            f"max {number(high[1])}{_at(high[0], timezone)}",
            f"average {number(sum(values) / len(values))}",
        ]
        if unit in ADDITIVE_UNITS:
            parts.append(f"total {number(sum(values))}")
        text = f"{name(series)}: " + ", ".join(parts)
    if empty:
        text += f" ({empty} empty points)"
    return text


def summarize(
    evidence: Evidence,
    definition: MetricDefinition,
    time_range: TimeRange,
    timezone: ZoneInfo,
) -> list[str]:
    """The evidence as lines of text, statistics first."""
    unit = evidence.unit or definition.unit
    lines = [
        f"metric: {definition.name} ({definition.description})",
        f"unit: {unit}",
        f"time range: {window(time_range, timezone)}",
        f"series: {len(evidence.series)}",
    ]
    shown = evidence.series[:MAX_SERIES]
    lines += [f"- {describe(s, unit, timezone)}" for s in shown]
    if len(evidence.series) > len(shown):
        lines.append(f"- and {len(evidence.series) - len(shown)} more series")
    values = [p.value for s in evidence.series for p in s.points if p.value is not None]
    if unit in ADDITIVE_UNITS and len(evidence.series) > 1 and not evidence.truncated:
        lines.append(f"total across all series: {number(sum(values))}")
    lines += [f"caveat: {c}" for c in evidence.caveats]
    return lines
