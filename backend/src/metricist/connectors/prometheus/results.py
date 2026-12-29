"""Prometheus range results to bounded `Evidence`.

Series are ranked by their average value, largest first, and only the
top ones are kept. NaN and infinite values, which Prometheus returns for
steps without data, become empty points with a caveat saying so.
"""

import math
from datetime import UTC, datetime
from typing import Any, cast

from metricist.domain.evidence import Evidence, Point, Series

NON_FINITE = (
    "some values are empty: Prometheus returned NaN or infinity, which"
    " usually means no data in that step"
)


def parse_matrix(data: Any) -> list[Series]:
    """Series from a range query's `data` block. ValueError if malformed."""
    if not isinstance(data, dict):
        raise ValueError("data is not an object")
    block = cast(dict[str, Any], data)
    if block.get("resultType") != "matrix" or not isinstance(block.get("result"), list):
        raise ValueError("not a matrix result")
    series: list[Series] = []
    for item in cast(list[Any], block["result"]):
        labels = cast(dict[str, Any], item["metric"])
        points = [
            Point(timestamp=datetime.fromtimestamp(float(at), UTC), value=number(raw))
            for at, raw in cast(list[list[Any]], item["values"])
        ]
        series.append(
            Series(labels={str(k): str(v) for k, v in labels.items()}, points=points)
        )
    return series


def number(raw: Any) -> float | None:
    value = float(raw)
    return value if math.isfinite(value) else None


def to_evidence(
    source: str,
    query: str,
    unit: str | None,
    series: list[Series],
    *,
    max_series: int,
    max_points: int,
) -> Evidence:
    """Evidence with at most `max_series` series and `max_points` points."""
    ranked = sorted(series, key=_rank)
    kept: list[Series] = []
    points = 0
    for item in ranked[:max_series]:
        if points + len(item.points) > max_points:
            if not kept:
                kept.append(
                    item.model_copy(update={"points": item.points[:max_points]})
                )
            break
        kept.append(item)
        points += len(item.points)

    caveats: list[str] = []
    cut_series = len(kept) < len(series)
    cut_points = sum(len(s.points) for s in kept) < sum(
        len(s.points) for s in ranked[: len(kept)]
    )
    if cut_series:
        caveats.append(f"showing {len(kept)} of {len(series)} series, largest first")
    if cut_points:
        caveats.append(f"only the first {max_points} points are shown")
    # Matrix results never hold nulls, so every empty point was NaN or Inf.
    if any(p.value is None for s in series for p in s.points):
        caveats.append(NON_FINITE)
    return Evidence(
        source=source,
        query=query,
        unit=unit,
        series=kept,
        truncated=cut_series or cut_points,
        caveats=caveats,
    )


def _rank(series: Series) -> tuple[float, tuple[tuple[str, str], ...]]:
    values = [p.value for p in series.points if p.value is not None]
    average = sum(values) / len(values) if values else -math.inf
    return (-average, tuple(sorted(series.labels.items())))
