"""Ask results for a terminal: the answer, a table and sparklines."""

from rich.console import Console
from rich.table import Table

from metricist.answers.summary import number
from metricist.app.ask import AskResult
from metricist.domain.evidence import Series

SPARKS = "▁▂▃▄▅▆▇█"
# Narrow enough for the table to fit an 80-column terminal.
SPARK_WIDTH = 20
MAX_ROWS = 20


def sparkline(values: list[float | None], width: int = SPARK_WIDTH) -> str:
    """Values as block characters, averaged down to `width`. Gaps are spaces."""
    if len(values) > width:
        size = len(values) / width
        chunks = [values[int(i * size) : int((i + 1) * size)] for i in range(width)]
        values = [
            sum(known) / len(known)
            if (known := [v for v in c if v is not None])
            else None
            for c in chunks
        ]
    known = [v for v in values if v is not None]
    if not known:
        return ""
    low, high = min(known), max(known)
    scale = (len(SPARKS) - 1) / (high - low) if high > low else 0
    return "".join(
        " " if v is None else SPARKS[round((v - low) * scale)] for v in values
    )


def label(series: Series) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(series.labels.items())) or "all"


def table(result: AskResult) -> Table | None:
    evidence, chart = result.evidence, result.chart
    if evidence is None or chart is None or chart.type == "stat":
        return None
    unit = f" ({chart.unit})" if chart.unit else ""
    shown = evidence.series[:MAX_ROWS]
    if chart.type == "line":
        grid = Table("series", "trend", f"last{unit}", "min", "max")
        for s in shown:
            values = [p.value for p in s.points]
            known = [v for v in values if v is not None]
            if not known:
                grid.add_row(label(s), "", "", "", "")
                continue
            grid.add_row(
                label(s),
                sparkline(values),
                number(known[-1]),
                number(min(known)),
                number(max(known)),
            )
    else:
        grid = Table("group", f"value{unit}")
        for s in shown:
            value = s.points[0].value if s.points else None
            grid.add_row(label(s), "" if value is None else number(value))
    if len(evidence.series) > len(shown):
        grid.caption = f"{len(shown)} of {len(evidence.series)} series"
    return grid


def render(result: AskResult, console: Console) -> None:
    console.print(result.text, highlight=False, markup=False)
    if result.status != "answered" or result.evidence is None:
        return
    grid = table(result)
    if grid is not None:
        console.print(grid)
    for caveat in result.evidence.caveats:
        console.print(f"caveat: {caveat}", style="yellow", markup=False)
    definitions = ", ".join(f"{d.name} v{d.version}" for d in result.definitions)
    console.print(
        f"source {result.source} · {definitions} · {result.duration_ms:.0f} ms",
        style="dim",
        markup=False,
    )
    console.print(f"query: {result.query}", style="dim", markup=False, soft_wrap=True)
