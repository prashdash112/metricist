"""The fake connector, run through the shared contract in both of its kinds."""

import pytest
from contract import ConnectorContract, Failing, a_week

from metricist.connectors.base import (
    Connector,
    DiscoveredEntity,
    DiscoveredField,
    Discovery,
)
from metricist.connectors.fake import FakeConnector, Fault
from metricist.domain.plan import PostgresPlan, PrometheusPlan, QueryPlan

# Stands in for a DSN; the contract checks no error ever repeats it.
SECRET = "changeme-local-only"

POSTGRES = Discovery(
    source="app",
    entities=[
        DiscoveredEntity(
            name="logins",
            fields=[
                DiscoveredField(name="region"),
                DiscoveredField(name="success"),
                DiscoveredField(name="email", sensitive=True),
            ],
        )
    ],
)
PROMETHEUS = Discovery(
    source="metrics",
    entities=[
        DiscoveredEntity(
            name="http_requests_total",
            fields=[
                DiscoveredField(name="service"),
                DiscoveredField(name="client_ip", sensitive=True),
            ],
        )
    ],
)


class TestFakePostgres(ConnectorContract):
    @pytest.fixture
    def connector(self) -> Connector:
        return FakeConnector(POSTGRES, "postgres")

    @pytest.fixture
    def valid_plan(self) -> QueryPlan:
        return PostgresPlan(
            kind="postgres",
            source="app",
            table="logins",
            aggregation="count",
            time_range=a_week(),
            bucket="hour",
            group_by=["region"],
        )

    @pytest.fixture
    def unlisted_plan(self, valid_plan: QueryPlan) -> QueryPlan:
        return valid_plan.model_copy(update={"table": "users"})

    @pytest.fixture
    def sensitive_plan(self, valid_plan: QueryPlan) -> QueryPlan:
        return valid_plan.model_copy(update={"group_by": ["email"]})

    @pytest.fixture
    def failing(self) -> Failing:
        def build(fault: str) -> Connector:
            return FakeConnector(POSTGRES, "postgres", fault=_fault(fault))

        return build

    @pytest.fixture
    def secrets(self) -> list[str]:
        return [SECRET]


class TestFakePrometheus(ConnectorContract):
    @pytest.fixture
    def connector(self) -> Connector:
        return FakeConnector(PROMETHEUS, "prometheus")

    @pytest.fixture
    def valid_plan(self) -> QueryPlan:
        return PrometheusPlan(
            kind="prometheus",
            source="metrics",
            metric="http_requests_total",
            function="rate",
            time_range=a_week(),
            group_by=["service"],
        )

    @pytest.fixture
    def unlisted_plan(self, valid_plan: QueryPlan) -> QueryPlan:
        return valid_plan.model_copy(update={"metric": "node_cpu_seconds_total"})

    @pytest.fixture
    def sensitive_plan(self, valid_plan: QueryPlan) -> QueryPlan:
        return valid_plan.model_copy(update={"group_by": ["client_ip"]})

    @pytest.fixture
    def failing(self) -> Failing:
        def build(fault: str) -> Connector:
            return FakeConnector(PROMETHEUS, "prometheus", fault=_fault(fault))

        return build

    @pytest.fixture
    def secrets(self) -> list[str]:
        return [SECRET]


def _fault(name: str) -> Fault:
    assert name in ("timeout", "unavailable", "denied", "too_large")
    return name
