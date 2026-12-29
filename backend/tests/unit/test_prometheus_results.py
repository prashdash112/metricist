"""Prometheus range results turned into bounded Evidence."""

import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest

from metricist.config import PrometheusSource
from metricist.connectors import errors
from metricist.connectors.base import ExecutionContext, NativeQuery
from metricist.connectors.prometheus import PrometheusConnector
from metricist.connectors.prometheus.results import (
    NON_FINITE,
    parse_matrix,
    to_evidence,
)
from metricist.domain.evidence import Evidence, Point, Series
from metricist.domain.principal import Principal

T0 = 1_796_000_000


def matrix(*series: tuple[dict[str, str], list[Any]]) -> dict[str, Any]:
    return {
        "resultType": "matrix",
        "result": [
            {
                "metric": labels,
                "values": [[T0 + 60 * i, str(v)] for i, v in enumerate(values)],
            }
            for labels, values in series
        ],
    }


def at(minute: int) -> datetime:
    return datetime.fromtimestamp(T0 + 60 * minute, UTC)


def test_values_and_times_are_parsed() -> None:
    assert parse_matrix(matrix(({"service": "api"}, [1.5, "2"]))) == [
        Series(
            labels={"service": "api"},
            points=[
                Point(timestamp=at(0), value=1.5),
                Point(timestamp=at(1), value=2.0),
            ],
        )
    ]


MALFORMED: list[Any] = [
    [],
    {"resultType": "vector", "result": []},
    {"resultType": "matrix", "result": [{"metric": {}}]},
    {"resultType": "matrix", "result": [{"metric": {}, "values": [[T0, "x"]]}]},
]


@pytest.mark.parametrize(
    "data", MALFORMED, ids=["not-object", "vector", "no-values", "not-a-number"]
)
def test_malformed_results_are_rejected(data: Any) -> None:
    with pytest.raises((ValueError, KeyError, TypeError)):
        parse_matrix(data)


def evidence(data: dict[str, Any], *, series: int = 10, points: int = 100) -> Evidence:
    return to_evidence(
        "metrics",
        "sum(up)",
        "per second",
        parse_matrix(data),
        max_series=series,
        max_points=points,
    )


def test_untouched_results_have_no_caveats() -> None:
    result = evidence(matrix(({"service": "api"}, [1, 2])))
    assert result.unit == "per second" and result.query == "sum(up)"
    assert not result.truncated and result.caveats == []


def test_largest_series_are_kept_first() -> None:
    data = matrix(
        ({"service": "auth"}, [1, 1]),
        ({"service": "api"}, [5, 7]),
        ({"service": "billing"}, [3, 3]),
        ({"service": "batch"}, [3, 3]),
    )
    result = evidence(data, series=3)
    assert [s.labels["service"] for s in result.series] == ["api", "batch", "billing"]
    assert result.truncated
    assert result.caveats == ["showing 3 of 4 series, largest first"]


def test_series_without_values_rank_last() -> None:
    data = matrix(({"service": "empty"}, ["NaN"]), ({"service": "api"}, [0]))
    assert [s.labels["service"] for s in evidence(data).series] == ["api", "empty"]


def test_whole_series_are_kept_while_points_fit() -> None:
    data = matrix(({"s": "a"}, [9, 9, 9]), ({"s": "b"}, [5, 5, 5]))
    result = evidence(data, points=5)
    assert [s.labels["s"] for s in result.series] == ["a"]
    assert result.caveats == ["showing 1 of 2 series, largest first"]


def test_a_series_longer_than_the_cap_is_cut() -> None:
    result = evidence(matrix(({"s": "a"}, [1, 2, 3])), points=1)
    assert result.series[0].points == [Point(timestamp=at(0), value=1.0)]
    assert result.truncated
    assert result.caveats == ["only the first 1 points are shown"]


def test_nan_and_infinity_become_empty_points_with_a_caveat() -> None:
    result = evidence(matrix(({"s": "a"}, ["NaN", "+Inf", "-Inf", "4"])))
    assert [p.value for p in result.series[0].points] == [None, None, None, 4.0]
    assert result.caveats == [NON_FINITE] and not result.truncated


SOURCE = PrometheusSource.model_validate(
    {
        "kind": "prometheus",
        "name": "metrics",
        "url": "http://prom.internal:9090",
        "metrics": [{"name": "up"}],
    }
)
QUERY = NativeQuery(
    source="metrics",
    text="sum by (service) (up)",
    params={
        "start": "2026-11-29T00:00:00+00:00",
        "end": "2026-11-30T00:00:00+00:00",
        "step": 300,
        "limit": 2,
    },
    unit="per second",
)


def execute(
    data: Any, query: NativeQuery = QUERY, max_rows: int = 1000, **limits: int
) -> Evidence:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"status": "success", "data": data})

    async def go() -> Evidence:
        c = PrometheusConnector(
            SOURCE, transport=httpx2.MockTransport(handler), **limits
        )
        try:
            ctx = ExecutionContext(
                principal=Principal(id="unit-tests", kind="human"),
                timeout_seconds=4,
                max_rows=max_rows,
            )
            return await c.execute(query, ctx)
        finally:
            await c.close()

    result = asyncio.run(go())
    (request,) = seen
    assert (
        request.url.params["step"] == "300s"
        and request.url.params["timeout"] == "4000ms"
    )
    return result


THREE = matrix(
    ({"service": "a"}, [3]), ({"service": "b"}, [2]), ({"service": "c"}, [1])
)


def test_execute_returns_evidence_with_the_query_unit() -> None:
    result = execute(
        THREE, query=QUERY.model_copy(update={"params": {**QUERY.params, "limit": 5}})
    )
    assert result.unit == "per second" and result.query == QUERY.text
    assert len(result.series) == 3 and not result.truncated


@pytest.mark.parametrize(("limit", "max_series", "kept"), [(2, 500, 2), (5, 1, 1)])
def test_execute_keeps_the_smaller_series_cap(
    limit: int, max_series: int, kept: int
) -> None:
    query = QUERY.model_copy(update={"params": {**QUERY.params, "limit": limit}})
    result = execute(THREE, query=query, max_series=max_series)
    assert len(result.series) == kept and result.truncated


def test_execute_honours_the_row_cap() -> None:
    result = execute(THREE, max_rows=1)
    assert sum(len(s.points) for s in result.series) == 1 and result.truncated


def test_responses_past_the_size_cap_are_abandoned() -> None:
    with pytest.raises(errors.ResultTooLarge):
        execute(THREE, max_response_bytes=64)


@pytest.mark.parametrize(
    "params",
    [{}, {"start": "x", "end": "y", "step": "300", "limit": 2}],
    ids=["missing", "wrong-types"],
)
def test_queries_without_a_range_are_invalid(params: dict[str, Any]) -> None:
    with pytest.raises(errors.InvalidPlan):
        execute(THREE, query=QUERY.model_copy(update={"params": params}))


def test_queries_for_other_sources_are_invalid() -> None:
    with pytest.raises(errors.InvalidPlan):
        execute(THREE, query=QUERY.model_copy(update={"source": "other"}))


def test_unreadable_results_are_typed() -> None:
    with pytest.raises(errors.ConnectorUnavailable, match="unreadable result"):
        execute({"resultType": "matrix", "result": [{"metric": {}}]})
