"""A question in plain English to an answer: plan, run, write.

The planner turns the question into a plan, the query service runs it
through policy like any other plan, and the writer turns the evidence
into text and a chart. A question that doesn't become a plan comes back
with the planner's status and nothing runs.
"""

import time
from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel, Field

from metricist.app.query import QueryService
from metricist.catalog.loader import Catalog
from metricist.domain.audit import EntryPoint
from metricist.domain.catalog import DefinitionRef
from metricist.domain.dashboard import ChartSpec
from metricist.domain.evidence import Evidence
from metricist.domain.plan import QueryPlan
from metricist.domain.principal import Principal
from metricist.llm.base import Usage, total
from metricist.llm.planner import (
    MAX_QUESTION_CHARS,
    NeedsClarification,
    NeedsDefinition,
    Planned,
    Planner,
    PlanningFailed,
)
from metricist.llm.writer import AnswerWriter

AskStatus = Literal[
    "answered",
    "insufficient_data",
    "needs_clarification",
    "needs_definition",
    "unsupported",
]


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)


class TokenUsage(BaseModel):
    input_tokens: int
    output_tokens: int
    cost_usd: float | None


class AskResult(BaseModel):
    """The answer, and everything needed to check it."""

    question: str
    status: AskStatus
    # The answer, the planner's question back, or why it can't be answered.
    text: str
    # Terms no metric covers, for needs_definition.
    terms: list[str] = []
    chart: ChartSpec | None = None
    written_by: Literal["model", "code"] | None = None
    plan: QueryPlan | None = None
    definitions: list[DefinitionRef] = []
    source: str | None = None
    # The exact query that ran.
    query: str | None = None
    evidence: Evidence | None = None
    duration_ms: float
    usage: TokenUsage | None = None


class AskService:
    def __init__(
        self,
        planner: Planner,
        writer: AnswerWriter,
        queries: QueryService,
        catalog: Catalog,
        *,
        timer: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._planner = planner
        self._writer = writer
        self._queries = queries
        self._catalog = catalog
        self._timer = timer

    async def ask(
        self, question: str, principal: Principal, entry_point: EntryPoint
    ) -> AskResult:
        """Answer a question. Raises QueryRejected, QueryFailed, LLMError and
        PlanningFailed, which is audited."""
        started = self._timer()

        def elapsed() -> float:
            return (self._timer() - started) * 1000

        try:
            planned = await self._planner.plan(question)
        except PlanningFailed:
            await self._queries.reject(
                "planning failed: the model's answer was not a valid plan",
                principal,
                entry_point,
            )
            raise
        if not isinstance(planned, Planned):
            text = (
                planned.question
                if isinstance(planned, NeedsClarification)
                else f"No metric in the catalog covers: {', '.join(planned.terms)}"
                if isinstance(planned, NeedsDefinition)
                else planned.reason
            )
            return AskResult(
                question=question,
                status=_status(planned),
                text=text,
                terms=planned.terms if isinstance(planned, NeedsDefinition) else [],
                duration_ms=elapsed(),
                usage=_usage(planned.usage),
            )

        definition = self._catalog.get(planned.definition.name)
        if definition is None:
            # The planner only offers catalog metrics, so this is a wiring bug.
            raise RuntimeError(f"planned metric {planned.definition.name} not loaded")
        evidence = await self._queries.run(
            planned.plan, principal, entry_point, definitions=[planned.definition]
        )
        written = await self._writer.write(
            question, definition, planned.plan.time_range, evidence
        )
        spent = [planned.usage] + ([written.usage] if written.usage else [])
        return AskResult(
            question=question,
            status=written.answer.status,
            text=written.answer.text,
            chart=written.answer.chart,
            written_by=written.answer.written_by,
            plan=planned.plan,
            definitions=[planned.definition],
            source=evidence.source,
            query=evidence.query,
            evidence=evidence,
            duration_ms=elapsed(),
            usage=_usage(total(spent)),
        )


def _status(result: object) -> AskStatus:
    match result:
        case NeedsClarification():
            return "needs_clarification"
        case NeedsDefinition():
            return "needs_definition"
        case _:
            return "unsupported"


def _usage(usage: Usage | None) -> TokenUsage | None:
    if usage is None:
        return None
    return TokenUsage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cost_usd=usage.cost_usd,
    )
