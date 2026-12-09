import io
import json
import logging
import re

import pytest
from fastapi.testclient import TestClient

from metricist.api.app import create_app
from metricist.telemetry.logging import build_handler


def test_generates_an_id_when_none_is_sent() -> None:
    response = TestClient(create_app()).get("/healthz")
    assert re.fullmatch(r"[0-9a-f]{32}", response.headers["x-request-id"])


def test_echoes_a_valid_incoming_id() -> None:
    response = TestClient(create_app()).get(
        "/healthz", headers={"X-Request-ID": "abc-123.DEF_4"}
    )
    assert response.headers["x-request-id"] == "abc-123.DEF_4"


@pytest.mark.parametrize("bad", ["a" * 129, "id;rm -rf", "../etc/passwd", " ", "ïd"])
def test_replaces_an_unsafe_incoming_id(bad: str) -> None:
    response = TestClient(create_app()).get(
        "/healthz", headers={b"X-Request-ID": bad.encode()}
    )
    assert response.headers["x-request-id"] != bad
    assert re.fullmatch(r"[0-9a-f]{32}", response.headers["x-request-id"])


def test_request_id_is_on_log_lines_for_that_request() -> None:
    stream = io.StringIO()
    logger = logging.getLogger("metricist.test.request_id")
    logger.addHandler(build_handler(stream))
    logger.setLevel(logging.INFO)
    logger.propagate = False

    app = create_app()

    @app.get("/log")
    async def log_something() -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        logger.info("handled")
        return {}

    response = TestClient(app).get("/log", headers={"X-Request-ID": "req-42"})

    record = json.loads(stream.getvalue().splitlines()[-1])
    assert record["message"] == "handled"
    assert record["request_id"] == response.headers["x-request-id"] == "req-42"
