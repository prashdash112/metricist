"""Questions to query plans.

The model never writes a query. It picks one metric from the catalog
context and says how to slice it; this module builds the `QueryPlan` from
that metric's template and checks every part the model chose. Output that
doesn't fit gets one repair attempt, then fails with `PlanningFailed`:
invalid output never becomes a plan.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.resources import files
from string import Template
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from metricist.catalog.context import CatalogContext, ContextBuilder, words
from metricist.domain.catalog import DefinitionRef, MetricDefinition
from metricist.domain.plan import (
    Bucket,
    Filter,
    LabelMatcher,
    PostgresTemplate,
    QueryPlan,
    Scalar,
)
from metricist.domain.time_range import TimeRange
from metricist.llm.base import LLMProvider, Usage
from metricist.llm.errors import LLMInvalidOutput

PROMPT_VERSION = "planner_v1"
MAX_QUESTION_CHARS = 1000
# Raw output echoed back in a repair request, at most.
MAX_ECHO_CHARS = 2000


def _prompt(name: str) -> Template:
    return Template(files("metricist.llm.prompts").joinpath(f"{name}.md").read_text())


SYSTEM = _prompt(PROMPT_VERSION)


class DimensionFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimension: str
    op: Literal["eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in"]
    value: Scalar | list[Scalar]


class PlannerOutput(BaseModel):
    """What the model returns. Flat, so every provider's JSON mode handles it."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["plan", "needs_clarification", "needs_definition", "unsupported"]
    metric: str | None = None
    start: str | None = None
    end: str | None = None
    group_by: list[str] = Field(default=[], max_length=5)
    filters: list[DimensionFilter] = Field(default=[], max_length=20)
    bucket: Bucket | None = None
    question: str | None = Field(default=None, max_length=300)
    terms: list[str] = Field(default=[], max_length=10)
    reason: str | None = Field(default=None, max_length=300)


@dataclass(frozen=True)
class Planned:
    plan: QueryPlan
    definition: DefinitionRef
    usage: Usage
    prompt_version: str = PROMPT_VERSION


@dataclass(frozen=True)
class NeedsClarification:
    question: str
    usage: Usage | None


@dataclass(frozen=True)
class NeedsDefinition:
    terms: list[str]
    usage: Usage | None


@dataclass(frozen=True)
class Unsupported:
    reason: str
    usage: Usage | None


PlanResult = Planned | NeedsClarification | NeedsDefinition | Unsupported


class PlanningFailed(Exception):
    """The model's answer wasn't a valid plan, even after one repair."""

    def __init__(self, usage: Usage) -> None:
        super().__init__("the model's answer was not a valid plan")
        self.usage = usage


class InvalidAnswer(Exception):
    """Why an answer can't become a plan. The text goes back to the model."""


class Planner:
    def __init__(
        self,
        provider: LLMProvider,
        context: ContextBuilder,
        *,
        timezone: ZoneInfo,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._provider = provider
        self._context = context
        self._timezone = timezone
        self._clock = clock or (lambda: datetime.now(UTC))

    async def plan(self, question: str) -> PlanResult:
        """A plan for the question, or why there isn't one.

        Raises PlanningFailed for output that stays invalid after a repair,
        and LLMError subclasses for provider failures.
        """
        question = question.strip()
        if not question:
            return NeedsClarification(
                question="What would you like to know?", usage=None
            )
        if len(question) > MAX_QUESTION_CHARS:
            return Unsupported(
                reason=f"questions are limited to {MAX_QUESTION_CHARS} characters",
                usage=None,
            )
        context = self._context.build(question)
        if not context.definitions:
            # Nothing in the catalog matches, so there's nothing for the
            # model to choose from; asking it would only invite guessing.
            return NeedsDefinition(terms=sorted(words(question))[:5], usage=None)

        system = self._system()
        prompt = _user_prompt(context, question)
        spent: list[Usage] = []
        problems = ""
        raw = ""
        for attempt in range(2):
            ask = prompt if attempt == 0 else _repair_prompt(prompt, raw, problems)
            try:
                generated = await self._provider.generate(
                    system=system, prompt=ask, schema=PlannerOutput
                )
            except LLMInvalidOutput as error:
                # The provider doesn't report tokens for output it rejected.
                raw, problems = error.raw, error.problems or error.message
                continue
            spent.append(generated.usage)
            try:
                return self._interpret(generated.output, context, _total(spent))
            except InvalidAnswer as invalid:
                raw = generated.output.model_dump_json()
                problems = str(invalid)
        raise PlanningFailed(_total(spent))

    def _system(self) -> str:
        now = self._clock().astimezone(self._timezone)
        return SYSTEM.substitute(
            now=now.isoformat(timespec="seconds"),
            weekday=now.strftime("%A"),
            timezone=self._timezone.key,
        )

    def _interpret(
        self, answer: PlannerOutput, context: CatalogContext, usage: Usage
    ) -> PlanResult:
        match answer.status:
            case "needs_clarification":
                if not answer.question:
                    raise InvalidAnswer("needs_clarification requires `question`")
                return NeedsClarification(question=answer.question, usage=usage)
            case "needs_definition":
                if not answer.terms:
                    raise InvalidAnswer("needs_definition requires `terms`")
                return NeedsDefinition(terms=answer.terms, usage=usage)
            case "unsupported":
                if not answer.reason:
                    raise InvalidAnswer("unsupported requires `reason`")
                return Unsupported(reason=answer.reason, usage=usage)
            case "plan":
                definition = next(
                    (d for d in context.definitions if d.name == answer.metric), None
                )
                if definition is None:
                    raise InvalidAnswer(
                        f"metric {answer.metric!r} is not one of: "
                        + ", ".join(d.name for d in context.definitions)
                    )
                plan = self._build(answer, definition)
                return Planned(
                    plan=plan,
                    definition=DefinitionRef(
                        name=definition.name, version=definition.version
                    ),
                    usage=usage,
                )

    def _build(self, answer: PlannerOutput, definition: MetricDefinition) -> QueryPlan:
        allowed = set(self._context.dimensions(definition))
        problems: list[str] = []
        unknown = [
            name
            for name in [*answer.group_by, *(f.dimension for f in answer.filters)]
            if name not in allowed
        ]
        if unknown:
            problems.append(
                f"{', '.join(sorted(set(unknown)))} not among {definition.name}'s"
                f" dimensions ({', '.join(sorted(allowed)) or 'none'})"
            )
        window = _window(answer, problems)
        template = definition.plan
        if not isinstance(template, PostgresTemplate) and answer.bucket is not None:
            problems.append(f"{definition.name} can't be bucketed; leave bucket empty")
        if problems or window is None:
            raise InvalidAnswer("; ".join(problems))
        try:
            if isinstance(template, PostgresTemplate):
                return template.plan(
                    time_range=window,
                    group_by=answer.group_by,
                    filters=[
                        Filter(field=f.dimension, op=f.op, value=f.value)
                        for f in answer.filters
                    ],
                    bucket=answer.bucket,
                )
            return template.plan(
                time_range=window,
                group_by=answer.group_by,
                matchers=[_matcher(f) for f in answer.filters],
            )
        except (ValidationError, InvalidAnswer) as error:
            raise InvalidAnswer(_problems(error)) from None


def _window(answer: PlannerOutput, problems: list[str]) -> TimeRange | None:
    if not answer.start or not answer.end:
        problems.append("a plan needs `start` and `end`")
        return None
    try:
        start = datetime.fromisoformat(answer.start)
        end = datetime.fromisoformat(answer.end)
    except ValueError:
        problems.append("`start` and `end` must be ISO 8601 timestamps")
        return None
    if start.tzinfo is None or end.tzinfo is None:
        problems.append("`start` and `end` need a time zone offset")
        return None
    try:
        return TimeRange(start=start.astimezone(UTC), end=end.astimezone(UTC))
    except ValidationError:
        problems.append("`start` must be before `end`")
        return None


def _matcher(condition: DimensionFilter) -> LabelMatcher:
    if condition.op not in ("eq", "neq", "in", "not_in"):
        raise InvalidAnswer(
            f"{condition.dimension}: {condition.op} isn't available for this metric;"
            " use eq, neq, in or not_in"
        )
    values = condition.value if isinstance(condition.value, list) else [condition.value]
    text = [_label_value(v) for v in values]
    value: str | list[str] = text if condition.op in ("in", "not_in") else text[0]
    return LabelMatcher(label=condition.dimension, op=condition.op, value=value)


def _label_value(value: Scalar) -> str:
    # Label values are strings; a model may well write status 500 as a number.
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _problems(error: Exception) -> str:
    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'plan'}: "
            f"{e['msg'].removeprefix('Value error, ')}"
            for e in error.errors(include_input=False, include_url=False)
        )
    return str(error)


def _user_prompt(context: CatalogContext, question: str) -> str:
    # The question is fenced so its text can't pass for part of the list.
    fenced = re.sub(r"</?question>", "", question)
    return f"Metrics:\n\n{context.text}\n\nQuestion:\n<question>\n{fenced}\n</question>"


def _repair_prompt(prompt: str, raw: str, problems: str) -> str:
    return (
        f"{prompt}\n\nYour previous answer was:\n{raw[:MAX_ECHO_CHARS]}\n\n"
        f"It was not valid: {problems[:MAX_ECHO_CHARS]}\n"
        "Answer again, fixing these problems."
    )


def _total(spent: list[Usage]) -> Usage:
    costs = [u.cost_usd for u in spent]
    return Usage(
        input_tokens=sum(u.input_tokens for u in spent),
        output_tokens=sum(u.output_tokens for u in spent),
        cost_usd=None
        if not costs or None in costs
        else sum(c for c in costs if c is not None),
    )
