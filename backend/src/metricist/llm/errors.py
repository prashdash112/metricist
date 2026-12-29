"""Typed provider errors.

Messages are fixed text: never a key, a vendor error body or model output,
since they can reach users and logs. The API maps `code` to a response.
"""

from typing import ClassVar


class LLMError(Exception):
    code: ClassVar[str] = "llm_error"

    def __init__(self, provider: str, message: str) -> None:
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.message = message


class LLMTimeout(LLMError):
    """No answer in time, after the SDK's retries."""

    code = "timeout"


class LLMUnavailable(LLMError):
    """The provider can't be reached or failed on its side, after retries."""

    code = "unavailable"


class LLMRateLimited(LLMError):
    """Still rate limited after the SDK's retries."""

    code = "rate_limited"


class LLMAuthError(LLMError):
    """The API key is missing, wrong or not allowed to use the model."""

    code = "auth"


class LLMRejected(LLMError):
    """The provider refused the request, or the model declined to answer."""

    code = "rejected"


class LLMInvalidOutput(LLMError):
    """The output was cut off or doesn't match the requested schema.

    `raw` and `problems` are kept for a repair attempt; they're model
    output, so never put them in a message shown to users.
    """

    code = "invalid_output"

    def __init__(
        self, provider: str, message: str, *, raw: str = "", problems: str = ""
    ) -> None:
        super().__init__(provider, message)
        self.raw = raw
        self.problems = problems
