"""The MCP server, in process: tools, agent keys, policy and audit."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from test_ask import ANSWER, PLAN, planner, write_config, writer
from test_ask import fake_sources as fake_sources  # autouse: env and fake sources

from metricist.app.runtime import Runtime
from metricist.config import load_config
from metricist.domain.audit import AuditRecord
from metricist.mcp.server import build_server
from metricist.store.audit import AuditLog
from metricist.store.db import create_engine, store_url, upgrade
from metricist.store.keys import KeyStore

WINDOW = {"start": "2026-12-01T00:00:00Z", "end": "2026-12-02T00:00:00Z"}

Use = Callable[[Client], Awaitable[Any]]


def session(
    tmp_path: Path, use: Use, *, kind: str = "agent", fixtures: bool = True
) -> tuple[Any, list[AuditRecord]]:
    config = load_config(
        write_config(tmp_path, [planner(PLAN), writer()] if fixtures else None)
    )

    async def go() -> tuple[Any, list[AuditRecord]]:
        engine = create_engine(store_url(config.store))
        await upgrade(engine)
        created = await KeyStore(engine).create(
            name="k",
            kind="agent" if kind == "agent" else "human",
            principal_id="bot1" if kind == "agent" else "alice",
            on_behalf_of="alice" if kind == "agent" else None,
        )
        await engine.dispose()
        runtime = await Runtime.open(config)
        try:
            server = build_server(runtime, stdio_key=created.secret)
            async with Client(server) as client:
                outcome = await use(client)
            return outcome, await AuditLog(runtime.engine).recent()
        finally:
            await runtime.close()

    return asyncio.run(go())


def call(tool: str, **arguments: Any) -> Use:
    return lambda client: client.call_tool(tool, arguments)


def data(result: Any) -> Any:
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


def error(result: Any) -> str:
    assert result.is_error
    return result.content[0].text


def test_the_four_tools_are_listed(tmp_path: Path) -> None:
    tools, _ = session(tmp_path, lambda c: c.list_tools())
    assert {t.name for t in tools.tools} == {
        "list_metrics",
        "describe_metric",
        "query",
        "ask",
    }


def test_metrics_are_listed_without_sensitive_fields(tmp_path: Path) -> None:
    result, records = session(tmp_path, call("list_metrics"))
    metrics = data(result)["metrics"]
    assert len(metrics) == 7 and "email" not in json.dumps(metrics)
    assert {m["name"] for m in metrics} >= {"failed_logins", "p95_latency"}
    assert records == []


def test_describe_metric_gives_the_plan_template(tmp_path: Path) -> None:
    async def both(client: Client) -> tuple[Any, Any]:
        return (
            await client.call_tool("describe_metric", {"name": "failed_logins"}),
            await client.call_tool("describe_metric", {"name": "users_table"}),
        )

    (found, missing), _ = session(tmp_path, both)
    described = data(found)
    assert described["dimensions"] == ["region", "method"]
    assert described["plan_template"]["table"] == "logins"
    assert "no metric named 'users_table'" in error(missing)


def template_plan(**changes: Any) -> dict[str, Any]:
    return {
        "kind": "postgres",
        "source": "app_db",
        "table": "logins",
        "aggregation": "count",
        "filters": [{"field": "success", "op": "eq", "value": False}],
        "time_range": WINDOW,
    } | changes


def test_a_typed_query_is_audited_as_the_agent(tmp_path: Path) -> None:
    result, (record,) = session(
        tmp_path, call("query", plan=template_plan(group_by=["region"]))
    )
    assert data(result)["query"].startswith("FAKE ")
    assert record.status == "ok" and record.entry_point == "mcp"
    assert record.principal.kind == "agent"
    assert record.principal.on_behalf_of == "alice"


@pytest.mark.parametrize(
    ("plan", "reason"),
    [
        ({"kind": "postgres", "query": "SELECT * FROM users"}, "invalid plan"),
        (template_plan(table="users", filters=[], group_by=["email"]), "rejected"),
    ],
    ids=["not-a-plan", "sensitive-field"],
)
def test_bad_plans_are_refused_and_audited(
    tmp_path: Path, plan: dict[str, Any], reason: str
) -> None:
    result, (record,) = session(tmp_path, call("query", plan=plan))
    assert f": {reason}" in error(result)
    assert record.status == "rejected" and record.entry_point == "mcp"


def test_ask_answers_with_the_query_behind_it(tmp_path: Path) -> None:
    result, (record,) = session(tmp_path, call("ask", question="failed logins"))
    answer = data(result)
    assert answer["text"] == ANSWER and answer["query"].startswith("FAKE ")
    assert record.entry_point == "mcp" and record.principal.id == "bot1"


def test_ask_needs_a_model(tmp_path: Path) -> None:
    result, _ = session(tmp_path, call("ask", question="logins"), fixtures=False)
    assert "asking needs" in error(result)


@pytest.mark.parametrize(
    "use",
    [call("list_metrics"), call("query", plan=template_plan())],
    ids=["list", "query"],
)
def test_human_keys_are_refused(tmp_path: Path, use: Use) -> None:
    result, records = session(tmp_path, use, kind="human")
    assert "MCP needs an agent key" in error(result) and records == []


def over_http(tmp_path: Path, token: str | None) -> tuple[Any, list[AuditRecord]]:
    """A real streamable HTTP exchange, in process, with `token` as the bearer."""
    config = load_config(write_config(tmp_path, [planner(PLAN), writer()]))

    async def go() -> tuple[Any, list[AuditRecord]]:
        engine = create_engine(store_url(config.store))
        await upgrade(engine)
        created = await KeyStore(engine).create(
            name="k", kind="agent", principal_id="bot1", on_behalf_of="alice"
        )
        await engine.dispose()
        runtime = await Runtime.open(config)
        try:
            server = build_server(runtime)
            app = server.streamable_http_app(stateless_http=True, json_response=True)
            secret = created.secret if token is None else token
            async with (
                server.session_manager.run(),
                httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=app),
                    headers={"Authorization": f"Bearer {secret}"},
                ) as http,
                Client(
                    streamable_http_client(
                        "http://127.0.0.1:8001/mcp", http_client=http
                    )
                ) as client,
            ):
                outcome = await client.call_tool("ask", {"question": "failed logins"})
            return outcome, await AuditLog(runtime.engine).recent()
        finally:
            await runtime.close()

    return asyncio.run(go())


def test_over_http_each_request_brings_its_own_key(tmp_path: Path) -> None:
    result, (record,) = over_http(tmp_path, None)
    assert data(result)["text"] == ANSWER
    assert record.entry_point == "mcp" and record.principal.id == "bot1"


def test_over_http_a_bad_key_is_refused(tmp_path: Path) -> None:
    result, records = over_http(tmp_path, "mtr_nope_nope")
    assert "a valid API key is required" in error(result) and records == []
