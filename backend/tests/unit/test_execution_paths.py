"""Entry points reach connectors only through the query service.

Only the connectors themselves, policy (for the allowlist check) and the
use cases in `app/` may import connector code. The API, CLI and MCP layers
therefore can't run a plan except through `app.query.QueryService`, which
calls policy first and audits every attempt.
"""

from pathlib import Path

from test_domain_imports import imported_modules

import metricist

PACKAGE = Path(metricist.__file__).parent
ALLOWED = {"connectors", "policy", "app"}


def violations(package: Path) -> list[str]:
    return [
        f"{path.relative_to(package)}: {module}"
        for path in sorted(package.rglob("*.py"))
        if path.relative_to(package).parts[0] not in ALLOWED
        for module in sorted(imported_modules(path))
        if module.startswith("metricist.connectors")
    ]


def test_only_policy_and_use_cases_import_connectors() -> None:
    assert violations(PACKAGE) == []


def test_the_check_catches_an_entry_point_importing_a_connector(
    tmp_path: Path,
) -> None:
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "routes.py").write_text(
        "from metricist.connectors.postgres import PostgresConnector\n"
    )
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "query.py").write_text("import metricist.connectors.base\n")
    assert violations(tmp_path) == ["api/routes.py: metricist.connectors.postgres"]
