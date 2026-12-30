"""A real MCP client against `metricist mcp`, over stdio and HTTP, on demo data."""

import asyncio
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from test_ask_demo import (
    answer_fixture,
    configure,
    failed_logins_by_region,
    plan_fixture,
)
from test_ask_demo import demo_dsn as demo_dsn  # autouse: the demo database
from test_postgres_connector import RO_DSN

from metricist.config import load_config
from metricist.domain.audit import AuditRecord
from metricist.store.audit import AuditLog
from metricist.store.db import create_engine, store_url
from metricist.store.keys import KeyStore

pytestmark = pytest.mark.integration

METRICIST = str(Path(sys.executable).parent / "metricist")
QUESTION = "failed logins yesterday by region"


@pytest.fixture
def demo(tmp_path: Path) -> tuple[Path, str, str]:
    """A demo config with a fake model, an agent key, and the expected answer."""
    expected = failed_logins_by_region()
    top = max(expected, key=lambda region: expected[region])
    text = f"{top} had the most failed logins: {expected[top]}."
    config, _ = configure(
        tmp_path,
        [
            plan_fixture(metric="failed_logins", group_by=["region"]),
            answer_fixture(text),
        ],
    )

    async def agent() -> str:
        engine = create_engine(store_url(load_config(config).store))
        try:
            created = await KeyStore(engine).create(
                name="mcp", kind="agent", principal_id="ci-bot", on_behalf_of="alice"
            )
            return created.secret
        finally:
            await engine.dispose()

    return config, asyncio.run(agent()), text


def env(key: str) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "METRICIST_APP_DB_DSN": RO_DSN,
        "METRICIST_API_KEY": key,
    }


def audit(config: Path) -> list[AuditRecord]:
    async def read() -> list[AuditRecord]:
        engine = create_engine(store_url(load_config(config).store))
        try:
            return await AuditLog(engine).recent()
        finally:
            await engine.dispose()

    return asyncio.run(read())


async def exchange(client: Client) -> tuple[set[str], Any]:
    tools = await client.list_tools()
    answer = await client.call_tool("ask", {"question": QUESTION})
    return {t.name for t in tools.tools}, answer


def check(config: Path, tools: set[str], answer: Any, text: str) -> None:
    assert tools == {"list_metrics", "describe_metric", "query", "ask"}
    assert not answer.is_error, answer.content
    assert text in answer.content[0].text
    (record,) = audit(config)
    assert record.entry_point == "mcp" and record.status == "ok"
    assert record.principal.kind == "agent" and record.principal.id == "ci-bot"
    assert record.principal.on_behalf_of == "alice"


def test_stdio(demo: tuple[Path, str, str]) -> None:
    config, key, text = demo
    params = StdioServerParameters(
        command=METRICIST, args=["mcp", "-c", str(config)], env=env(key)
    )

    async def go() -> tuple[set[str], Any]:
        async with Client(params) as client:
            return await exchange(client)

    tools, answer = asyncio.run(go())
    check(config, tools, answer, text)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def http_server(demo: tuple[Path, str, str]) -> Iterator[str]:
    config, _, _ = demo
    port = free_port()
    process = subprocess.Popen(
        [METRICIST, "mcp", "-c", str(config), "--http", "--port", str(port)],
        env=env(""),
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.2)
        else:
            pytest.fail("metricist mcp --http didn't start")
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_streamable_http(demo: tuple[Path, str, str], http_server: str) -> None:
    config, key, text = demo

    async def go(token: str) -> tuple[set[str], Any]:
        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http,
            Client(streamable_http_client(http_server, http_client=http)) as client,
        ):
            return await exchange(client)

    _, refused = asyncio.run(go("mtr_nope_nope"))
    assert refused.is_error and audit(config) == []
    tools, answer = asyncio.run(go(key))
    check(config, tools, answer, text)
