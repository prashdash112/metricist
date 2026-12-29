"""LLM providers against mock transports: nothing here touches the network."""

import asyncio
import json
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from conftest import NetworkBlocked
from pydantic import BaseModel, ConfigDict

from metricist.config import LlmConfig
from metricist.llm import errors
from metricist.llm.base import Generation, LLMProvider, Prices
from metricist.llm.factory import provider_from
from metricist.llm.providers.anthropic import AnthropicProvider
from metricist.llm.providers.fake import FakeProvider, Fixture
from metricist.llm.providers.openai import OpenAIProvider

KEY = "sk-test-changeme-local-only"


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric: str
    days: int


def ask(provider: LLMProvider, prompt: str = "logins last week") -> Generation[Answer]:
    async def go() -> Generation[Answer]:
        try:
            return await provider.generate(system="Plan.", prompt=prompt, schema=Answer)
        finally:
            await provider.close()

    return asyncio.run(go())


def fake(*fixtures: dict[str, Any]) -> FakeProvider:
    return FakeProvider([Fixture.model_validate(f) for f in fixtures])


def test_fake_answers_from_the_first_matching_fixture() -> None:
    provider = fake(
        {"match": "signups", "output": {"metric": "signups", "days": 1}},
        {"match": "logins", "output": {"metric": "logins", "days": 7}},
        {"match": "*", "output": {"metric": "anything", "days": 0}},
    )
    result = ask(provider)
    assert result.output == Answer(metric="logins", days=7)
    assert result.provider == "fake" and result.usage.cost_usd is None
    assert result.usage.input_tokens > 0 and result.usage.output_tokens > 0
    assert provider.prompts == ["logins last week"]


def test_fake_output_is_validated_like_any_provider() -> None:
    with pytest.raises(errors.LLMInvalidOutput) as caught:
        ask(fake({"match": "*", "output": {"metric": "logins", "days": "seven"}}))
    assert caught.value.raw == '{"metric": "logins", "days": "seven"}'
    assert "days" in caught.value.problems
    assert "seven" not in caught.value.message


@pytest.mark.parametrize("code", sorted(errors.LLMError.__subclasses__(), key=str))
def test_fake_raises_every_error_type(code: type[errors.LLMError]) -> None:
    with pytest.raises(code):
        ask(fake({"match": "*", "error": code.code}))


def test_fake_without_a_match_is_rejected() -> None:
    with pytest.raises(errors.LLMRejected, match="no fixture"):
        ask(fake({"match": "signups", "output": {"metric": "x", "days": 1}}))


@pytest.mark.parametrize(
    "fixture",
    [{"match": "*"}, {"match": "*", "output": {}, "raw": "{}"}],
    ids=["none", "two"],
)
def test_a_fixture_has_exactly_one_answer(fixture: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="exactly one"):
        Fixture.model_validate(fixture)


def test_fixture_files_load_and_report_problems(tmp_path: Path) -> None:
    good = tmp_path / "good.json"
    good.write_text(json.dumps([{"match": "*", "output": {"metric": "m", "days": 2}}]))
    assert ask(FakeProvider.from_file(good)).output.days == 2
    bad = tmp_path / "bad.json"
    bad.write_text("[{not json")
    with pytest.raises(ValueError, match="can't read fixtures"):
        FakeProvider.from_file(bad)


Handler = Callable[[httpx2.Request], httpx2.Response]


def recording(responses: list[httpx2.Response]) -> tuple[Handler, list[httpx2.Request]]:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return responses[min(len(seen), len(responses)) - 1]

    return handler, seen


def raising(error: Exception) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise error

    return handler


def client(handler: Handler) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


def claude_message(text: str, stop_reason: str = "end_turn") -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": text}],
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 1200, "output_tokens": 300},
        },
    )


def openai_response(
    text: str, incomplete: str | None = None, refusal: bool = False
) -> httpx2.Response:
    part: dict[str, Any] = (
        {"type": "refusal", "refusal": "no"}
        if refusal
        else {"type": "output_text", "text": text, "annotations": []}
    )
    return httpx2.Response(
        200,
        json={
            "id": "resp_1",
            "object": "response",
            "created_at": 1796000000,
            "model": "gpt-test",
            "status": "incomplete" if incomplete else "completed",
            "incomplete_details": {"reason": incomplete} if incomplete else None,
            "error": None,
            "instructions": "Plan.",
            "metadata": {},
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "temperature": 1.0,
            "top_p": 1.0,
            "output": [
                {
                    "type": "message",
                    "id": "msg_1",
                    "status": "completed",
                    "role": "assistant",
                    "content": [part],
                }
            ],
            "usage": {
                "input_tokens": 1200,
                "output_tokens": 300,
                "total_tokens": 1500,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        },
    )


def anthropic(handler: Handler, prices: Prices | None = None) -> AnthropicProvider:
    return AnthropicProvider(
        api_key=KEY,
        model="claude-opus-5-5",
        timeout_seconds=5,
        prices=prices,
        http_client=client(handler),
    )


def openai(handler: Handler, prices: Prices | None = None) -> OpenAIProvider:
    return OpenAIProvider(
        api_key=KEY,
        model="gpt-test",
        timeout_seconds=5,
        prices=prices,
        http_client=client(handler),
    )


GOOD = '{"metric": "logins", "days": 7}'


def test_anthropic_asks_for_structured_json_and_reports_usage() -> None:
    handler, seen = recording([claude_message(GOOD)])
    result = ask(anthropic(handler, Prices(4.0, 20.0)))
    assert result.output == Answer(metric="logins", days=7)
    assert result.model == "claude-opus-5-5" and result.provider == "anthropic"
    assert result.usage.input_tokens == 1200 and result.usage.output_tokens == 300
    assert result.usage.cost_usd == pytest.approx(0.0108)
    (request,) = seen
    body = json.loads(request.content)
    assert request.url.path == "/v1/messages"
    assert KEY in request.headers["authorization"]
    assert request.extensions["timeout"]["read"] == 5
    assert body["model"] == "claude-opus-5-5" and body["system"] == "Plan."
    assert body["messages"] == [{"role": "user", "content": "logins last week"}]
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert "temperature" not in body


def test_openai_asks_for_structured_json_and_reports_usage() -> None:
    handler, seen = recording([openai_response(GOOD)])
    result = ask(openai(handler, Prices(1.0, 2.0)))
    assert result.output == Answer(metric="logins", days=7)
    assert result.usage.cost_usd == pytest.approx(0.0018)
    (request,) = seen
    body = json.loads(request.content)
    assert request.url.path == "/v1/responses"
    assert request.extensions["timeout"]["read"] == 5
    assert body["instructions"] == "Plan." and body["input"] == "logins last week"
    assert body["text"]["format"]["type"] == "json_schema"
    assert body["text"]["format"]["name"] == "Answer"
    assert body["store"] is False


Make = Callable[[Handler], LLMProvider]
PROVIDERS: dict[str, tuple[Make, Callable[..., httpx2.Response]]] = {
    "anthropic": (anthropic, claude_message),
    "openai": (openai, openai_response),
}


def status(code: int) -> httpx2.Response:
    # retry-after-ms keeps the SDK's backoff short in tests.
    return httpx2.Response(
        code,
        json={"type": "error", "error": {"type": "x", "message": f"bad {KEY}"}},
        headers={"retry-after-ms": "1"},
    )


@pytest.mark.parametrize("vendor", PROVIDERS)
@pytest.mark.parametrize(
    ("code", "error", "attempts"),
    [
        (400, errors.LLMRejected, 1),
        (401, errors.LLMAuthError, 1),
        (403, errors.LLMAuthError, 1),
        (404, errors.LLMRejected, 1),
        (429, errors.LLMRateLimited, 3),
        (500, errors.LLMUnavailable, 3),
        (529, errors.LLMUnavailable, 3),
    ],
)
def test_http_errors_are_typed_and_only_transient_ones_retried(
    vendor: str, code: int, error: type[errors.LLMError], attempts: int
) -> None:
    make, _ = PROVIDERS[vendor]
    handler, seen = recording([status(code)])
    with pytest.raises(error) as caught:
        ask(make(handler))
    assert len(seen) == attempts
    assert KEY not in str(caught.value) and caught.value.__cause__ is None


@pytest.mark.parametrize("vendor", PROVIDERS)
def test_a_transient_failure_then_success_is_retried(vendor: str) -> None:
    make, answer = PROVIDERS[vendor]
    handler, seen = recording([status(503), answer(GOOD)])
    assert ask(make(handler)).output.days == 7
    assert len(seen) == 2


@pytest.mark.parametrize("vendor", PROVIDERS)
def test_unreachable_providers_are_typed(vendor: str) -> None:
    make, _ = PROVIDERS[vendor]
    with pytest.raises(errors.LLMUnavailable):
        ask(make(raising(httpx2.ConnectError("refused"))))


@pytest.mark.parametrize("vendor", PROVIDERS)
def test_timeouts_are_typed(vendor: str) -> None:
    make, _ = PROVIDERS[vendor]
    with pytest.raises(errors.LLMTimeout):
        ask(make(raising(httpx2.ReadTimeout("slow"))))


@pytest.mark.parametrize("vendor", PROVIDERS)
def test_output_that_doesnt_fit_the_schema_is_invalid(vendor: str) -> None:
    make, answer = PROVIDERS[vendor]
    handler, _ = recording([answer('{"metric": "logins"}')])
    with pytest.raises(errors.LLMInvalidOutput) as caught:
        ask(make(handler))
    assert caught.value.raw == '{"metric": "logins"}'


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (claude_message(GOOD, stop_reason="refusal"), errors.LLMRejected),
        (
            claude_message('{"metric": "lo', stop_reason="max_tokens"),
            errors.LLMInvalidOutput,
        ),
    ],
    ids=["refusal", "cut-off"],
)
def test_anthropic_stop_reasons(
    response: httpx2.Response, error: type[Exception]
) -> None:
    handler, _ = recording([response])
    with pytest.raises(error):
        ask(anthropic(handler))


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (openai_response(GOOD, refusal=True), errors.LLMRejected),
        (openai_response(GOOD, incomplete="content_filter"), errors.LLMRejected),
        (
            openai_response('{"metric"', incomplete="max_output_tokens"),
            errors.LLMInvalidOutput,
        ),
    ],
    ids=["refusal", "filtered", "cut-off"],
)
def test_openai_refusals_and_cut_offs(
    response: httpx2.Response, error: type[Exception]
) -> None:
    handler, _ = recording([response])
    with pytest.raises(error):
        ask(openai(handler))


@pytest.mark.parametrize(
    ("settings", "kind"),
    [
        ({"provider": "anthropic", "model": "claude-opus-5-5"}, AnthropicProvider),
        ({"provider": "openai", "model": "gpt-test"}, OpenAIProvider),
        ({"provider": "fake"}, FakeProvider),
    ],
)
def test_the_factory_builds_the_configured_provider(
    settings: dict[str, Any], kind: type[LLMProvider]
) -> None:
    if settings["provider"] != "fake":
        settings = settings | {"api_key": "${KEY}"}
    config = LlmConfig.model_validate(settings, context={"env": {"KEY": KEY}})
    provider = provider_from(config)
    assert isinstance(provider, kind)
    asyncio.run(provider.close())


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        (
            {
                "provider": "anthropic",
                "model": "m",
                "api_key": "${KEY}",
                "fixtures": "f.json",
            },
            "only used by the fake provider",
        ),
        ({"provider": "fake", "input_price_per_mtok": 1}, "or neither"),
    ],
)
def test_llm_settings_that_dont_fit_are_refused(
    settings: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        LlmConfig.model_validate(settings, context={"env": {"KEY": KEY}})


def test_unit_tests_cannot_reach_the_network() -> None:
    with pytest.raises(NetworkBlocked), socket.socket() as sock:
        sock.connect(("api.anthropic.com", 443))
