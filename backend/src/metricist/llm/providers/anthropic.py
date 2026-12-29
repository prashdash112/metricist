"""Claude through the official Anthropic SDK, with structured JSON output."""

from typing import Any

import anthropic
import httpx2

from metricist.llm.base import (
    MAX_OUTPUT_TOKENS,
    MAX_RETRIES,
    Completion,
    LLMProvider,
    Prices,
)
from metricist.llm.errors import (
    LLMAuthError,
    LLMError,
    LLMInvalidOutput,
    LLMRateLimited,
    LLMRejected,
    LLMTimeout,
    LLMUnavailable,
)

NAME = "anthropic"


class AnthropicProvider(LLMProvider):
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout_seconds: float,
        prices: Prices | None = None,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        """`http_client` replaces the network, for tests."""
        super().__init__(prices=prices)
        self._model = model
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key,
            timeout=timeout_seconds,
            max_retries=MAX_RETRIES,
            http_client=http_client,
        )

    @property
    def name(self) -> str:
        return NAME

    async def complete(
        self, *, system: str, prompt: str, schema: dict[str, Any], schema_name: str
    ) -> Completion:
        try:
            response = await self._client.messages.create(
                model=self._model,
                max_tokens=MAX_OUTPUT_TOKENS,
                system=system,
                messages=[{"role": "user", "content": prompt}],
                output_config={"format": {"type": "json_schema", "schema": schema}},
            )
        except anthropic.APIError as error:
            raise _translate(error) from None
        if response.stop_reason == "refusal":
            raise LLMRejected(NAME, "the model declined to answer")
        if response.stop_reason == "max_tokens":
            raise LLMInvalidOutput(NAME, "the output was cut off")
        text = "".join(block.text for block in response.content if block.type == "text")
        return Completion(
            text=text,
            model=response.model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )

    async def close(self) -> None:
        await self._client.close()


def _translate(error: anthropic.APIError) -> LLMError:
    # Most specific first: a timeout is also a connection error.
    match error:
        case anthropic.APITimeoutError():
            return LLMTimeout(NAME, "the provider didn't answer in time")
        case anthropic.APIConnectionError():
            return LLMUnavailable(NAME, "the provider is unreachable")
        case anthropic.AuthenticationError() | anthropic.PermissionDeniedError():
            return LLMAuthError(NAME, "the API key was refused")
        case anthropic.RateLimitError():
            return LLMRateLimited(NAME, "the provider is rate limiting requests")
        case (
            anthropic.BadRequestError()
            | anthropic.NotFoundError()
            | anthropic.UnprocessableEntityError()
        ):
            return LLMRejected(NAME, "the provider rejected the request")
        case _:
            return LLMUnavailable(NAME, "the provider returned an error")
