"""A provider that answers from fixtures, for tests and demo mode.

A fixture file is a JSON list. Each entry has `match`, a piece of text to
look for in the prompt ("*" matches anything), and one of: `output`, a JSON
value returned as the answer; `raw`, text returned as is (to test invalid
output); or `error`, an LLM error code to raise. An optional `format`
limits the entry to one kind of request, such as `PlannerOutput` or
`AnswerOutput`. The first match wins.
"""

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, model_validator

from metricist.llm.base import Completion, LLMProvider
from metricist.llm.errors import (
    LLMAuthError,
    LLMError,
    LLMInvalidOutput,
    LLMRateLimited,
    LLMRejected,
    LLMTimeout,
    LLMUnavailable,
)

NAME = "fake"
MODEL = "fake-fixtures"

ERRORS: dict[str, type[LLMError]] = {
    "timeout": LLMTimeout,
    "unavailable": LLMUnavailable,
    "rate_limited": LLMRateLimited,
    "auth": LLMAuthError,
    "rejected": LLMRejected,
    "invalid_output": LLMInvalidOutput,
}


class Fixture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    match: str
    format: str | None = None
    output: JsonValue = None
    raw: str | None = None
    error: (
        Literal[
            "timeout",
            "unavailable",
            "rate_limited",
            "auth",
            "rejected",
            "invalid_output",
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def _one_answer(self) -> Fixture:
        given = [
            name
            for name, value in (
                ("output", self.output),
                ("raw", self.raw),
                ("error", self.error),
            )
            if value is not None
        ]
        if len(given) != 1:
            raise ValueError("a fixture needs exactly one of output, raw or error")
        return self


class FakeProvider(LLMProvider):
    def __init__(self, fixtures: list[Fixture]) -> None:
        super().__init__()
        self._fixtures = fixtures
        # What was asked, for tests to inspect.
        self.prompts: list[str] = []

    @classmethod
    def from_file(cls, path: Path) -> FakeProvider:
        """Load fixtures; ValueError with a readable reason if the file is bad."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError(f"{path}: can't read fixtures ({error})") from None
        return cls(TypeAdapter(list[Fixture]).validate_python(data))

    @property
    def name(self) -> str:
        return NAME

    async def complete(
        self, *, system: str, prompt: str, schema: dict[str, Any], schema_name: str
    ) -> Completion:
        self.prompts.append(prompt)
        fixture = next(
            (
                f
                for f in self._fixtures
                if (f.match == "*" or f.match in prompt)
                and f.format in (None, schema_name)
            ),
            None,
        )
        if fixture is None:
            raise LLMRejected(NAME, "no fixture matches the prompt")
        if fixture.error is not None:
            raise ERRORS[fixture.error](NAME, f"fixture error: {fixture.error}")
        text = fixture.raw if fixture.raw is not None else json.dumps(fixture.output)
        # Deterministic stand-ins for token counts: about four characters each.
        return Completion(
            text=text,
            model=MODEL,
            input_tokens=(len(system) + len(prompt)) // 4,
            output_tokens=len(text) // 4,
        )
