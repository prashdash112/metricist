"""The provider interface: a system prompt and a prompt in, a validated model out.

Providers only send text and return text with token counts. Validating
the output against the caller's Pydantic schema happens here, the same way
for every provider, so invalid output is always the same typed error.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from metricist.llm.errors import LLMInvalidOutput

# Room for a full answer without streaming; plans are a few hundred tokens.
MAX_OUTPUT_TOKENS = 16_000
# The SDKs retry connection errors, 408, 409, 429 and 5xx this many times
# with backoff, and nothing else.
MAX_RETRIES = 2


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int
    # Only when prices are configured; vendor prices change too often to
    # ship a table.
    cost_usd: float | None = None


def total(spent: list[Usage]) -> Usage:
    """Usage summed over several calls. The cost is known only if every one's is."""
    costs = [u.cost_usd for u in spent]
    return Usage(
        input_tokens=sum(u.input_tokens for u in spent),
        output_tokens=sum(u.output_tokens for u in spent),
        cost_usd=None
        if not costs or None in costs
        else sum(c for c in costs if c is not None),
    )


@dataclass(frozen=True)
class Completion:
    """What a provider returns: the raw text and what it cost."""

    text: str
    model: str
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class Generation[T: BaseModel]:
    output: T
    provider: str
    model: str
    usage: Usage


@dataclass(frozen=True)
class Prices:
    """USD per million tokens."""

    input_per_mtok: float
    output_per_mtok: float

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return (
            input_tokens * self.input_per_mtok + output_tokens * self.output_per_mtok
        ) / 1_000_000


class LLMProvider(ABC):
    def __init__(self, *, prices: Prices | None = None) -> None:
        self._prices = prices

    @property
    @abstractmethod
    def name(self) -> str:
        """The provider name from config."""

    async def generate[T: BaseModel](
        self, *, system: str, prompt: str, schema: type[T]
    ) -> Generation[T]:
        """Structured output validated against `schema`, or a typed LLMError."""
        completion = await self.complete(
            system=system,
            prompt=prompt,
            schema=schema.model_json_schema(),
            schema_name=schema.__name__,
        )
        try:
            output = schema.model_validate_json(completion.text)
        except ValidationError as error:
            raise LLMInvalidOutput(
                self.name,
                "the output doesn't match the requested format",
                raw=completion.text,
                problems=str(error),
            ) from None
        cost = (
            None
            if self._prices is None
            else self._prices.cost(completion.input_tokens, completion.output_tokens)
        )
        return Generation(
            output=output,
            provider=self.name,
            model=completion.model,
            usage=Usage(
                input_tokens=completion.input_tokens,
                output_tokens=completion.output_tokens,
                cost_usd=cost,
            ),
        )

    @abstractmethod
    async def complete(
        self, *, system: str, prompt: str, schema: dict[str, Any], schema_name: str
    ) -> Completion:
        """Ask for JSON matching `schema`. Raises only LLMError subclasses."""

    async def close(self) -> None:
        return None
