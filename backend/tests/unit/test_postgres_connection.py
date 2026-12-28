from datetime import UTC, datetime
from typing import Any, get_args

import pytest

from metricist.config import PostgresSource
from metricist.connectors import errors
from metricist.connectors.postgres import PostgresConnector
from metricist.connectors.postgres.connector import (
    build_discovery,
    engine_url,
    sqlstate,
    translate_error,
)
from metricist.domain.plan import PostgresAggregation, PostgresPlan
from metricist.domain.time_range import TimeRange

PASSWORD = "changeme-local-only"
DSN = f"postgresql://metricist_ro:{PASSWORD}@db.internal:5433/app"


def source(
    dsn: str = DSN, tables: list[dict[str, Any]] | None = None
) -> PostgresSource:
    return PostgresSource.model_validate(
        {
            "kind": "postgres",
            "name": "app",
            "dsn": "${APP_DSN}",
            "tables": tables
            or [
                {
                    "name": "logins",
                    "time_column": "occurred_at",
                    "columns": ["occurred_at", "region", "success"],
                },
                {
                    "name": "users",
                    "columns": ["plan", {"name": "email", "sensitive": True}],
                },
            ],
        },
        context={"env": {"APP_DSN": dsn}},
    )


class DriverError(Exception):
    def __init__(self, code: str | None) -> None:
        super().__init__(f"connection to db.internal as metricist_ro failed ({code})")
        self.sqlstate = code


@pytest.mark.parametrize("scheme", ["postgresql", "postgres", "postgresql+asyncpg"])
def test_engine_url_uses_the_asyncpg_driver(scheme: str) -> None:
    url = engine_url(f"{scheme}://u:p@localhost:5432/app")
    assert url.drivername == "postgresql+asyncpg"
    assert (url.host, url.port, url.database) == ("localhost", 5432, "app")


@pytest.mark.parametrize(
    "dsn", [f"mysql://u:{PASSWORD}@db.internal/app", f"not a url {PASSWORD}"]
)
def test_bad_connection_strings_are_rejected_without_echoing_them(dsn: str) -> None:
    with pytest.raises(errors.ConnectorUnavailable) as caught:
        PostgresConnector(source(dsn))
    assert PASSWORD not in str(caught.value)
    assert "db.internal" not in str(caught.value)
    assert caught.value.__cause__ is None


def test_capabilities_cover_every_postgres_aggregation() -> None:
    caps = PostgresConnector(source()).capabilities()
    assert caps.kind == "postgres"
    assert caps.operations == set(get_args(PostgresAggregation))
    assert caps.time_buckets


def test_discovery_keeps_only_configured_columns_that_exist() -> None:
    present = {
        "public.logins": {"occurred_at", "region", "success", "failure_reason"},
        "public.users": {"plan", "email", "created_at"},
        "public.signups": {"id"},
    }
    discovery = build_discovery(source(), present)
    assert discovery.source == "app"
    logins = discovery.entity("logins")
    users = discovery.entity("users")
    assert logins is not None and users is not None
    assert [f.name for f in logins.fields] == ["occurred_at", "region", "success"]
    assert logins.time_column == "occurred_at"
    email = users.field("email")
    assert email is not None and email.sensitive
    assert users.field("created_at") is None
    assert discovery.entity("signups") is None


def test_missing_tables_columns_and_time_columns_are_left_out() -> None:
    present = {"public.logins": {"region", "success"}}
    discovery = build_discovery(source(), present)
    assert [e.name for e in discovery.entities] == ["logins"]
    logins = discovery.entities[0]
    assert [f.name for f in logins.fields] == ["region", "success"]
    assert logins.time_column is None


def test_schema_qualified_tables_are_matched_by_schema() -> None:
    tables = [{"name": "audit.events", "columns": ["kind"]}]
    found = build_discovery(source(tables=tables), {"audit.events": {"kind"}})
    assert [e.name for e in found.entities] == ["audit.events"]
    assert (
        build_discovery(source(tables=tables), {"public.events": {"kind"}}).entities
        == []
    )


def test_sqlstate_is_found_through_wrapping_exceptions() -> None:
    wrapper = RuntimeError("wrapped")
    wrapper.__cause__ = DriverError("28P01")
    assert sqlstate(wrapper) == "28P01"
    assert sqlstate(ValueError("plain")) is None


@pytest.mark.parametrize(
    ("code", "expected", "message"),
    [
        ("28P01", errors.ConnectorUnavailable, "rejected the credentials"),
        ("28000", errors.ConnectorUnavailable, "rejected the credentials"),
        ("3D000", errors.ConnectorUnavailable, "does not exist"),
        ("57014", errors.ConnectorTimeout, "exceeded 30s"),
        ("42501", errors.AccessDenied, "refused the query"),
        ("25006", errors.AccessDenied, "refused the query"),
        ("53300", errors.ConnectorUnavailable, "no free connections"),
        ("08006", errors.ConnectorUnavailable, "unreachable"),
        ("57P01", errors.ConnectorUnavailable, "unreachable"),
        ("XX000", errors.ConnectorUnavailable, "returned an error"),
        (None, errors.ConnectorUnavailable, "unreachable"),
    ],
)
def test_driver_errors_become_typed_errors_without_driver_text(
    code: str | None, expected: type[errors.ConnectorError], message: str
) -> None:
    error = translate_error("app", DriverError(code))
    assert type(error) is expected
    assert message in error.message
    for leak in ("db.internal", "metricist_ro", "failed"):
        assert leak not in str(error)


def test_query_building_is_not_available_yet() -> None:
    plan = PostgresPlan(
        kind="postgres",
        source="app",
        table="logins",
        aggregation="count",
        time_range=TimeRange(
            start=datetime(2026, 11, 1, tzinfo=UTC),
            end=datetime(2026, 12, 1, tzinfo=UTC),
        ),
    )
    with pytest.raises(NotImplementedError):
        PostgresConnector(source()).compile(plan)
