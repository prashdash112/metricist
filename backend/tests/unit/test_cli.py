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


def test_serve_rejects_an_unknown_log_level() -> None:
    result = runner.invoke(main.app, ["serve", "--log-level", "loud"])
    assert result.exit_code != 0
