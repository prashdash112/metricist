"""Evidence to a short written answer, with every number checked.

The writer sees the question and a text summary of the evidence, nothing
else. Its answer passes only if every number in it comes from what it was
shown; otherwise it gets one repair request. If that fails too, or the
model can't be reached, the answer is built from the evidence in code.
Empty evidence never reaches the model: it says there is no data, never
that all is well.
"""

import logging
import re
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from metricist.answers import numbers
from metricist.answers.charts import chart_for
from metricist.answers.summary import summarize, window
from metricist.domain.answer import Answer
from metricist.domain.catalog import MetricDefinition
from metricist.domain.evidence import Evidence
from metricist.domain.time_range import TimeRange
from metricist.llm import prompts
from metricist.llm.base import LLMProvider, Usage, total
from metricist.llm.errors import LLMError, LLMInvalidOutput

logger = logging.getLogger(__name__)

PROMPT_VERSION = "answer_v1"
SYSTEM = prompts.load(PROMPT_VERSION)


class AnswerOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=1500)


@dataclass(frozen=True)
class Written:
    answer: Answer
    usage: Usage | None
    prompt_version: str = PROMPT_VERSION


class AnswerWriter:
    def __init__(self, provider: LLMProvider, *, timezone: ZoneInfo) -> None:
        self._provider = provider
        self._timezone = timezone

    async def write(
        self,
        question: str,
        definition: MetricDefinition,
        time_range: TimeRange,
        evidence: Evidence,
    ) -> Written:
        """An answer for the evidence. Never raises for model failures."""
        chart = chart_for(evidence, title=definition.name, unit=definition.unit)
        if chart is None:
            return Written(
                answer=Answer(
                    status="insufficient_data",
                    text=(
                        f"Insufficient data: {definition.name} has no values for"
                        f" {window(time_range, self._timezone)}. That doesn't mean"
                        " nothing happened, only that the source returned no data"
                        " for this range."
                    ),
                    chart=None,
                    written_by="code",
                ),
                usage=None,
            )

        lines = summarize(evidence, definition, time_range, self._timezone)
        prompt = _prompt_for(question, lines)
        allowed = numbers.shown(
            [*lines, question],
            [p.value for s in evidence.series for p in s.points if p.value is not None],
        )
        spent: list[Usage] = []
        ask = prompt
        try:
            for _ in range(2):
                try:
                    generated = await self._provider.generate(
                        system=SYSTEM, prompt=ask, schema=AnswerOutput
                    )
                except LLMInvalidOutput as error:
                    ask = _repair(prompt, error.problems or error.message)
                    continue
                spent.append(generated.usage)
                text = generated.output.text.strip()
                bad = numbers.unsupported(text, allowed)
                if not bad:
                    return Written(
                        answer=Answer(
                            status="answered",
                            text=text,
                            chart=chart,
                            written_by="model",
                        ),
                        usage=total(spent),
                    )
                logger.info(
                    "answer failed the numeric check", extra={"count": len(bad)}
                )
                ask = _repair(
                    prompt,
                    f"these numbers are not in the evidence: {', '.join(bad)}."
                    " Use only numbers from the evidence.",
                )
        except LLMError as error:
            logger.warning("answer writer unavailable", extra={"code": error.code})
        return Written(
            answer=Answer(
                status="answered",
                text="\n".join(lines),
                chart=chart,
                written_by="code",
            ),
            usage=total(spent) if spent else None,
        )


def _prompt_for(question: str, lines: list[str]) -> str:
    # Both parts are fenced so neither can pass for the other or for rules.
    fenced = re.sub(r"</?(question|evidence)>", "", question)
    evidence = re.sub(r"</?(question|evidence)>", "", "\n".join(lines))
    return (
        f"Question:\n<question>\n{fenced}\n</question>\n\n"
        f"Evidence:\n<evidence>\n{evidence}\n</evidence>"
    )


def _repair(prompt: str, problems: str) -> str:
    return f"{prompt}\n\nYour previous answer was not valid: {problems[:2000]}"
