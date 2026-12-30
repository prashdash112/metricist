"""Golden questions: plan validity and result match against the demo data.

With the fake model (the default, and in CI), each case's model answer is
built from what's expected, so the scores measure everything around the
model: catalog selection, plan checks, policy, compilers and results.
`make eval-live` sends the same questions to a real model instead.

The scores must stay at or above `baseline.json`.
"""

import asyncio
import json
import math
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import asyncpg
import pytest
import yaml

from metricist.app.runtime import Runtime
from metricist.catalog.context import ContextBuilder
from metricist.catalog.loader import load_catalog
from metricist.config import Config, LlmConfig, load_config
from metricist.domain.evidence import Evidence
from metricist.domain.principal import Principal
from metricist.llm.base import LLMProvider
from metricist.llm.factory import provider_from
from metricist.llm.planner import Planned, Planner, PlanResult
from metricist.llm.providers.fake import FakeProvider, Fixture
from metricist.store.db import create_engine, store_url, upgrade

pytestmark = pytest.mark.eval

HERE = Path(__file__).parent
EXAMPLES = HERE.parents[2] / "examples"
GOLDEN = HERE / "golden.yaml"
BASELINE = HERE / "baseline.json"

RO_DSN = os.environ.get(
    "METRICIST_DEMO_DSN",
    "postgresql://metricist_ro:changeme-local-only@127.0.0.1:5433/app",
)
ADMIN_DSN = os.environ.get(
    "METRICIST_DEMO_ADMIN_DSN",
    "postgresql://metricist_admin:changeme-local-only@127.0.0.1:5433/app",
)
PROMETHEUS_URL = os.environ.get(
    "METRICIST_DEMO_PROMETHEUS_URL", "http://127.0.0.1:9090"
)
LIVE = os.environ.get("METRICIST_EVAL_LIVE") == "1"
EVALUATOR = Principal(id="evals", kind="human")

Points = dict[tuple[tuple[str, str], ...], list[tuple[float | None, float | None]]]


@dataclass
class Score:
    case: str
    plan_ok: bool
    result_ok: bool | None = None
    problems: list[str] = field(default_factory=list[str])


def anchor() -> datetime:
    async def read() -> datetime:
        conn = await asyncpg.connect(ADMIN_DSN)
        try:
            day = await conn.fetchval("SELECT anchor FROM meta.seed")
        finally:
            await conn.close()
        return datetime(day.year, day.month, day.day, tzinfo=UTC)

    return asyncio.run(read())


def window(name: str, now: datetime) -> tuple[datetime, datetime]:
    """A named range, measured from `now`, which is midnight UTC."""
    match name:
        case "yesterday":
            return now - timedelta(days=1), now
        case "last_7_days":
            return now - timedelta(days=7), now
        case "last_30_days":
            return now - timedelta(days=30), now
        case "last_month":
            first = now.replace(day=1)
            previous = (first - timedelta(days=1)).replace(day=1)
            return previous, first
        case _:
            raise ValueError(f"unknown range {name!r}")


def fake_answer(case: dict[str, Any], now: datetime) -> dict[str, Any]:
    if "fake" in case:
        return case["fake"]
    expect = case["expect"]
    if expect["status"] != "plan":
        return {"status": expect["status"]}
    start, end = window(expect["range"], now)
    return {
        "status": "plan",
        "metric": expect["metric"],
        "start": start.isoformat(),
        "end": end.isoformat(),
        "group_by": expect.get("group_by", []),
        "filters": expect.get("filters", []),
        "bucket": expect.get("bucket"),
    }


def check_plan(result: PlanResult, case: dict[str, Any], now: datetime) -> list[str]:
    """How the planner's result differs from what the case expects."""
    expect = case["expect"]
    status = "plan" if isinstance(result, Planned) else _status(result)
    if status != expect["status"]:
        return [f"status {status}, expected {expect['status']}"]
    if not isinstance(result, Planned):
        return []
    plan = result.plan
    problems: list[str] = []
    if result.definition.name != expect["metric"]:
        problems.append(f"metric {result.definition.name}, expected {expect['metric']}")
    if set(plan.group_by) != set(expect.get("group_by", [])):
        problems.append(f"group_by {plan.group_by}")
    start, end = window(expect["range"], now)
    if (plan.time_range.start, plan.time_range.end) != (start, end):
        problems.append(f"range {plan.time_range.start} to {plan.time_range.end}")
    if getattr(plan, "bucket", None) != expect.get("bucket"):
        problems.append(f"bucket {getattr(plan, 'bucket', None)}")
    got = {
        (f.field, f.op, json.dumps(f.value)) for f in getattr(plan, "filters", [])
    } | {(m.label, m.op, json.dumps(m.value)) for m in getattr(plan, "matchers", [])}
    for wanted in expect.get("filters", []):
        if (wanted["dimension"], wanted["op"], json.dumps(wanted["value"])) not in got:
            problems.append(f"missing filter {wanted}")
    return problems


def _status(result: PlanResult) -> str:
    return type(result).__name__.lower().replace("needs", "needs_")


def evidence_points(evidence: Evidence) -> Points:
    return {
        tuple(sorted(s.labels.items())): [
            (None if p.timestamp is None else p.timestamp.timestamp(), p.value)
            for p in s.points
        ]
        for s in evidence.series
    }


async def reference_points(
    reference: dict[str, Any], start: datetime, end: datetime
) -> Points:
    if "sql" in reference:
        return await _sql(reference["sql"], start, end)
    query = urllib.parse.urlencode(
        {
            "query": reference["promql"],
            "start": start.timestamp(),
            "end": end.timestamp(),
            "step": reference["step"],
        }
    )
    with urllib.request.urlopen(
        f"{PROMETHEUS_URL}/api/v1/query_range?{query}", timeout=30
    ) as response:
        body = json.load(response)
    points: Points = {}
    for item in body["data"]["result"]:
        labels = tuple(sorted(item["metric"].items()))
        points[labels] = [
            (float(at), value if math.isfinite(value := float(raw)) else None)
            for at, raw in item["values"]
        ]
    return points


async def _sql(sql: str, start: datetime, end: datetime) -> Points:
    conn = await asyncpg.connect(ADMIN_DSN)
    try:
        rows = await conn.fetch(sql, start, end)
    finally:
        await conn.close()
    points: Points = {}
    for row in rows:
        labels = tuple(
            sorted(
                (key, _label(value))
                for key, value in row.items()
                if key not in ("bucket", "value")
            )
        )
        at = row.get("bucket")
        points.setdefault(labels, []).append(
            (None if at is None else at.timestamp(), float(row["value"]))
        )
    return points


def _label(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def same(got: Points, expected: Points) -> bool:
    if got.keys() != expected.keys():
        return False
    for labels, points in expected.items():
        mine = got[labels]
        if len(mine) != len(points):
            return False
        for (t1, v1), (t2, v2) in zip(mine, points, strict=True):
            if t1 != t2 or (v1 is None) != (v2 is None):
                return False
            if (
                v1 is not None
                and v2 is not None
                and not math.isclose(v1, v2, rel_tol=1e-9)
            ):
                return False
    return True


def demo_config(tmp_path: Path) -> Config:
    """The example config and catalog, pointed at the demo stack."""
    text = (EXAMPLES / "config.example.yaml").read_text().split("\nllm:")[0]
    text = (
        text.replace("http://localhost:9090", PROMETHEUS_URL)
        .replace("scrape_interval_seconds: 60", "scrape_interval_seconds: 300")
        .replace(
            "path: catalog.example.yaml", f"path: {EXAMPLES / 'catalog.example.yaml'}"
        )
        .replace("path: metricist.db", f"path: {tmp_path / 'evals.db'}")
    )
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return load_config(path, env={"METRICIST_APP_DB_DSN": RO_DSN})


def live_provider() -> LLMProvider:
    provider = os.environ.get("METRICIST_EVAL_PROVIDER", "anthropic")
    return provider_from(
        LlmConfig.model_validate(
            {
                "provider": provider,
                "model": os.environ["METRICIST_EVAL_MODEL"],
                "api_key": "${METRICIST_LLM_API_KEY}",
            },
            context={"env": os.environ},
        )
    )


def run_cases(tmp_path: Path) -> list[Score]:
    config = demo_config(tmp_path)
    catalog = load_catalog(EXAMPLES / "catalog.example.yaml", config)
    context = ContextBuilder(catalog, config)
    now = anchor()
    cases = yaml.safe_load(GOLDEN.read_text())["cases"]

    async def go() -> list[Score]:
        engine = create_engine(store_url(config.store))
        await upgrade(engine)
        await engine.dispose()
        runtime = await Runtime.open(config)
        live = live_provider() if LIVE else None
        scores: list[Score] = []
        try:
            for case in cases:
                model = live or FakeProvider(
                    [Fixture(match="*", output=fake_answer(case, now))]
                )
                planner = Planner(
                    model, context, timezone=ZoneInfo("UTC"), clock=lambda: now
                )
                # A case with a reference fails its result check unless the
                # plan runs and matches.
                has_reference = "reference" in case
                try:
                    result = await planner.plan(case["question"])
                except Exception as error:
                    scores.append(
                        Score(
                            case["id"],
                            False,
                            result_ok=False if has_reference else None,
                            problems=[repr(error)],
                        )
                    )
                    continue
                problems = check_plan(result, case, now)
                score = Score(
                    case["id"],
                    not problems,
                    result_ok=False if has_reference else None,
                    problems=problems,
                )
                if isinstance(result, Planned) and has_reference:
                    try:
                        evidence = await runtime.queries.run(
                            result.plan, EVALUATOR, "cli"
                        )
                        score.result_ok = same(
                            evidence_points(evidence),
                            await reference_points(
                                case["reference"],
                                result.plan.time_range.start,
                                result.plan.time_range.end,
                            ),
                        )
                    except Exception as error:
                        score.result_ok = False
                        score.problems.append(repr(error))
                    if not score.result_ok and not score.problems:
                        score.problems.append("result differs from the reference")
                scores.append(score)
        finally:
            if live is not None:
                await live.close()
            await runtime.close()
        return scores

    return asyncio.run(go())


def test_golden_questions(tmp_path: Path) -> None:
    cases = yaml.safe_load(GOLDEN.read_text())["cases"]
    assert len(cases) == 25 and len({c["id"] for c in cases}) == 25
    scores = run_cases(tmp_path)
    plan_validity = sum(s.plan_ok for s in scores) / len(scores)
    with_reference = [s for s in scores if s.result_ok is not None]
    result_match = sum(bool(s.result_ok) for s in with_reference) / len(with_reference)

    mode = "live" if LIVE else "fake"
    print(f"\nevals ({mode} model): {len(scores)} cases")
    for s in scores:
        result = "-" if s.result_ok is None else "ok" if s.result_ok else "FAIL"
        plan = "ok" if s.plan_ok else "FAIL"
        print(
            f"  {s.case:28} plan {plan:4}  result {result:4}  {'; '.join(s.problems)}"
        )
    print(f"plan validity {plan_validity:.2f}, result match {result_match:.2f}")

    baseline = json.loads(BASELINE.read_text())[mode]
    failing = [f"{s.case}: {'; '.join(s.problems)}" for s in scores if s.problems]
    assert plan_validity >= baseline["plan_validity"], failing
    assert result_match >= baseline["result_match"], failing
