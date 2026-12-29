import io
import json
import logging
import textwrap
from pathlib import Path

import pytest

from metricist.config import ConfigError, PostgresSource, load_config
from metricist.telemetry.logging import build_handler

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "config.example.yaml"

DSN = "postgresql://ro:dsn-s3cr3t@localhost/app"
API_KEY = "sk-test-k3y-s3cr3t"
ENV = {"METRICIST_APP_DB_DSN": DSN, "METRICIST_LLM_API_KEY": API_KEY}

MINIMAL = """
version: 1
sources:
  - name: metrics
    kind: prometheus
    url: http://localhost:9090
    metrics:
      - name: http_requests_total
        labels: [service]
"""

POSTGRES = """
version: 1
sources:
  - name: app_db
    kind: postgres
    dsn: ${METRICIST_APP_DB_DSN}
    tables:
      - name: logins
        time_column: occurred_at
        columns: [occurred_at, user_id]
llm:
  provider: anthropic
  model: some-model
  api_key: ${METRICIST_LLM_API_KEY}
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(textwrap.dedent(text))
    return path


def error_for(tmp_path: Path, text: str, env: dict[str, str] = ENV) -> str:
    with pytest.raises(ConfigError) as info:
        load_config(write(tmp_path, text), env=env)
    return str(info.value)


def test_example_config_loads() -> None:
    config = load_config(EXAMPLE, env=ENV)
    assert [source.name for source in config.sources] == ["app_db", "metrics"]
    assert config.llm is not None and config.llm.provider == "anthropic"
    assert config.catalog.path == EXAMPLE.parent / "catalog.example.yaml"


def test_minimal_config_uses_policy_defaults(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, MINIMAL), env={})
    assert config.policy.max_rows == 10_000
    assert config.policy.max_time_range_days == 90
    assert config.llm is None


def test_bare_names_and_sensitive_markers(tmp_path: Path) -> None:
    text = POSTGRES.replace(
        "columns: [occurred_at, user_id]",
        "columns: [occurred_at, {name: email, sensitive: true}]",
    )
    source = load_config(write(tmp_path, text), env=ENV).sources[0]
    assert isinstance(source, PostgresSource)
    columns = source.tables[0].columns
    assert [(c.name, c.sensitive) for c in columns] == [
        ("occurred_at", False),
        ("email", True),
    ]


def test_resolves_secrets_from_the_environment(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, POSTGRES), env=ENV)
    source = config.sources[0]
    assert isinstance(source, PostgresSource)
    assert source.dsn.get_secret_value() == DSN
    assert config.llm is not None and config.llm.api_key is not None
    assert config.llm.api_key.get_secret_value() == API_KEY


def test_secrets_never_appear_in_repr_str_json_or_logs(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, POSTGRES), env=ENV)

    stream = io.StringIO()
    logger = logging.getLogger("metricist.test.config")
    logger.handlers = [build_handler(stream)]
    logger.propagate = False
    logger.warning("loaded %s", config, extra={"config": config.model_dump()})

    for rendered in (
        repr(config),
        str(config),
        config.model_dump_json(),
        json.dumps(config.model_dump(), default=str),
        stream.getvalue(),
    ):
        assert DSN not in rendered
        assert "dsn-s3cr3t" not in rendered
        assert API_KEY not in rendered


def test_rejects_a_literal_secret_without_echoing_it(tmp_path: Path) -> None:
    message = error_for(tmp_path, POSTGRES.replace("${METRICIST_APP_DB_DSN}", DSN))
    assert "sources[0].dsn: must be an environment variable reference" in message
    assert "dsn-s3cr3t" not in message


def test_names_a_missing_environment_variable(tmp_path: Path) -> None:
    message = error_for(tmp_path, POSTGRES, env={"METRICIST_LLM_API_KEY": API_KEY})
    assert "METRICIST_APP_DB_DSN is not set or empty" in message


def test_treats_an_empty_environment_variable_as_missing(tmp_path: Path) -> None:
    message = error_for(tmp_path, POSTGRES, env={**ENV, "METRICIST_APP_DB_DSN": ""})
    assert "METRICIST_APP_DB_DSN is not set or empty" in message


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (("version: 1", "version: 2"), "version: Input should be 1"),
        (("sources:", "sourcez:"), "sourcez: Extra inputs are not permitted"),
        (("kind: postgres", "kind: mysql"), "sources[0]: Input tag 'mysql'"),
        (
            ("time_column: occurred_at", "time_column: missing"),
            "sources[0].tables[0]: time_column must be one of the table's columns",
        ),
        (
            ("[occurred_at, user_id]", "[occurred_at, occurred_at]"),
            "duplicate column names: occurred_at",
        ),
        (
            ("name: logins", "name: 'logins; drop table users'"),
            "sources[0].tables[0].name: String should match pattern",
        ),
        (
            ("  model: some-model\n", ""),
            "llm: model required for provider anthropic",
        ),
    ],
)
def test_reports_invalid_settings_by_location(
    tmp_path: Path, change: tuple[str, str], expected: str
) -> None:
    old, new = change
    assert old in POSTGRES
    assert expected in error_for(tmp_path, POSTGRES.replace(old, new))


def test_rejects_duplicate_source_names(tmp_path: Path) -> None:
    text = MINIMAL + MINIMAL.split("sources:\n", 1)[1]
    assert "duplicate source names: metrics" in error_for(tmp_path, text)


def test_rejects_bad_metric_names_and_limits(tmp_path: Path) -> None:
    text = MINIMAL.replace("http_requests_total", "http-requests") + (
        "policy:\n  max_rows: 0\n"
    )
    message = error_for(tmp_path, text)
    assert "2 problem(s)" in message
    assert "sources[0].metrics[0].name: String should match pattern" in message
    assert "policy.max_rows: Input should be greater than 0" in message


def test_requires_at_least_one_source(tmp_path: Path) -> None:
    assert "sources: List should have at least 1 item" in error_for(
        tmp_path, "version: 1\nsources: []\n"
    )


def test_reports_yaml_syntax_errors_with_position(tmp_path: Path) -> None:
    message = error_for(tmp_path, "version: 1\nsources: [\n  - oops: [\n")
    assert "invalid YAML at line" in message


def test_rejects_a_non_mapping_document(tmp_path: Path) -> None:
    assert "expected a mapping" in error_for(tmp_path, "- just\n- a list\n")


def test_reports_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="file not found"):
        load_config(tmp_path / "nope.yaml", env={})
