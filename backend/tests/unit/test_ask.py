"""Asking end to end with a fake model and fake sources: API and audit."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from test_config import ENV, EXAMPLE

from metricist.api.app import create_app
from metricist.app import runtime
from metricist.app.runtime import Runtime
from metricist.config import Config, load_config
from metricist.connectors.base import Connector
from metricist.connectors.fake import FakeConnector
from metricist.domain.audit import AuditRecord
from metricist.policy.engine import allowlist
from metricist.store.audit import AuditLog
from metricist.store.db import create_engine, store_url, upgrade
from metricist.store.keys import KeyStore

QUESTION = "failed logins by region on 1 December"
PLAN = {
    "status": "plan",
    "metric": "failed_logins",
    "start": "2026-12-01T00:00:00Z",
    "end": "2026-12-02T00:00:00Z",
    "group_by": ["region"],
    "bucket": "hour",
}
# The fake source's groups hold 0..5, 10..15 and 20..25, one per hour.
ANSWER = "group g3 had the most failed logins, 135 of 225."


def planner(output: dict[str, Any] | None = None, **fixture: Any) -> dict[str, Any]:
    return {"match": "*", "format": "PlannerOutput", "output": output, **fixture}


def writer(text: str = ANSWER) -> dict[str, Any]:
    return {"match": "*", "format": "AnswerOutput", "output": {"text": text}}


def write_config(tmp_path: Path, fixtures: list[dict[str, Any]] | None) -> Path:
    text = EXAMPLE.read_text().split("\nllm:")[0]
    text = text.replace(
        "path: catalog.example.yaml",
        f"path: {EXAMPLE.parent / 'catalog.example.yaml'}",
    )
    if fixtures is not None:
        (tmp_path / "fixtures.json").write_text(
            json.dumps(
                [{k: v for k, v in f.items() if v is not None} for f in fixtures]
            )
        )
        text += "\nllm:\n  provider: fake\n  fixtures: fixtures.json\n"
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return path


@pytest.fixture(autouse=True)
def fake_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)

    def connectors(config: Config) -> dict[str, Connector]:
        return {s.name: FakeConnector(allowlist(s), s.kind) for s in config.sources}

    # Unit tests never touch the network.
    monkeypatch.setattr(runtime, "connectors_from", connectors)


Call = Callable[[httpx2.AsyncClient, dict[str, str]], Awaitable[httpx2.Response]]


def ask_default(
    client: httpx2.AsyncClient, auth: dict[str, str]
) -> Awaitable[httpx2.Response]:
    return client.post("/api/v1/ask", json={"question": QUESTION}, headers=auth)


def call(
    tmp_path: Path,
    fixtures: list[dict[str, Any]] | None,
    request: Call | None = None,
) -> tuple[httpx2.Response, list[AuditRecord]]:
    config = load_config(write_config(tmp_path, fixtures))

    async def go() -> tuple[httpx2.Response, list[AuditRecord]]:
        engine = create_engine(store_url(config.store))
        await upgrade(engine)
        created = await KeyStore(engine).create(
            name="bot", kind="agent", principal_id="bot1", on_behalf_of="alice"
        )
        await engine.dispose()
        rt = await Runtime.open(config)
        try:
            transport = httpx2.ASGITransport(app=create_app(runtime=rt))
            async with httpx2.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                auth = {"Authorization": f"Bearer {created.secret}"}
                send: Call = request or ask_default
                response = await send(client, auth)
            return response, await AuditLog(rt.engine).recent()
        finally:
            await rt.close()

    return asyncio.run(go())


def test_a_question_comes_back_with_its_answer_and_query(tmp_path: Path) -> None:
    response, (record,) = call(tmp_path, [planner(PLAN), writer()])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "answered" and body["text"] == ANSWER
    assert body["written_by"] == "model"
    assert body["chart"] == {"type": "line", "title": "failed_logins", "unit": "count"}
    assert body["source"] == "app_db" and body["query"].startswith("FAKE ")
    assert body["definitions"] == [{"name": "failed_logins", "version": 1}]
    assert body["plan"]["group_by"] == ["region"]
    assert body["evidence"]["series"] and body["duration_ms"] >= 0
    assert body["usage"]["input_tokens"] > 0
    assert record.status == "ok" and record.entry_point == "api"
    assert record.principal.on_behalf_of == "alice"
    assert [d.name for d in record.definitions] == ["failed_logins"]


def test_a_made_up_number_is_replaced_by_the_evidence(tmp_path: Path) -> None:
    response, _ = call(tmp_path, [planner(PLAN), writer("There were 9,999 failures.")])
    body = response.json()
    assert body["written_by"] == "code" and "9,999" not in body["text"]
    assert "group=g3" in body["text"]


@pytest.mark.parametrize(
    ("output", "status"),
    [
        (
            {"status": "needs_clarification", "question": "All logins?"},
            "needs_clarification",
        ),
        ({"status": "unsupported", "reason": "Two periods."}, "unsupported"),
        ({"status": "needs_definition", "terms": ["churn"]}, "needs_definition"),
    ],
)
def test_questions_that_dont_become_a_plan_run_nothing(
    tmp_path: Path, output: dict[str, Any], status: str
) -> None:
    response, records = call(tmp_path, [planner(output)])
    assert response.status_code == 200
    assert response.json()["status"] == status and response.json()["plan"] is None
    assert records == []


def test_policy_still_decides(tmp_path: Path) -> None:
    too_long = PLAN | {"start": "2025-01-01T00:00:00Z"}
    response, (record,) = call(tmp_path, [planner(too_long), writer()])
    assert response.status_code == 403
    assert response.json()["error"] == "rejected"
    assert record.status == "rejected" and record.definitions[0].name == "failed_logins"


def test_a_plan_the_model_cant_get_right_is_audited(tmp_path: Path) -> None:
    response, (record,) = call(tmp_path, [planner(raw="SELECT * FROM users")])
    assert response.status_code == 502
    assert response.json()["error"] == "planning_failed"
    assert record.status == "rejected" and record.plan is None


@pytest.mark.parametrize(
    ("error", "status"), [("timeout", 504), ("rate_limited", 429), ("auth", 502)]
)
def test_model_errors_map_to_statuses(tmp_path: Path, error: str, status: int) -> None:
    response, records = call(tmp_path, [planner(error=error)])
    assert response.status_code == status
    assert response.json()["error"] == f"llm_{error}" and records == []


def test_asking_needs_a_model(tmp_path: Path) -> None:
    response, _ = call(tmp_path, None)
    assert response.status_code == 503
    assert response.json()["error"] == "not_configured"


def test_asking_needs_a_key(tmp_path: Path) -> None:
    response, records = call(
        tmp_path,
        [planner(PLAN), writer()],
        lambda c, _: c.post("/api/v1/ask", json={"question": QUESTION}),
    )
    assert response.status_code == 401 and records == []


@pytest.mark.parametrize("question", ["", "x" * 1001])
def test_empty_and_huge_questions_are_refused(tmp_path: Path, question: str) -> None:
    response, _ = call(
        tmp_path,
        [planner(PLAN), writer()],
        lambda c, a: c.post("/api/v1/ask", json={"question": question}, headers=a),
    )
    assert response.status_code == 422
