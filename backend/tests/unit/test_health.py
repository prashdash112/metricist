import asyncio

import pytest
from fastapi.testclient import TestClient

from metricist.api import app as app_module
from metricist.api.app import create_app


async def passing() -> bool:
    return True


async def failing() -> bool:
    return False


async def raising() -> bool:
    raise RuntimeError("connect to postgresql://app:hunter2@db:5432/app failed")


async def hanging() -> bool:
    await asyncio.sleep(10)
    return True


def test_healthz_is_ok() -> None:
    response = TestClient(create_app()).get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_healthz_ignores_dependency_failures() -> None:
    client = TestClient(create_app({"postgres": failing}))
    assert client.get("/healthz").status_code == 200


def test_readyz_is_ready_without_checks() -> None:
    response = TestClient(create_app()).get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_readyz_is_ready_when_all_checks_pass() -> None:
    client = TestClient(create_app({"postgres": passing, "prometheus": passing}))
    assert client.get("/readyz").status_code == 200


def test_readyz_names_failed_checks_without_details() -> None:
    client = TestClient(
        create_app({"postgres": passing, "prometheus": failing, "search": raising})
    )
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "failed": ["prometheus", "search"],
    }
    assert "hunter2" not in response.text


def test_readyz_fails_a_check_that_hangs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "READINESS_TIMEOUT_SECONDS", 0.01)
    response = TestClient(create_app({"postgres": hanging})).get("/readyz")
    assert response.status_code == 503
    assert response.json()["failed"] == ["postgres"]
