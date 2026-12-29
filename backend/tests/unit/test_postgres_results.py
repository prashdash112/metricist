"""Rows from compiled Postgres queries turned into Evidence."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from metricist.connectors.postgres.results import to_evidence
from metricist.domain.evidence import Point, Series

DAY1 = datetime(2026, 11, 1, tzinfo=UTC)
DAY2 = datetime(2026, 11, 2, tzinfo=UTC)


def evidence(rows: list[dict[str, Any]], cap: int = 100) -> Any:
    return to_evidence("app", "SELECT 1", rows, cap=cap)


def test_a_single_value_is_one_unlabelled_point() -> None:
    result = evidence([{"value": 42}])
    assert result.series == [Series(points=[Point(value=42.0)])]
    assert not result.truncated and result.query == "SELECT 1"


def test_buckets_become_timestamps_and_groups_become_series() -> None:
    rows = [
        {"bucket": DAY1, "region": "eu-west", "value": 3},
        {"bucket": DAY1, "region": "us-east", "value": 5},
        {"bucket": DAY2, "region": "eu-west", "value": 4},
    ]
    assert evidence(rows).series == [
        Series(
            labels={"region": "eu-west"},
            points=[Point(timestamp=DAY1, value=3.0), Point(timestamp=DAY2, value=4.0)],
        ),
        Series(labels={"region": "us-east"}, points=[Point(timestamp=DAY1, value=5.0)]),
    ]


def test_top_n_keeps_the_largest_group_first() -> None:
    rows = [
        {"method": "sso", "success": False, "value": 9},
        {"method": "password", "success": True, "value": 2},
    ]
    assert [s.labels for s in evidence(rows).series] == [
        {"method": "sso", "success": "false"},
        {"method": "password", "success": "true"},
    ]


def test_nulls_decimals_and_naive_times_are_normalized() -> None:
    rows = [
        {"bucket": datetime(2026, 11, 1), "region": None, "value": Decimal("1.5")},
        {"bucket": DAY2, "region": None, "value": None},
    ]
    assert evidence(rows).series == [
        Series(
            labels={"region": ""},
            points=[
                Point(timestamp=DAY1, value=1.5),
                Point(timestamp=DAY2, value=None),
            ],
        )
    ]


def test_rows_past_the_cap_are_dropped_with_a_caveat() -> None:
    rows = [{"region": str(n), "value": n} for n in range(3)]
    result = evidence(rows, cap=2)
    assert [s.labels["region"] for s in result.series] == ["0", "1"]
    assert result.truncated
    assert result.caveats == ["only the first 2 rows are shown; more matched"]
    assert not evidence(rows, cap=3).truncated


@pytest.mark.parametrize(
    "row",
    [{"value": "12"}, {"bucket": "2026-11-01", "value": 1}],
    ids=["value", "bucket"],
)
def test_unexpected_column_types_are_an_error(row: dict[str, Any]) -> None:
    with pytest.raises(TypeError):
        evidence([row])
