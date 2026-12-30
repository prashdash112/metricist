"""Asking against the demo stack with the fake model: API and CLI.

The model's part comes from fixtures written per test; everything after
the plan (policy, SQL or PromQL, the numeric check) runs for real, and
the numbers are checked against hand-written reference queries.
"""

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import asyncpg
import httpx2
import pytest
from test_demo_prometheus import PROMETHEUS_URL, api
from test_postgres_connector import ADMIN_DSN, RO_DSN, anchor
from typer.testing import CliRunner

from metricist.api.app import create_app
from metricist.app.runtime import Runtime
from metricist.cli import main
from metricist.config import load_config
from metricist.store.audit import AuditLog
from metricist.store.db import create_engine, store_url, upgrade
from metricist.store.keys import KeyStore

pytestmark = pytest.mark.integration

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"


def configure(tmp_path: Path, fixtures: list[dict[str, Any]]) -> tuple[Path, str]:
    """The example config, pointed at the demo stack, with a fake model."""
    text = (EXAMPLES / "config.example.yaml").read_text().split("\nllm:")[0]
    text = (
        text.replace("http://localhost:9090", PROMETHEUS_URL)
        .replace("scrape_interval_seconds: 60", "scrape_interval_seconds: 300")
        .replace(
            "path: catalog.example.yaml",
            f"path: {EXAMPLES / 'catalog.example.yaml'}",
        )
    )
    (tmp_path / "fixtures.json").write_text(json.dumps(fixtures))
    path = tmp_path / "config.yaml"
    path.write_text(text + "\nllm:\n  provider: fake\n  fixtures: fixtures.json\n")

    async def prepare() -> str:
        engine = create_engine(store_url(load_config(path).store))
        try:
            await upgrade(engine)
            created = await KeyStore(engine).create(
                name="tests", kind="human", principal_id="analyst"
            )
            return created.secret
        finally:
            await engine.dispose()

    return path, asyncio.run(prepare())


@pytest.fixture(autouse=True)
def demo_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("METRICIST_APP_DB_DSN", RO_DSN)


def ask(config: Path, key: str, question: str) -> tuple[httpx2.Response, Any]:
    async def go() -> tuple[httpx2.Response, Any]:
        runtime = await Runtime.open(load_config(config))
        try:
            transport = httpx2.ASGITransport(app=create_app(runtime=runtime))
            async with httpx2.AsyncClient(
                transport=transport, base_url="http://t"
            ) as c:
                response = await c.post(
                    "/api/v1/ask",
                    json={"question": question},
                    headers={"Authorization": f"Bearer {key}"},
                )
            return response, await AuditLog(runtime.engine).recent()
        finally:
            await runtime.close()

    return asyncio.run(go())


def failed_logins_by_region() -> dict[str, int]:
    end = anchor()
    start = end - timedelta(days=1)

    async def read() -> dict[str, int]:
        conn = await asyncpg.connect(ADMIN_DSN)
        try:
            rows = await conn.fetch(
                "SELECT region, count(*) AS n FROM logins WHERE NOT success"
                " AND occurred_at >= $1 AND occurred_at < $2 GROUP BY region",
                start,
                end,
            )
        finally:
            await conn.close()
        return {row["region"]: row["n"] for row in rows}

    return asyncio.run(read())


def plan_fixture(**output: Any) -> dict[str, Any]:
    end = anchor()
    return {
        "match": "*",
        "format": "PlannerOutput",
        "output": {
            "status": "plan",
            "start": (end - timedelta(days=1)).isoformat(),
            "end": end.isoformat(),
            **output,
        },
    }


def answer_fixture(text: str) -> dict[str, Any]:
    return {"match": "*", "format": "AnswerOutput", "output": {"text": text}}


def test_failed_logins_by_region_match_reference_sql(tmp_path: Path) -> None:
    expected = failed_logins_by_region()
    top = max(expected, key=lambda region: expected[region])
    text = f"{top} had the most failed logins: {expected[top]}."
    config, key = configure(
        tmp_path,
        [
            plan_fixture(metric="failed_logins", group_by=["region"]),
            answer_fixture(text),
        ],
    )
    response, (record,) = ask(config, key, "failed logins yesterday by region")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["text"] == text and body["written_by"] == "model"
    assert body["chart"]["type"] == "bar" and body["source"] == "app_db"
    assert "FROM logins" in body["query"]
    got = {
        s["labels"]["region"]: s["points"][0]["value"]
        for s in body["evidence"]["series"]
    }
    assert got == expected and sum(expected.values()) > 0
    assert record.status == "ok" and record.definitions[0].name == "failed_logins"


def test_a_wrong_number_from_the_model_never_reaches_the_answer(
    tmp_path: Path,
) -> None:
    expected = failed_logins_by_region()
    wrong = sum(expected.values()) * 3 + 7
    config, key = configure(
        tmp_path,
        [
            plan_fixture(metric="failed_logins", group_by=["region"]),
            answer_fixture(f"There were {wrong} failed logins."),
        ],
    )
    response, _ = ask(config, key, "failed logins yesterday by region")
    body = response.json()
    assert body["written_by"] == "code" and str(wrong) not in body["text"]


def test_p95_latency_matches_reference_promql_from_the_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    end = anchor()
    start = end - timedelta(days=1)
    reference = api(
        "query_range",
        query="histogram_quantile(0.95, sum by (le) (rate("
        'http_request_duration_seconds_bucket{service="api"}[20m])))',
        start=str(start.timestamp()),
        end=str(end.timestamp()),
        step="300",
    )["result"][0]["values"]
    config, key = configure(
        tmp_path,
        [
            plan_fixture(
                metric="p95_latency",
                filters=[{"dimension": "service", "op": "eq", "value": "api"}],
            ),
            answer_fixture("The p95 latency for api was in the table below."),
        ],
    )
    monkeypatch.setenv("METRICIST_API_KEY", key)
    result = CliRunner().invoke(
        main.app, ["ask", "-c", str(config), "p95 latency for api", "--json"]
    )
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["chart"]["type"] == "line" and body["chart"]["unit"] == "seconds"
    (series,) = body["evidence"]["series"]
    got = [p["value"] for p in series["points"]]
    assert got == pytest.approx([float(v) for _, v in reference])
    assert len(got) > 100
