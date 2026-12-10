"""The domain layer may import only the standard library, Pydantic and itself."""

import ast
import sys
from pathlib import Path

import metricist.domain

DOMAIN = Path(metricist.domain.__file__).parent
ALLOWED = set(sys.stdlib_module_names) | {"pydantic"}


def imported_modules(path: Path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path.name}: use absolute imports"
            modules.add(node.module or "")
    return modules


def is_allowed(module: str) -> bool:
    if module == "metricist.domain" or module.startswith("metricist.domain."):
        return True
    return module.split(".")[0] in ALLOWED


def test_domain_modules_import_no_io_libraries() -> None:
    files = sorted(DOMAIN.glob("*.py"))
    assert len(files) > 1
    violations = [
        f"{path.name}: {module}"
        for path in files
        for module in sorted(imported_modules(path))
        if not is_allowed(module)
    ]
    assert violations == []


def test_the_check_catches_forbidden_imports(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text(
        "import httpx\nfrom sqlalchemy import select\nimport metricist.config\n"
    )
    assert sorted(m for m in imported_modules(bad) if not is_allowed(m)) == [
        "httpx",
        "metricist.config",
        "sqlalchemy",
    ]
