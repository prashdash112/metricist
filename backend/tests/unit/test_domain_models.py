from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from metricist.domain.audit import AuditRecord
from metricist.domain.catalog import MetricDefinition, Source
from metricist.domain.dashboard import ChartSpec, Dashboard, Panel
from metricist.domain.evidence import Evidence, Point, Series
from metricist.domain.principal import Principal

NOW = datetime(2026, 12, 1, tzinfo=UTC)
PLAN = {
    "kind": "prometheus",
    "source": "metrics",
    "metric": "http_requests_total",
    "function": "rate",
    "time_range": {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
}
HUMAN = {"id": "prashant", "kind": "human"}
AGENT = {"id": "agent-1", "kind": "agent", "on_behalf_of": "prashant"}


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"id": "agent-1", "kind": "agent"}, "needs on_behalf_of"),
        ({**HUMAN, "on_behalf_of": "someone"}, "can't act on behalf of another"),
        ({**AGENT, "on_behalf_of": "agent-1"}, "on behalf of itself"),
        ({"id": "a b", "kind": "human"}, "String should match pattern"),
        ({"id": "x", "kind": "service"}, "Input should be"),
    ],
)
def test_principal_rules(data: dict[str, Any], expected: str) -> None:
    with pytest.raises(ValidationError, match=expected):
        Principal.model_validate(data)


def test_valid_principals() -> None:
    assert Principal.model_validate(AGENT).on_behalf_of == "prashant"
    assert Principal.model_validate(HUMAN).on_behalf_of is None


def test_source_never_carries_connection_details() -> None:
    with pytest.raises(ValidationError, match="Extra inputs"):
        Source.model_validate(
            {"name": "app_db", "kind": "postgres", "dsn": "postgresql://x"}
        )


def test_metric_definition_rules() -> None:
    data = {
        "name": "failed_logins",
        "version": 1,
        "description": "Logins where success is false.",
        "unit": "count",
        "source": "app_db",
        "dimensions": ["region", "method"],
        "plan": {
            "kind": "postgres",
            "source": "app_db",
            "table": "logins",
            "aggregation": "count",
            "filters": [{"field": "success", "op": "eq", "value": False}],
        },
    }
    assert MetricDefinition.model_validate(data).version == 1
    with pytest.raises(ValidationError, match="plan.source must match"):
        MetricDefinition.model_validate({**data, "source": "other"})
    with pytest.raises(ValidationError, match="greater than 0"):
        MetricDefinition.model_validate({**data, "version": 0})
    with pytest.raises(ValidationError, match="duplicate dimensions"):
        MetricDefinition.model_validate({**data, "dimensions": ["region", "region"]})


def test_evidence_shapes_and_emptiness() -> None:
    series = Series(
        labels={"service": "api"}, points=[Point(timestamp=NOW, value=0.25)]
    )
    evidence = Evidence(source="metrics", query="rate(x[5m])", series=[series])
    assert not evidence.is_empty
    assert Evidence(source="metrics", query="q", series=[Series(points=[])]).is_empty
    with pytest.raises(ValidationError, match="needs a caveat"):
        Evidence(source="metrics", query="q", series=[series], truncated=True)


def test_evidence_is_immutable() -> None:
    evidence = Evidence(source="metrics", query="q", series=[])
    with pytest.raises(ValidationError, match="frozen"):
        evidence.truncated = True  # type: ignore[misc]


def test_chart_spec_types_are_closed() -> None:
    assert ChartSpec(type="line", title="Requests").type == "line"
    with pytest.raises(ValidationError, match="Input should be"):
        ChartSpec.model_validate({"type": "html", "title": "x"})


def test_panels_store_plans_not_results() -> None:
    panel = Panel.model_validate({"title": "Request rate", "plan": PLAN})
    assert panel.plan.kind == "prometheus"
    with pytest.raises(ValidationError, match="Extra inputs"):
        Panel.model_validate(
            {"title": "Request rate", "plan": PLAN, "evidence": {"series": []}}
        )


def test_dashboard_rules() -> None:
    panel = Panel.model_validate({"title": "Request rate", "plan": PLAN})
    data = {"title": "API", "owner": "prashant", "created_at": NOW}
    assert Dashboard.model_validate({**data, "panels": [panel]}).panels == [panel]
    with pytest.raises(ValidationError, match="at least 1 item"):
        Dashboard.model_validate({**data, "panels": []})
    with pytest.raises(ValidationError, match="duplicate panel ids"):
        Dashboard.model_validate({**data, "panels": [panel, panel]})


def test_audit_records_for_agents_keep_the_human() -> None:
    record = AuditRecord.model_validate(
        {
            "at": NOW,
            "principal": AGENT,
            "entry_point": "mcp",
            "plan": PLAN,
            "definitions": [{"name": "request_rate", "version": 2}],
            "status": "ok",
            "duration_ms": 12.5,
        }
    )
    assert record.principal.on_behalf_of == "prashant"


def test_rejected_audit_records_need_a_reason_and_allow_no_plan() -> None:
    data = {
        "at": NOW,
        "principal": HUMAN,
        "entry_point": "api",
        "plan": None,
        "status": "rejected",
        "duration_ms": 0,
    }
    with pytest.raises(ValidationError, match="needs a reason"):
        AuditRecord.model_validate(data)
    record = AuditRecord.model_validate({**data, "reason": "invalid plan"})
    assert record.plan is None
