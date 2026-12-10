"""Server configuration loaded from YAML."""

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    HttpUrl,
    PositiveFloat,
    PositiveInt,
    SecretStr,
    ValidationError,
    ValidationInfo,
    model_validator,
)


class ConfigError(Exception):
    """The config file is missing, unreadable or invalid."""


_ENV_REF = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")


def _resolve_secret(value: object, info: ValidationInfo) -> SecretStr:
    # Literal secrets are refused so a config file is always safe to commit.
    match = _ENV_REF.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError(
            "must be an environment variable reference such as ${MY_SECRET}, "
            "not a literal value"
        )
    context: Mapping[str, Any] = info.context or {}
    env: Mapping[str, str] = context.get("env", os.environ)
    name = match.group(1)
    if not env.get(name):
        raise ValueError(f"environment variable {name} is not set or empty")
    return SecretStr(env[name])


Secret = Annotated[SecretStr, BeforeValidator(_resolve_secret)]
Identifier = Annotated[str, Field(pattern=r"^[a-z_][a-z0-9_]*$", max_length=63)]
TableName = Annotated[
    str, Field(pattern=r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?$", max_length=127)
]
MetricName = Annotated[str, Field(pattern=r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")]
LabelName = Annotated[str, Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*$")]


def _require_unique(names: list[str], what: str) -> None:
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"duplicate {what}: {', '.join(duplicates)}")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _AllowlistedField(_Strict):
    sensitive: bool = False

    @model_validator(mode="before")
    @classmethod
    def _accept_bare_name(cls, value: Any) -> Any:
        return {"name": value} if isinstance(value, str) else value


class Column(_AllowlistedField):
    """A queryable column. Sensitive columns never reach the model."""

    name: Identifier


class Label(_AllowlistedField):
    """A queryable Prometheus label. Sensitive labels never reach the model."""

    name: LabelName


class Table(_Strict):
    """An allowlisted table and the columns that may be queried."""

    name: TableName
    time_column: Identifier | None = None
    columns: list[Column] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_columns(self) -> Self:
        names = [column.name for column in self.columns]
        _require_unique(names, "column names")
        if self.time_column is not None and self.time_column not in names:
            raise ValueError("time_column must be one of the table's columns")
        return self


class PostgresSource(_Strict):
    kind: Literal["postgres"]
    name: Identifier
    dsn: Secret
    tables: list[Table] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_tables(self) -> Self:
        _require_unique([table.name for table in self.tables], "table names")
        return self


class PrometheusMetric(_Strict):
    """An allowlisted metric and the labels that may be filtered or grouped."""

    name: MetricName
    labels: list[Label] = []

    @model_validator(mode="after")
    def _check_labels(self) -> Self:
        _require_unique([label.name for label in self.labels], "label names")
        return self


class PrometheusSource(_Strict):
    kind: Literal["prometheus"]
    name: Identifier
    url: HttpUrl
    metrics: list[PrometheusMetric] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_metrics(self) -> Self:
        _require_unique([metric.name for metric in self.metrics], "metric names")
        return self


Source = Annotated[PostgresSource | PrometheusSource, Field(discriminator="kind")]


class CatalogConfig(_Strict):
    path: Path | None = None


class PolicyConfig(_Strict):
    max_time_range_days: PositiveInt = 90
    max_rows: PositiveInt = 10_000
    max_series: PositiveInt = 500
    query_timeout_seconds: PositiveFloat = 30.0


class LlmConfig(_Strict):
    provider: Literal["anthropic", "openai", "fake"]
    model: str | None = None
    api_key: Secret | None = None
    timeout_seconds: PositiveFloat = 30.0

    @model_validator(mode="after")
    def _check_provider_settings(self) -> Self:
        if self.provider != "fake":
            missing = [
                key for key in ("model", "api_key") if getattr(self, key) is None
            ]
            if missing:
                raise ValueError(
                    f"{' and '.join(missing)} required for provider {self.provider}"
                )
        return self


class Config(_Strict):
    """The whole server config."""

    version: Literal[1]
    sources: list[Source] = Field(min_length=1)
    catalog: CatalogConfig = CatalogConfig()
    policy: PolicyConfig = PolicyConfig()
    llm: LlmConfig | None = None

    @model_validator(mode="after")
    def _check_sources(self) -> Self:
        _require_unique([source.name for source in self.sources], "source names")
        return self


def _location(loc: tuple[int | str, ...]) -> str:
    parts: list[str] = []
    for i, part in enumerate(loc):
        if isinstance(part, int):
            parts.append(f"[{part}]")
        elif i >= 2 and loc[i - 2] == "sources" and part in ("postgres", "prometheus"):
            continue  # union tag pydantic inserts after the list index
        else:
            parts.append(f".{part}" if parts else part)
    return "".join(parts) or "(top level)"


def _format_errors(path: Path, error: ValidationError) -> str:
    # Built from loc and msg only; ValidationError's own text includes the
    # offending input, which may be a secret.
    lines = [f"{path}: {error.error_count()} problem(s):"]
    for item in error.errors(include_input=False, include_url=False):
        message = item["msg"].removeprefix("Value error, ")
        lines.append(f"  {_location(item['loc'])}: {message}")
    return "\n".join(lines)


def load_config(path: Path, env: Mapping[str, str] | None = None) -> Config:
    """Read, validate and resolve a config file. Raises ConfigError."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"{path}: file not found") from None
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read file ({exc.strerror})") from None

    try:
        raw = yaml.safe_load(text)
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark
        where = f"line {mark.line + 1}, column {mark.column + 1}" if mark else "?"
        raise ConfigError(f"{path}: invalid YAML at {where}: {exc.problem}") from None
    except yaml.YAMLError:
        raise ConfigError(f"{path}: invalid YAML") from None

    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: expected a mapping of settings at the top level")

    try:
        config = Config.model_validate(
            raw, context={"env": os.environ if env is None else env}
        )
    except ValidationError as exc:
        raise ConfigError(_format_errors(path, exc)) from None

    catalog_path = config.catalog.path
    if catalog_path is not None and not catalog_path.is_absolute():
        catalog = config.catalog.model_copy(
            update={"path": (path.parent / catalog_path).resolve()}
        )
        config = config.model_copy(update={"catalog": catalog})
    return config
