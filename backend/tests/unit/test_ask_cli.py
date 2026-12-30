"""`metricist ask`: the answer, a table with sparklines, and the query."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from test_ask import ANSWER, PLAN, QUESTION, planner, write_config, writer
from test_ask import fake_sources as fake_sources  # autouse: env and fake sources
from typer.testing import CliRunner

from metricist.app.ask import AskResult
from metricist.cli import main
from metricist.cli.render import render, sparkline
from metricist.domain.dashboard import ChartSpec
from metricist.domain.evidence import Evidence, Point, Series

runner = CliRunner()


def ask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> Any:
    path = write_config(tmp_path, [planner(PLAN), writer()])
    assert runner.invoke(main.app, ["db", "upgrade", "-c", str(path)]).exit_code == 0
    created = runner.invoke(
        main.app,
        ["keys", "create", "-c", str(path), "--name", "me", "--principal", "alice"],
    )
    monkeypatch.setenv("METRICIST_API_KEY", created.output.strip().splitlines()[-1])
    return runner.invoke(main.app, ["ask", "-c", str(path), QUESTION, *args])


def test_the_cli_prints_the_answer_a_table_and_the_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = ask(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == ANSWER
    (g3,) = [line for line in lines if "group=g3" in line]
    assert "▁▂▄▅▇█" in g3 and "25" in g3
    assert any("source app_db · failed_logins v1 ·" in line for line in lines)
    assert any(line.startswith("query: FAKE ") for line in lines)


def test_the_cli_prints_json_on_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = ask(tmp_path, monkeypatch, "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["text"] == ANSWER


def test_the_cli_needs_a_valid_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_config(tmp_path, [planner(PLAN)])
    monkeypatch.setenv("METRICIST_API_KEY", "mtr_nope_nope")
    runner.invoke(main.app, ["db", "upgrade", "-c", str(path)])
    result = runner.invoke(main.app, ["ask", "-c", str(path), QUESTION])
    assert result.exit_code == 1 and "not a valid API key" in result.output


@pytest.mark.parametrize(
    ("values", "line"),
    [
        ([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0], "▁▂▃▄▅▆▇█"),
        ([5.0, 5.0, 5.0], "▁▁▁"),
        ([1.0, None, 8.0], "▁ █"),
        ([None, None], ""),
    ],
    ids=["rising", "flat", "gap", "empty"],
)
def test_sparklines(values: list[float | None], line: str) -> None:
    assert sparkline(values) == line


def test_long_sparklines_are_averaged_down() -> None:
    assert sparkline([float(i) for i in range(400)], width=40) == sparkline(
        [float(i) for i in range(40)], width=40
    )


def test_long_series_fit_an_80_column_terminal() -> None:
    start = datetime(2026, 12, 1, tzinfo=UTC)
    evidence = Evidence(
        source="metrics",
        query="histogram_quantile(0.95, ...)",
        unit="seconds",
        series=[
            Series(
                labels={"service": name},
                points=[
                    Point(timestamp=start + timedelta(minutes=5 * i), value=i * 0.001)
                    for i in range(288)
                ],
            )
            for name in ("billing", "auth", "api")
        ],
    )
    result = AskResult(
        question="p95 latency by service yesterday",
        status="answered",
        text="Latency by service.",
        chart=ChartSpec(type="line", title="p95_latency", unit="seconds"),
        evidence=evidence,
        source="metrics",
        query=evidence.query,
        duration_ms=12,
    )
    console = Console(width=80, record=True)
    render(result, console)
    assert "…" not in console.export_text()
