"""OpenAI models through the official SDK's Responses API, with JSON output."""

from typing import Any

import httpx2
import openai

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

NAME = "openai"


class OpenAIProvider(LLMProvider):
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
        self._client = openai.AsyncOpenAI(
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
            response = await self._client.responses.create(
                model=self._model,
                instructions=system,
                input=prompt,
                max_output_tokens=MAX_OUTPUT_TOKENS,
                store=False,
                text={
                    "format": {
                        "type": "json_schema",
                        "name": schema_name[:64],
                        "schema": schema,
                        # Strict mode supports only part of JSON Schema; the
                        # output is validated against the full schema anyway.
                        "strict": False,
                    }
                },
            )
        except openai.APIError as error:
            raise _translate(error) from None
        if response.incomplete_details is not None:
            if response.incomplete_details.reason == "content_filter":
                raise LLMRejected(NAME, "the model declined to answer")
            raise LLMInvalidOutput(NAME, "the output was cut off")
        refused = any(
            part.type == "refusal"
            for item in response.output
            if item.type == "message"
            for part in item.content
        )
        if refused:
            raise LLMRejected(NAME, "the model declined to answer")
        usage = response.usage
        return Completion(
            text=response.output_text,
            model=response.model,
            input_tokens=0 if usage is None else usage.input_tokens,
            output_tokens=0 if usage is None else usage.output_tokens,
        )

    async def close(self) -> None:
        await self._client.close()


def _translate(error: openai.APIError) -> LLMError:
    # Most specific first: a timeout is also a connection error.
    match error:
        case openai.APITimeoutError():
            return LLMTimeout(NAME, "the provider didn't answer in time")
        case openai.APIConnectionError():
            return LLMUnavailable(NAME, "the provider is unreachable")
        case openai.AuthenticationError() | openai.PermissionDeniedError():
            return LLMAuthError(NAME, "the API key was refused")
        case openai.RateLimitError():
            return LLMRateLimited(NAME, "the provider is rate limiting requests")
        case (
            openai.BadRequestError()
            | openai.NotFoundError()
            | openai.UnprocessableEntityError()
        ):
            return LLMRejected(NAME, "the provider rejected the request")
        case _:
            return LLMUnavailable(NAME, "the provider returned an error")
