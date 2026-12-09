"""JSON logging with secret redaction."""

import json
import logging
import re
import sys
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, TextIO, cast

REDACTED = "[REDACTED]"

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

_SECRET_KEY = re.compile(
    r"authorization|cookie|password|passwd|secret|token|api[_-]?key", re.IGNORECASE
)
_AUTH_SCHEME = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_URL_PASSWORD = re.compile(r"([a-z][a-z0-9+.-]*://[^:/@\s]+:)[^@\s]+@", re.IGNORECASE)
_QUERY_SECRET = re.compile(
    r"\b(password|passwd|secret|token|api[_-]?key)=[^\s&]+", re.IGNORECASE
)

# Attributes every LogRecord has; anything else on a record came from `extra=`.
# uvicorn adds color_message, a copy of the message with terminal escape codes.
_STANDARD_ATTRS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message",
    "asctime",
    "color_message",
}


def redact_text(text: str) -> str:
    """Mask credentials that commonly leak into messages and URLs."""
    text = _AUTH_SCHEME.sub(rf"\1 {REDACTED}", text)
    text = _URL_PASSWORD.sub(rf"\1{REDACTED}@", text)
    return _QUERY_SECRET.sub(rf"\1={REDACTED}", text)


def redact_value(key: str, value: Any) -> Any:
    """Redact a logged value, masking it entirely when its key names a secret."""
    if _SECRET_KEY.search(key):
        return REDACTED
    if isinstance(value, Mapping):
        items = cast("Mapping[Any, Any]", value)
        return {str(k): redact_value(str(k), v) for k, v in items.items()}
    if isinstance(value, list | tuple):
        values = cast("list[Any] | tuple[Any, ...]", value)
        return [redact_value(key, v) for v in values]
    if isinstance(value, str):
        return redact_text(value)
    return value


class RedactionFilter(logging.Filter):
    """Redact the message and `extra` fields of every record a handler emits."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_text(record.getMessage())
        record.args = None
        for key, value in list(vars(record).items()):
            if key not in _STANDARD_ATTRS:
                setattr(record, key, redact_value(key, value))
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with the current request ID when there is one."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = request_id_var.get()
        if request_id is not None:
            payload["request_id"] = request_id
        for key, value in vars(record).items():
            if key not in _STANDARD_ATTRS:
                payload[key] = value
        if record.exc_info:
            payload["exc_info"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, default=str)


def build_handler(stream: TextIO) -> logging.Handler:
    """A stream handler that writes redacted JSON lines."""
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(RedactionFilter())
    return handler


def configure_logging(level: str = "INFO") -> None:
    """Send all logs, including uvicorn's, through one redacting JSON handler."""
    root = logging.getLogger()
    root.handlers = [build_handler(sys.stderr)]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
