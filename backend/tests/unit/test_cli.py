from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import metricist
from metricist.cli import main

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
