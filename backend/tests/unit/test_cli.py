import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
from test_policy import CONFIG, sql
from test_query_service import Spy
from typer.testing import CliRunner

import metricist
from metricist.app import runtime
from metricist.cli import main
from metricist.config import Config, load_config
from metricist.connectors.base import Connector
from metricist.store.audit import AuditLog
from metricist.store.db import create_engine, store_url

runner = CliRunner()


def test_version_prints_the_package_version() -> None:
    result = runner.invoke(main.app, ["version"])
    assert result.exit_code == 0
    assert result.output.strip() == metricist.__version__


def test_serve_runs_the_app_factory_on_localhost_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    levels: list[str] = []

    def fake_run(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr(main.uvicorn, "run", fake_run)
    monkeypatch.setattr(main, "configure_logging", levels.append)

    result = runner.invoke(main.app, ["serve"])

    assert result.exit_code == 0
    args, kwargs = calls[0]
    assert args == ("metricist.api.app:create_app",)
    assert kwargs["factory"] is True
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 8000
    assert kwargs["log_config"] is None
    assert levels == ["INFO"]


def test_check_config_summarizes_a_valid_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("METRICIST_DSN", "postgresql://ro:pw@localhost/app")
    path = tmp_path / "config.yaml"
    path.write_text(
        "version: 1\n"
        "sources:\n"
        "  - {name: app_db, kind: postgres, dsn: '${METRICIST_DSN}',\n"
        "     tables: [{name: logins, columns: [user_id]}]}\n"
    )
    result = runner.invoke(main.app, ["check-config", str(path)])
    assert result.exit_code == 0
    assert "source app_db (postgres)" in result.stdout
    assert "llm: not configured" in result.stdout


def test_check_config_prints_errors_and_exits_nonzero(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("version: 2\nsources: []\n")
    result = runner.invoke(main.app, ["check-config", str(path)])
    assert result.exit_code == 1
    assert "version: Input should be 1" in result.stderr
    assert result.stdout == ""


def test_serve_rejects_an_unknown_log_level() -> None:
    result = runner.invoke(main.app, ["serve", "--log-level", "loud"])
    assert result.exit_code != 0


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(
        "version: 1\n"
        "sources:\n"
        "  - {name: metrics, kind: prometheus, url: 'http://localhost:9090',"
        " metrics: [{name: up}]}\n"
        "store: {path: app.db}\n"
    )
    return path


def cli(*args: str) -> Any:
    return runner.invoke(main.app, list(args))


def test_keys_need_a_migrated_database(config: Path) -> None:
    result = cli("keys", "list", "-c", str(config))
    assert result.exit_code == 1
    assert "metricist db upgrade" in result.output


def test_keys_are_created_listed_and_revoked(config: Path) -> None:
    assert cli("db", "upgrade", "-c", str(config)).exit_code == 0
    assert (config.parent / "app.db").exists()

    created = cli(
        "keys",
        "create",
        "-c",
        str(config),
        "--name",
        "ci bot",
        "--principal",
        "bot1",
        "--kind",
        "agent",
        "--on-behalf-of",
        "alice",
    )
    assert created.exit_code == 0, created.output
    secret = created.output.strip().splitlines()[-1]
    assert secret.startswith("mtr_")

    listed = cli("keys", "list", "-c", str(config))
    assert "agent bot1 for alice  active" in listed.output
    assert secret not in listed.output

    key_id = listed.output.split()[0]
    assert cli("keys", "revoke", "-c", str(config), key_id).exit_code == 0
    assert "revoked" in cli("keys", "list", "-c", str(config)).output
    again = cli("keys", "revoke", "-c", str(config), key_id)
    assert again.exit_code == 1 and "no active key" in again.output


def test_an_agent_key_needs_a_human(config: Path) -> None:
    cli("db", "upgrade", "-c", str(config))
    result = cli(
        "keys",
        "create",
        "-c",
        str(config),
        "--name",
        "bot",
        "--principal",
        "bot1",
        "--kind",
        "agent",
    )
    assert result.exit_code == 1
    assert "needs on_behalf_of" in result.output
    assert cli("keys", "list", "-c", str(config)).output.strip() == "no keys"


def test_the_config_path_can_come_from_the_environment(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("METRICIST_CONFIG", str(config))
    assert cli("db", "upgrade").exit_code == 0


@pytest.fixture
def query_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    def fake_sources(config: Config) -> dict[str, Connector]:
        return {"app": Spy()}

    # Fake sources: unit tests never touch the network.
    monkeypatch.setattr(runtime, "connectors_from", fake_sources)
    path = tmp_path / "config.yaml"
    path.write_text(
        "version: 1\n"
        "sources:\n"
        "  - name: app\n"
        "    kind: postgres\n"
        "    dsn: ${DSN}\n"
        "    tables:\n"
        "      - {name: logins, time_column: occurred_at,"
        " columns: [occurred_at, region, {name: user_id, sensitive: true}]}\n"
        "store: {path: app.db}\n"
    )
    monkeypatch.setenv("DSN", "postgresql://u:changeme-local-only@h/app")
    assert CONFIG.sources[0].name == "app"
    assert cli("db", "upgrade", "-c", str(path)).exit_code == 0
    created = cli(
        "keys", "create", "-c", str(path), "--name", "me", "--principal", "alice"
    )
    monkeypatch.setenv("METRICIST_API_KEY", created.output.strip().splitlines()[-1])
    return path


def write_plan(tmp_path: Path, **changes: Any) -> Path:
    path = tmp_path / "plan.json"
    path.write_text(sql(**changes).model_dump_json())
    return path


def audit(config: Path) -> list[Any]:
    async def read() -> list[Any]:
        engine = create_engine(store_url(load_config(config).store))
        try:
            return await AuditLog(engine).recent()
        finally:
            await engine.dispose()

    return asyncio.run(read())


def test_query_prints_evidence_as_json(query_config: Path, tmp_path: Path) -> None:
    plan = write_plan(tmp_path, group_by=["region"])
    result = cli("query", "-c", str(query_config), "--plan", str(plan))
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["source"] == "app"
    (record,) = audit(query_config)
    assert record.status == "ok" and record.entry_point == "cli"
    assert record.principal.id == "alice"


def test_query_needs_an_api_key(
    query_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = write_plan(tmp_path)
    monkeypatch.delenv("METRICIST_API_KEY")
    missing = cli("query", "-c", str(query_config), "--plan", str(plan))
    assert missing.exit_code == 1 and "set METRICIST_API_KEY" in missing.output
    monkeypatch.setenv("METRICIST_API_KEY", "mtr_nope_nope")
    wrong = cli("query", "-c", str(query_config), "--plan", str(plan))
    assert wrong.exit_code == 1 and "not a valid API key" in wrong.output
    assert audit(query_config) == []


def test_query_reports_policy_rejections(query_config: Path, tmp_path: Path) -> None:
    plan = write_plan(tmp_path, group_by=["user_id"])
    result = cli("query", "-c", str(query_config), "--plan", str(plan))
    assert result.exit_code == 1
    assert "rejected: logins.user_id is sensitive" in result.output
    assert [r.status for r in audit(query_config)] == ["rejected"]


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ('{"kind": "postgres"}', "invalid plan: "),
        ("{not json", "not readable JSON"),
    ],
)
def test_query_reports_bad_plan_files(
    query_config: Path, tmp_path: Path, content: str, message: str
) -> None:
    plan = tmp_path / "plan.json"
    plan.write_text(content)
    result = cli("query", "-c", str(query_config), "--plan", str(plan))
    assert result.exit_code == 1 and message in result.output


def test_serve_with_a_config_runs_the_configured_app(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_run(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr(main.uvicorn, "run", fake_run)
    levels: list[str] = []
    monkeypatch.setattr(main, "configure_logging", levels.append)
    monkeypatch.delenv("METRICIST_CONFIG", raising=False)

    result = runner.invoke(main.app, ["serve", "-c", str(config)])

    assert result.exit_code == 0, result.output
    ((args, kwargs),) = calls
    assert args == ("metricist.api.app:create_configured_app",)
    assert kwargs["factory"] is True
    assert os.environ["METRICIST_CONFIG"] == str(config.resolve())


def test_serve_refuses_a_broken_config_before_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []

    def fake_run(*args: Any, **kwargs: Any) -> None:
        calls.append(args)

    monkeypatch.setattr(main.uvicorn, "run", fake_run)
    levels: list[str] = []
    monkeypatch.setattr(main, "configure_logging", levels.append)
    broken = tmp_path / "broken.yaml"
    broken.write_text("version: 2\n")
    result = runner.invoke(main.app, ["serve", "-c", str(broken)])
    assert result.exit_code == 1 and calls == []


def test_check_config_reports_catalog_problems(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(
        "version: 1\nmetrics:\n  - name: up\n    version: 1\n    description: d\n"
        "    unit: count\n    plan: {kind: prometheus, source: metrics,"
        " metric: up, function: value}\n"
        "  - name: nope\n    version: 1\n    description: d\n    unit: count\n"
        "    plan: {kind: prometheus, source: metrics, metric: down, function: value}\n"
    )
    path = tmp_path / "config.yaml"
    path.write_text(
        "version: 1\n"
        "sources:\n"
        "  - {name: metrics, kind: prometheus, url: 'http://localhost:9090',"
        " metrics: [{name: up}]}\n"
        "catalog: {path: catalog.yaml}\n"
    )
    result = runner.invoke(main.app, ["check-config", str(path)])
    assert result.exit_code == 1
    assert "metrics[1] (nope): 'down' is not allowlisted" in result.output
    catalog.write_text(catalog.read_text().split("  - name: nope")[0])
    ok = runner.invoke(main.app, ["check-config", str(path)])
    assert ok.exit_code == 0 and "catalog: 1 metrics" in ok.output
