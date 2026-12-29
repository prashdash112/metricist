"""Compiled query rows to `Evidence`.

Rows carry an optional `bucket`, the group columns and `value`, in the
order the compiler sorted them. Each distinct set of group values becomes
one series, kept in first-seen order so top-N stays largest first.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from metricist.domain.evidence import Evidence, Point, Series


def to_evidence(
    source: str, query: str, rows: Sequence[Mapping[Any, Any]], *, cap: int
) -> Evidence:
    """Evidence from up to `cap` rows; one more row than that marks it truncated."""
    truncated = len(rows) > cap
    series: dict[tuple[tuple[str, str], ...], list[Point]] = {}
    for row in rows[:cap]:
        labels = tuple(
            (str(key), label(item))
            for key, item in row.items()
            if key not in ("bucket", "value")
        )
        point = Point(
            timestamp=timestamp(row.get("bucket")), value=number(row["value"])
        )
        series.setdefault(labels, []).append(point)
    return Evidence(
        source=source,
        query=query,
        series=[
            Series(labels=dict(labels), points=points)
            for labels, points in series.items()
        ],
        truncated=truncated,
        caveats=[f"only the first {cap} rows are shown; more matched"]
        if truncated
        else [],
    )


def label(item: Any) -> str:
    if item is None:
        return ""
    if isinstance(item, bool):
        return "true" if item else "false"
    return str(item)


def number(item: Any) -> float | None:
    if item is None:
        return None
    if isinstance(item, (int, float, Decimal)):
        return float(item)
    raise TypeError(f"value column holds {type(item).__name__}, not a number")


def timestamp(item: Any) -> datetime | None:
    if item is None:
        return None
    if not isinstance(item, datetime):
        raise TypeError(f"bucket column holds {type(item).__name__}, not a time")
    # `timestamp without time zone` columns come back naive; Postgres
    # deployments conventionally store those in UTC.
    return item if item.tzinfo is not None else item.replace(tzinfo=UTC)
