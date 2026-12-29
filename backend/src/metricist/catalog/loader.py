"""Load metric definitions from YAML and check each one against config.

A definition is refused, with the reason, if its plan or any dimension
isn't allowed by policy, if a dimension is sensitive, or if its text
names a sensitive field. So everything in a loaded catalog is safe to put
in front of the model.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import yaml
from pydantic import ValidationError

from metricist.config import Config
from metricist.domain.catalog import MetricDefinition
from metricist.domain.plan import QueryPlan
from metricist.domain.principal import Principal
from metricist.domain.time_range import TimeRange
from metricist.policy import Policy, PolicyViolation
from metricist.policy.engine import allowlist

_CHECKER = Principal(id="catalog-check", kind="human")


class CatalogError(Exception):
    """The catalog file is missing, unreadable or has invalid definitions."""


@dataclass(frozen=True)
class Catalog:
    definitions: tuple[MetricDefinition, ...]

    def get(self, name: str) -> MetricDefinition | None:
        return next((d for d in self.definitions if d.name == name), None)


def sensitive_fields(config: Config) -> dict[str, set[str]]:
    """Sensitive column and label names, by source."""
    return {
        source.name: {
            field.name
            for entity in allowlist(source).entities
            for field in entity.fields
            if field.sensitive
        }
        for source in config.sources
    }


def mentions(text: str, names: set[str]) -> list[str]:
    words = set(re.findall(r"[a-z0-9_]+", text.lower()))
    return sorted(name for name in names if name.lower() in words)


def load_catalog(path: Path, config: Config) -> Catalog:
    """Read and check a catalog file. Raises CatalogError with every problem."""
    try:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CatalogError(f"{path}: file not found") from None
    except OSError as error:
        raise CatalogError(f"{path}: can't read file ({error.strerror})") from None
    except yaml.YAMLError:
        raise CatalogError(f"{path}: invalid YAML") from None
    document = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
    if document.get("version") != 1:
        raise CatalogError(f"{path}: expected `version: 1` and a `metrics` list")
    items: Any = document.get("metrics")
    if not isinstance(items, list) or not items:
        raise CatalogError(f"{path}: `metrics` must be a non-empty list")

    policy = Policy(config)
    sensitive = sensitive_fields(config)
    problems: list[str] = []
    definitions: list[MetricDefinition] = []
    for index, item in enumerate(cast(list[Any], items)):
        where = f"metrics[{index}]"
        definition = _parse(item, where, problems)
        if definition is None:
            continue
        where = f"{where} ({definition.name})"
        before = len(problems)
        _check(
            definition, where, policy, sensitive.get(definition.source, set()), problems
        )
        if len(problems) == before:
            definitions.append(definition)

    names = [d.name for d in definitions]
    for name in sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"metric {name!r} is defined more than once")
    if problems:
        raise CatalogError(
            f"{path}: {len(problems)} problem(s):\n  " + "\n  ".join(problems)
        )
    return Catalog(definitions=tuple(definitions))


def _parse(item: Any, where: str, problems: list[str]) -> MetricDefinition | None:
    if not isinstance(item, dict):
        problems.append(f"{where}: expected a mapping")
        return None
    fields = dict(cast(dict[str, Any], item))
    plan = fields.get("plan")
    # The source is written once, in the plan.
    if "source" not in fields and isinstance(plan, dict) and "source" in plan:
        fields["source"] = plan["source"]
    try:
        return MetricDefinition.model_validate(fields)
    except ValidationError as error:
        for e in error.errors(include_input=False, include_url=False):
            location = ".".join(str(p) for p in e["loc"])
            message = e["msg"].removeprefix("Value error, ")
            problems.append(
                f"{where}.{location}: {message}" if location else f"{where}: {message}"
            )
        return None


def _check(
    definition: MetricDefinition,
    where: str,
    policy: Policy,
    sensitive: set[str],
    problems: list[str],
) -> None:
    end = datetime.now(UTC)
    window = TimeRange(start=end - timedelta(days=1), end=end)
    plans: list[QueryPlan] = [_plan(definition, window, [])]
    plans += [_plan(definition, window, [d]) for d in definition.dimensions]
    for plan in plans:
        try:
            policy.validate(plan, _CHECKER)
        except PolicyViolation as violation:
            problems.append(f"{where}: {violation.reason}")
            return
    text = " ".join([definition.name, definition.description, *definition.synonyms])
    named = mentions(text, sensitive)
    if named:
        problems.append(f"{where}: the text names sensitive fields: {', '.join(named)}")


def _plan(
    definition: MetricDefinition, window: TimeRange, group_by: list[str]
) -> QueryPlan:
    return definition.plan.plan(time_range=window, group_by=group_by)
