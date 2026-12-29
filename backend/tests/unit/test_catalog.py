"""Metric definitions: loading, checking against config, and prompt context."""

import json
from pathlib import Path
from typing import Any

import pytest
from test_config import ENV, EXAMPLE

from metricist.catalog.context import ContextBuilder, words
from metricist.catalog.loader import Catalog, CatalogError, load_catalog
from metricist.config import Config, load_config
from metricist.domain.catalog import MetricDefinition

CONFIG = load_config(EXAMPLE, env=ENV)
CATALOG_FILE = EXAMPLE.parent / "catalog.example.yaml"
SENSITIVE = {"email"}


def example() -> Catalog:
    return load_catalog(CATALOG_FILE, CONFIG)


def write(tmp_path: Path, *metrics: dict[str, Any], version: int = 1) -> Path:
    path = tmp_path / "catalog.yaml"
    # JSON is valid YAML.
    path.write_text(json.dumps({"version": version, "metrics": list(metrics)}))
    return path


def metric(**changes: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "name": "logins",
        "version": 1,
        "description": "Login attempts.",
        "unit": "count",
        "dimensions": ["region"],
        "plan": {
            "kind": "postgres",
            "source": "app_db",
            "table": "logins",
            "aggregation": "count",
        },
    }
    return fields | changes


def problems(tmp_path: Path, *metrics: dict[str, Any]) -> str:
    with pytest.raises(CatalogError) as caught:
        load_catalog(write(tmp_path, *metrics), CONFIG)
    return str(caught.value)


def test_the_example_catalog_loads_against_the_example_config() -> None:
    catalog = example()
    assert len(catalog.definitions) == 7
    failed = catalog.get("failed_logins")
    assert failed is not None and failed.source == "app_db"


def test_the_source_is_taken_from_the_plan(tmp_path: Path) -> None:
    (definition,) = load_catalog(write(tmp_path, metric()), CONFIG).definitions
    assert definition.source == "app_db"


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"dimensions": ["email"]}, "logins.email is not allowlisted"),
        (
            {"dimensions": ["no_such_column"]},
            "logins.no_such_column is not allowlisted",
        ),
        (
            {
                "dimensions": ["email"],
                "plan": {
                    "kind": "postgres",
                    "source": "app_db",
                    "table": "users",
                    "aggregation": "count",
                },
            },
            "users.email is sensitive",
        ),
        (
            {
                "plan": {
                    "kind": "postgres",
                    "source": "app_db",
                    "table": "users",
                    "aggregation": "count_distinct",
                    "column": "email",
                },
                "dimensions": [],
                "description": "Distinct email addresses that signed up.",
            },
            "the text names sensitive fields: email",
        ),
        (
            {
                "plan": {
                    "kind": "postgres",
                    "source": "app_db",
                    "table": "signups",
                    "aggregation": "count",
                }
            },
            "'signups' is not allowlisted",
        ),
        (
            {
                "plan": {
                    "kind": "postgres",
                    "source": "billing",
                    "table": "logins",
                    "aggregation": "count",
                }
            },
            "unknown source 'billing'",
        ),
        (
            {
                "plan": {
                    "kind": "prometheus",
                    "source": "metrics",
                    "metric": "up",
                    "function": "rate",
                }
            },
            "'up' is not allowlisted",
        ),
        ({"synonyms": ["by email"]}, "names sensitive fields: email"),
    ],
    ids=[
        "unknown-dimension",
        "not-a-column",
        "sensitive-dimension",
        "sensitive-text",
        "unlisted-table",
        "unknown-source",
        "unlisted-metric",
        "sensitive-synonym",
    ],
)
def test_definitions_that_reach_past_config_are_refused(
    tmp_path: Path, changes: dict[str, Any], reason: str
) -> None:
    assert reason in problems(tmp_path, metric(**changes))


def test_every_problem_is_reported_at_once(tmp_path: Path) -> None:
    text = problems(
        tmp_path,
        metric(),
        metric(),
        metric(name="bad", unit=""),
        metric(name="other", source="metrics"),
    )
    assert "3 problem(s)" in text
    assert "metric 'logins' is defined more than once" in text
    assert "metrics[2].unit: String should have at least 1 character" in text
    assert "plan.source must match" in text


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("version: 2\nmetrics: []\n", "expected `version: 1`"),
        ("version: 1\nmetrics: []\n", "non-empty list"),
        ("version: 1\nmetrics: [\n", "invalid YAML"),
        ("- just a list\n", "expected `version: 1`"),
    ],
)
def test_malformed_files_are_refused(tmp_path: Path, content: str, reason: str) -> None:
    path = tmp_path / "catalog.yaml"
    path.write_text(content)
    with pytest.raises(CatalogError, match=reason):
        load_catalog(path, CONFIG)


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CatalogError, match="file not found"):
        load_catalog(tmp_path / "nope.yaml", CONFIG)


def names(question: str) -> list[str]:
    return [d.name for d in ContextBuilder(example(), CONFIG).select(question)]


@pytest.mark.parametrize(
    ("question", "first"),
    [
        ("How many failed logins by region last week?", "failed_logins"),
        ("login attempts yesterday", "logins"),
        ("p95 latency for the api service", "p95_latency"),
        ("what was our traffic this month", "request_rate"),
        ("5xx errors per service", "server_errors"),
        ("new signups by plan", "new_users"),
        ("exceptions by kind", "application_errors"),
    ],
)
def test_the_best_matching_definition_comes_first(question: str, first: str) -> None:
    assert names(question)[0] == first


def test_unrelated_questions_select_nothing() -> None:
    assert names("what is the weather in Lisbon") == []
    assert names("show me the last week") == []


def test_selection_is_deterministic_and_bounded() -> None:
    question = "logins latency errors requests users traffic"
    builder = ContextBuilder(example(), CONFIG)
    assert builder.select(question) == builder.select(question)
    assert len(builder.select(question, limit=2)) == 2


def test_plurals_fold_onto_the_singular() -> None:
    assert words("Logins and SIGNUPS last week") == {"login", "signup"}


def test_the_context_holds_only_what_the_model_needs() -> None:
    context = ContextBuilder(example(), CONFIG).build("failed logins by region")
    assert context.definitions[0].name == "failed_logins"
    assert context.text.startswith(
        "metric: failed_logins (version 1)\n"
        "  description: Login attempts that failed.\n"
        "  unit: count\n"
        "  dimensions: region, method"
    )
    # Sources, metric names, time columns and plan internals stay out.
    for internal in ("app_db", "http_requests_total", "occurred_at", "aggregation"):
        assert internal not in context.text


def unsafe_definition(**changes: Any) -> MetricDefinition:
    fields = metric(source="app_db") | changes
    return MetricDefinition.model_validate(fields)


def test_sensitive_and_unknown_fields_never_reach_the_prompt() -> None:
    # Built directly, skipping the loader's checks, to test the last line
    # of defence.
    sneaky = unsafe_definition(
        name="users_by_plan",
        dimensions=["plan", "email", "no_such_column"],
        plan={
            "kind": "postgres",
            "source": "app_db",
            "table": "users",
            "aggregation": "count",
        },
    )
    leaky = unsafe_definition(name="emails", description="Users by email address.")
    builder = ContextBuilder(Catalog(definitions=(sneaky, leaky)), CONFIG)

    assert [d.name for d in builder.select("users by plan, emails")] == [
        "users_by_plan"
    ]
    text = builder.render([sneaky, leaky])
    assert "dimensions: plan" in text
    assert "email" not in text and "no_such_column" not in text


def test_no_example_context_mentions_a_sensitive_field() -> None:
    builder = ContextBuilder(example(), CONFIG)
    text = builder.render(example().definitions)
    assert not words(text) & SENSITIVE


def test_definitions_for_an_unconfigured_source_are_never_rendered() -> None:
    other: Config = CONFIG.model_copy(update={"sources": [CONFIG.sources[1]]})
    builder = ContextBuilder(Catalog(definitions=(unsafe_definition(),)), other)
    assert builder.render(builder.select("logins")) == ""


def test_single_letters_are_not_words() -> None:
    assert words("what's a p95?") == {"p95"}
