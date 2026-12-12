"""Typed connector errors.

Messages may reach users and logs, so they never contain hosts, DSNs,
credentials or driver error text. Wrap driver exceptions with
`raise ... from None` so the original can't leak through the traceback
either. The API maps `code` to an HTTP response.
"""

from typing import ClassVar


class ConnectorError(Exception):
    """Base for every error a connector raises on purpose."""

    code: ClassVar[str] = "connector_error"

    def __init__(self, source: str, message: str) -> None:
        super().__init__(f"{source}: {message}")
        self.source = source
        self.message = message


class ConnectorTimeout(ConnectorError):
    """The query ran longer than the allowed time."""

    code = "timeout"


class ConnectorUnavailable(ConnectorError):
    """The source can't be reached or refused the connection."""

    code = "unavailable"


class InvalidPlan(ConnectorError):
    """The plan doesn't fit this source or its allowlist."""

    code = "invalid_plan"


class AccessDenied(ConnectorError):
    """The plan or query touches something it may not, such as a sensitive field."""

    code = "denied"


class ResultTooLarge(ConnectorError):
    """The result can't be bounded to the allowed size, so nothing is returned."""

    code = "too_large"
