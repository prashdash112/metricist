"""POST /api/v1/query with fake sources: auth, policy, errors and audit."""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from test_policy import CONFIG, sql
from test_query_service import Spy

from metricist.api.app import create_app
from metricist.app.query import QueryService
from metricist.app.runtime import Runtime
from metricist.config import StoreConfig
from metricist.connectors.base import Connector
from metricist.domain.audit import AuditRecord
from metricist.policy import Policy
from metricist.store.audit import AuditLog
from metricist.store.db import create_engine, store_url, upgrade
from metricist.store.keys import KeyStore

Call = Callable[[httpx2.AsyncClient, dict[str, str]], Awaitable[httpx2.Response]]


def call(
    tmp_path: Path, request: Call, connectors: dict[str, Connector] | None = None
) -> tuple[httpx2.Response, list[AuditRecord]]:
    async def go() -> tuple[httpx2.Response, list[AuditRecord]]:
        engine = create_engine(store_url(StoreConfig(path=tmp_path / "api.db")))
        await upgrade(engine)
        keys = KeyStore(engine)
        created = await keys.create(
            name="bot", kind="agent", principal_id="bot1", on_behalf_of="alice"
        )
        log = AuditLog(engine)
        sources = {"app": Spy()} if connectors is None else connectors
        runtime = Runtime(
            engine=engine,
            connectors=sources,
            keys=keys,
            queries=QueryService(Policy(CONFIG), sources, log),
        )
        app = create_app(runtime=runtime)
        transport = httpx2.ASGITransport(app=app)
        try:
            async with httpx2.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                auth = {"Authorization": f"Bearer {created.secret}"}
                response = await request(client, auth)
            return response, await log.recent()
        finally:
            await engine.dispose()

    return asyncio.run(go())


def plan_json(**changes: Any) -> dict[str, Any]:
    return sql(**changes).model_dump(mode="json")


def test_a_valid_plan_returns_evidence_and_is_audited(tmp_path: Path) -> None:
    response, (record,) = call(
        tmp_path,
        lambda c, auth: c.post(
            "/api/v1/query", json=plan_json(group_by=["region"]), headers=auth
        ),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "app" and body["series"]
    assert record.status == "ok" and record.entry_point == "api"
    assert record.principal.on_behalf_of == "alice"
    assert response.headers["x-request-id"]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer mtr_nope_nope"},
        {"Authorization": "Basic dXNlcg=="},
    ],
    ids=["missing", "unknown", "wrong-scheme"],
)
def test_requests_without_a_valid_key_are_refused(
    tmp_path: Path, headers: dict[str, str]
) -> None:
    spy = Spy()
    response, records = call(
        tmp_path,
        lambda c, _: c.post("/api/v1/query", json=plan_json(), headers=headers),
        {"app": spy},
    )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json() == {
        "error": "unauthorized",
        "message": "a valid API key is required",
    }
    assert spy.compiled == [] and records == []


def test_unauthenticated_invalid_bodies_get_401_not_validation_details(
    tmp_path: Path,
) -> None:
    response, records = call(
        tmp_path, lambda c, _: c.post("/api/v1/query", content=b"{not json")
    )
    assert response.status_code == 401 and records == []


@pytest.mark.parametrize(
    "body",
    [{"kind": "postgres"}, {"kind": "sql", "query": "SELECT 1"}, "not an object"],
    ids=["incomplete", "raw-sql", "string"],
)
def test_invalid_plans_are_422_and_audited(tmp_path: Path, body: Any) -> None:
    response, (record,) = call(
        tmp_path, lambda c, auth: c.post("/api/v1/query", json=body, headers=auth)
    )
    assert response.status_code == 422
    assert response.json()["error"] == "invalid"
    assert record.status == "rejected" and record.plan is None
    assert record.reason is not None and record.reason.startswith("invalid plan:")


def test_policy_rejections_are_403_with_the_reason(tmp_path: Path) -> None:
    spy = Spy()
    response, (record,) = call(
        tmp_path,
        lambda c, auth: c.post(
            "/api/v1/query", json=plan_json(group_by=["user_id"]), headers=auth
        ),
        {"app": spy},
    )
    assert response.status_code == 403
    assert response.json() == {
        "error": "rejected",
        "message": "logins.user_id is sensitive",
    }
    assert spy.compiled == [] and record.status == "rejected"


@pytest.mark.parametrize(
    ("fault", "status", "code"),
    [("unavailable", 503, "unavailable"), ("too_large", 422, "too_large")],
)
def test_source_failures_map_to_statuses(
    tmp_path: Path, fault: Any, status: int, code: str
) -> None:
    response, (record,) = call(
        tmp_path,
        lambda c, auth: c.post("/api/v1/query", json=plan_json(), headers=auth),
        {"app": Spy(fault=fault)},
    )
    assert response.status_code == status
    assert response.json()["error"] == code and record.status == "error"


def test_without_a_runtime_there_is_no_query_route(tmp_path: Path) -> None:
    async def go() -> int:
        transport = httpx2.ASGITransport(app=create_app())
        async with httpx2.AsyncClient(transport=transport, base_url="http://t") as c:
            return (await c.post("/api/v1/query", json={})).status_code

    assert asyncio.run(go()) == 404


def test_the_query_route_is_documented_in_openapi(tmp_path: Path) -> None:
    response, _ = call(tmp_path, lambda c, _: c.get("/openapi.json"))
    operation = response.json()["paths"]["/api/v1/query"]["post"]
    assert {"200", "401", "403", "422", "503", "504"} <= set(operation["responses"])
    assert "requestBody" in operation
