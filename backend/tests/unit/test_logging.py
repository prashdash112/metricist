import io
import json
import logging
from typing import Any

import pytest

from metricist.telemetry.logging import REDACTED, build_handler


@pytest.fixture
def capture() -> tuple[logging.Logger, io.StringIO]:
    stream = io.StringIO()
    logger = logging.getLogger("metricist.test.logging")
    logger.handlers = [build_handler(stream)]
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger, stream


def last_record(stream: io.StringIO) -> dict[str, Any]:
    return json.loads(stream.getvalue().splitlines()[-1])


def test_writes_one_json_object_per_line(
    capture: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, stream = capture
    logger.info("hello %s", "world", extra={"rows": 3})
    record = last_record(stream)
    assert record["message"] == "hello world"
    assert record["level"] == "INFO"
    assert record["logger"] == "metricist.test.logging"
    assert record["rows"] == 3
    assert "ts" in record
    assert "request_id" not in record


def test_redacts_secret_named_fields_at_any_depth(
    capture: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, stream = capture
    logger.info(
        "request",
        extra={
            "headers": {"Authorization": "Bearer abc", "Accept": "application/json"},
            "api_key": "k-123",
            "cookies": [{"session_token": "s-456"}],
        },
    )
    record = last_record(stream)
    assert record["headers"] == {
        "Authorization": REDACTED,
        "Accept": "application/json",
    }
    assert record["api_key"] == REDACTED
    assert record["cookies"] == REDACTED
    raw = stream.getvalue()
    for secret in ("abc", "k-123", "s-456"):
        assert secret not in raw


@pytest.mark.parametrize(
    ("message", "secret", "expected"),
    [
        ("auth header Bearer eyJhbGciOi.x-y", "eyJhbGciOi", f"Bearer {REDACTED}"),
        ("auth header Basic dXNlcjpwYXNz", "dXNlcjpwYXNz", f"Basic {REDACTED}"),
        (
            "connect postgresql://app:hunter2@db:5432/app failed",
            "hunter2",
            f"postgresql://app:{REDACTED}@db:5432/app",
        ),
        ('"GET /api?token=t0k3n&q=1 HTTP/1.1" 200', "t0k3n", f"token={REDACTED}&q=1"),
    ],
)
def test_redacts_credentials_in_messages(
    capture: tuple[logging.Logger, io.StringIO],
    message: str,
    secret: str,
    expected: str,
) -> None:
    logger, stream = capture
    logger.info(message)
    assert secret not in stream.getvalue()
    assert expected in last_record(stream)["message"]


def test_redacts_secrets_passed_as_format_args(
    capture: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, stream = capture
    logger.info("sending %s", "Bearer abc123")
    assert "abc123" not in stream.getvalue()


def test_redacts_exception_text(capture: tuple[logging.Logger, io.StringIO]) -> None:
    logger, stream = capture
    try:
        raise ConnectionError("postgresql://app:hunter2@db/app refused")
    except ConnectionError:
        logger.exception("query failed")
    assert "hunter2" not in stream.getvalue()
    assert "ConnectionError" in last_record(stream)["exc_info"]
