"""The configured provider."""

from metricist.config import LlmConfig
from metricist.llm.base import LLMProvider, Prices
from metricist.llm.providers.anthropic import AnthropicProvider
from metricist.llm.providers.fake import FakeProvider
from metricist.llm.providers.openai import OpenAIProvider


def provider_from(config: LlmConfig) -> LLMProvider:
    """Build the provider config names. ValueError if fixtures can't be read."""
    if config.provider == "fake":
        return (
            FakeProvider.from_file(config.fixtures)
            if config.fixtures
            else FakeProvider([])
        )
    prices = (
        Prices(config.input_price_per_mtok, config.output_price_per_mtok)
        if config.input_price_per_mtok is not None
        and config.output_price_per_mtok is not None
        else None
    )
    if config.model is None or config.api_key is None:
        raise ValueError(f"model and api_key are required for {config.provider}")
    provider = AnthropicProvider if config.provider == "anthropic" else OpenAIProvider
    return provider(
        api_key=config.api_key.get_secret_value(),
        model=config.model,
        timeout_seconds=config.timeout_seconds,
        prices=prices,
    )
