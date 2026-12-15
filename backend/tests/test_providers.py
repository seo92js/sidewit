"""Provider adapters, with the SDK clients replaced by stubs (no network)."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import openai
import pytest
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types

from sidewit.config import Settings
from sidewit.generation.dto import LLMGenerationOutput
from sidewit.generation.providers import build_provider
from sidewit.generation.providers.base import LLMError, Message
from sidewit.generation.providers.fake import FakeProvider
from sidewit.generation.providers.gemini import GeminiProvider, inline_refs
from sidewit.generation.providers.openai import OpenAIProvider

OUTPUT = LLMGenerationOutput(
    status="unanswerable",
    reason="missing data",
    clarifications=[],
    statement=None,
    parameters=[],
    periods=[],
    tool_suggestion=None,
)
MESSAGES = [Message("user", "q"), Message("assistant", "a"), Message("user", "fix")]


class Recorder:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.kwargs = result, error, None

    async def __call__(self, **kwargs):
        self.kwargs = kwargs
        if self.error:
            raise self.error
        return self.result


def openai_provider(recorder):
    provider = OpenAIProvider("gpt-test", "key")
    provider.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(parse=recorder))
    )
    return provider


def openai_completion(parsed=OUTPUT, refusal=None):
    message = SimpleNamespace(parsed=parsed, refusal=refusal)
    usage = SimpleNamespace(prompt_tokens=11, completion_tokens=7)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage)


async def test_openai_sends_system_first_and_returns_parsed_dto():
    recorder = Recorder(openai_completion())
    result = await openai_provider(recorder).generate_structured(
        "system", MESSAGES, LLMGenerationOutput
    )
    assert result.parsed == OUTPUT
    assert (result.input_tokens, result.output_tokens) == (11, 7)
    assert recorder.kwargs["model"] == "gpt-test"
    assert recorder.kwargs["response_format"] is LLMGenerationOutput
    assert [m["role"] for m in recorder.kwargs["messages"]] == [
        "system",
        "user",
        "assistant",
        "user",
    ]


@pytest.mark.parametrize(
    "recorder",
    [
        Recorder(openai_completion(refusal="no")),
        Recorder(openai_completion(parsed=None)),
        Recorder(SimpleNamespace(choices=[], usage=None)),
        Recorder(error=openai.APIConnectionError(request=None)),
    ],
)
async def test_openai_failures_become_llm_error(recorder):
    with pytest.raises(LLMError):
        await openai_provider(recorder).generate_structured("s", MESSAGES, LLMGenerationOutput)


def gemini_provider(recorder, model="gemini-test"):
    provider = GeminiProvider(model, "key")
    provider.client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=recorder))
    )
    return provider


def gemini_response(text, thoughts=None):
    usage = SimpleNamespace(
        prompt_token_count=5, candidates_token_count=3, thoughts_token_count=thoughts
    )
    return SimpleNamespace(text=text, usage_metadata=usage)


@pytest.mark.parametrize(
    "model",
    [
        "gemini-test",
        "gemini-2.5-flash",
        "gemini-3.1-flash-lite",
        "gemini-3.8-flash",
        "models/gemini-3.1-flash-lite",
    ],
)
async def test_gemini_maps_roles_and_parses_json(model):
    recorder = Recorder(gemini_response(OUTPUT.model_dump_json()))
    result = await gemini_provider(recorder, model).generate_structured(
        "system", MESSAGES, LLMGenerationOutput
    )
    assert result.parsed == OUTPUT
    assert (result.input_tokens, result.output_tokens) == (5, 3)
    assert [c.role for c in recorder.kwargs["contents"]] == ["user", "model", "user"]
    config = recorder.kwargs["config"]
    assert config.system_instruction == "system"
    assert config.response_mime_type == "application/json"
    assert "$ref" not in json.dumps(config.response_json_schema)
    if model.removeprefix("models/") in ("gemini-3.1-flash-lite", "gemini-3.8-flash"):
        assert config.thinking_config.thinking_level == "LOW"
    else:
        assert config.thinking_config is None


@pytest.mark.parametrize(
    "recorder",
    [
        Recorder(gemini_response("")),
        Recorder(gemini_response('{"status": "maybe"}')),
        Recorder(error=genai_errors.APIError(500, {"error": {"message": "down"}})),
    ],
)
async def test_gemini_failures_become_llm_error(recorder):
    with pytest.raises(LLMError):
        await gemini_provider(recorder).generate_structured("s", MESSAGES, LLMGenerationOutput)


async def test_gemini_output_tokens_include_thinking_tokens():
    recorder = Recorder(gemini_response(OUTPUT.model_dump_json(), thoughts=900))
    result = await gemini_provider(recorder).generate_structured("s", MESSAGES, LLMGenerationOutput)
    assert (result.input_tokens, result.output_tokens) == (5, 903)


@pytest.mark.parametrize("text", ["", '{"status": "maybe"}'])
async def test_rejected_gemini_responses_keep_their_billed_usage(text):
    recorder = Recorder(gemini_response(text, thoughts=10))
    with pytest.raises(LLMError) as caught:
        await gemini_provider(recorder).generate_structured("s", MESSAGES, LLMGenerationOutput)
    assert (caught.value.input_tokens, caught.value.output_tokens) == (5, 13)


@pytest.mark.parametrize(
    "completion",
    [openai_completion(refusal="no"), openai_completion(parsed=None)],
)
async def test_rejected_openai_responses_keep_their_billed_usage(completion):
    with pytest.raises(LLMError) as caught:
        await openai_provider(Recorder(completion)).generate_structured(
            "s", MESSAGES, LLMGenerationOutput
        )
    assert (caught.value.input_tokens, caught.value.output_tokens) == (11, 7)


async def test_truncated_openai_response_keeps_its_billed_usage():
    completion = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=40, completion_tokens=4096))
    error = openai.LengthFinishReasonError(completion=completion)
    with pytest.raises(LLMError) as caught:
        await openai_provider(Recorder(error=error)).generate_structured(
            "s", MESSAGES, LLMGenerationOutput
        )
    assert (caught.value.input_tokens, caught.value.output_tokens) == (40, 4096)


@pytest.mark.parametrize(
    "error_type",
    [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.RemoteProtocolError],
)
async def test_gemini_transport_errors_are_redacted_llm_errors(error_type):
    key = "fixture-private-key"
    provider = gemini_provider(Recorder(error=error_type(f"connection failed: {key}")))
    provider._api_key = key
    with pytest.raises(LLMError, match="Gemini request failed") as caught:
        await provider.generate_structured("s", MESSAGES, LLMGenerationOutput)
    assert key not in str(caught.value)


@pytest.mark.parametrize("error_type", [asyncio.CancelledError, ValueError])
async def test_gemini_does_not_mask_cancellation_or_programming_errors(error_type):
    provider = gemini_provider(Recorder(error=error_type()))
    with pytest.raises(error_type):
        await provider.generate_structured("s", MESSAGES, LLMGenerationOutput)


def test_inline_refs_resolves_nested_definitions():
    schema = inline_refs(LLMGenerationOutput.model_json_schema())
    assert "$defs" not in schema
    params = schema["properties"]["parameters"]["items"]
    assert params["properties"]["type"]["enum"] == [
        "string",
        "integer",
        "number",
        "boolean",
        "date",
        "date-time",
    ]


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, None),
        ({"llm_provider": "openai", "llm_model": "m"}, None),
        ({"llm_provider": "openai", "openai_api_key": "k"}, None),
        ({"llm_provider": "openai", "llm_model": "m", "openai_api_key": "k"}, OpenAIProvider),
        ({"llm_provider": "gemini", "llm_model": "m", "openai_api_key": "k"}, None),
        ({"llm_provider": "gemini", "llm_model": "m", "gemini_api_key": "k"}, GeminiProvider),
    ],
)
def test_build_provider(env, expected):
    provider = build_provider(Settings(**env))
    if expected is None:
        assert provider is None
    else:
        assert isinstance(provider, expected)


def test_empty_env_values_count_as_unset(monkeypatch):
    monkeypatch.setenv("SIDEWIT_LLM_PROVIDER", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    settings = Settings()
    assert settings.llm_provider is None
    assert settings.openai_api_key is None


def test_gemini_disables_sdk_retries(monkeypatch):
    options = {}

    def client(**kwargs):
        options.update(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr("sidewit.generation.providers.gemini.genai.Client", client)
    GeminiProvider("gemini-test", "fixture-key")
    assert options["http_options"].retry_options.attempts == 1
    assert options["http_options"].timeout == 60000


async def test_fake_provider_scripts_responses_and_errors():
    fake = FakeProvider([OUTPUT, RuntimeError("down")])
    result = await fake.generate_structured("s", MESSAGES, LLMGenerationOutput)
    assert result.parsed == OUTPUT
    with pytest.raises(LLMError):
        await fake.generate_structured("s", MESSAGES, LLMGenerationOutput)
    assert len(fake.calls) == 2


# OpenAI-compatible servers -------------------------------------------------------------


def settings(**values):
    return Settings(_env_file=None, **values)


def test_base_url_selects_an_openai_compatible_server_without_a_key():
    provider = build_provider(
        settings(
            llm_provider="openai",
            llm_model="local-model",
            openai_base_url="http://ollama:11434/v1/",
        )
    )
    assert isinstance(provider, OpenAIProvider)
    assert provider.name == "openai-compatible"
    assert str(provider.client.base_url) == "http://ollama:11434/v1/"
    assert build_provider(settings(llm_provider="openai", llm_model="m")) is None
    official = build_provider(settings(llm_provider="openai", llm_model="m", OPENAI_API_KEY="k"))
    assert official.name == "openai"
    assert str(official.client.base_url).startswith("https://api.openai.com")


@pytest.mark.parametrize(
    "url",
    [
        "ollama:11434/v1",
        "ftp://host/v1",
        "http://user:secret@host/v1",
        "https://host/v1?key=secret",
        "https://host/v1#x",
        "http://host:99999/v1",
        "http:///v1",
    ],
)
def test_malformed_or_credential_bearing_base_urls_are_rejected(url):
    with pytest.raises(ValueError):
        settings(openai_base_url=url)


def test_empty_base_url_is_unset_and_trailing_slash_is_dropped():
    assert settings(openai_base_url="").openai_base_url is None
    assert settings(openai_base_url=" http://h:8000/v1\n").openai_base_url == "http://h:8000/v1"
    assert settings(openai_base_url="https://gw.internal/v1/").openai_base_url == (
        "https://gw.internal/v1"
    )


async def test_compatible_server_receives_a_json_schema_chat_completion():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "cmpl-1",
                "object": "chat.completion",
                "created": 0,
                "model": "local-model",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": OUTPUT.model_dump_json()},
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            },
        )

    provider = OpenAIProvider(
        "local-model",
        None,
        base_url="http://vllm.internal:8000/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    result = await provider.generate_structured("system", MESSAGES, LLMGenerationOutput)
    assert result.parsed == OUTPUT
    assert (result.input_tokens, result.output_tokens) == (5, 3)
    assert seen["url"] == "http://vllm.internal:8000/v1/chat/completions"
    assert seen["auth"] == "Bearer sidewit-no-key"
    assert seen["body"]["model"] == "local-model"
    assert seen["body"]["response_format"]["type"] == "json_schema"
    assert seen["body"]["messages"][0] == {"role": "system", "content": "system"}


async def test_compatible_server_errors_mask_the_key_it_echoes():
    def handler(request: httpx.Request) -> httpx.Response:
        # A misbehaving server echoes the credential it received.
        auth = request.headers["authorization"]
        return httpx.Response(400, json={"error": {"message": f"bad token {auth}"}})

    provider = OpenAIProvider(
        "local-model",
        "real-secret-key",
        base_url="http://vllm.internal:8000/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(LLMError) as error:
        await provider.generate_structured("system", MESSAGES, LLMGenerationOutput)
    assert "bad token" in str(error.value)
    assert "real-secret-key" not in str(error.value)
    assert str(error.value).startswith("OpenAI-compatible server request failed")


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        ("<html>proxy login</html>", "text/html"),
        ("<html>proxy login</html>", "application/json"),
        ('{"id": "cmpl-1", "choi', "application/json"),
        ('{"hello": 1}', "application/json"),
        (
            '{"id": "c", "object": "chat.completion", "created": 0, "model": "m", "choices": null}',
            "application/json",
        ),
    ],
)
async def test_malformed_success_bodies_become_llm_errors(body, content_type):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body.encode(), headers={"content-type": content_type})

    provider = OpenAIProvider(
        "local-model",
        None,
        base_url="http://vllm.internal:8000/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(LLMError, match="OpenAI-compatible server returned a malformed response"):
        await provider.generate_structured("system", MESSAGES, LLMGenerationOutput)


@pytest.mark.parametrize(
    "body",
    [
        "<html>proxy login</html>",
        '{"candidates": [{"content": {"parts": [{"text": "x"}]}}',
        '{"candidates": [{"content": {"parts": "x"}}]}',
    ],
)
async def test_gemini_malformed_success_bodies_become_llm_errors(body):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body.encode(), headers={"content-type": "text/html"})

    provider = GeminiProvider("gemini-test", "fixture-key")
    provider.client = genai.Client(
        api_key="fixture-key",
        http_options=genai_types.HttpOptions(
            retry_options=genai_types.HttpRetryOptions(attempts=1),
            httpx_async_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ),
    )
    with pytest.raises(LLMError, match="Gemini returned a malformed response"):
        await provider.generate_structured("s", MESSAGES, LLMGenerationOutput)


def test_official_api_ignores_an_openai_base_url_environment_variable(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "http://elsewhere.invalid/v1")
    provider = OpenAIProvider("gpt-test", "key")
    assert str(provider.client.base_url).startswith("https://api.openai.com/v1")
    assert provider.name == "openai"
