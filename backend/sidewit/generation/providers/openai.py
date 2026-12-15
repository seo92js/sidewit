import json

import httpx
import openai
from pydantic import ValidationError

from sidewit.generation.providers.base import LLMError, Message, StructuredResult, T
from sidewit.security import redact

TIMEOUT_SECONDS = 60


# Sent when an OpenAI-compatible server needs no key; the SDK requires a value.
UNUSED_KEY = "sidewit-no-key"
# Explicit, so the SDK never falls back to an OPENAI_BASE_URL environment variable that
# Sidewit neither validates nor records.
OFFICIAL_BASE_URL = "https://api.openai.com/v1"


class OpenAIProvider:
    """OpenAI, or any server implementing its Chat Completions API with JSON-schema
    structured outputs (`response_format`), selected with a base URL."""

    def __init__(
        self,
        model: str,
        api_key: str | None,
        *,
        base_url: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.model = model
        # Generation records and logs tell the official API apart from a compatible server.
        self.name = "openai-compatible" if base_url else "openai"
        self._api_key = api_key or ""
        self._label = "OpenAI-compatible server" if base_url else "OpenAI"
        self.client = openai.AsyncOpenAI(
            api_key=api_key or UNUSED_KEY,
            base_url=base_url or OFFICIAL_BASE_URL,
            timeout=TIMEOUT_SECONDS,
            max_retries=0,
            http_client=http_client,
        )

    async def generate_structured(
        self, system: str, messages: list[Message], schema: type[T]
    ) -> StructuredResult[T]:
        # Built outside the try: a bug here must not pass for a malformed provider response.
        chat = [
            {"role": "system", "content": system},
            *({"role": m.role, "content": m.content} for m in messages),
        ]
        try:
            completion = await self.client.chat.completions.parse(
                model=self.model, messages=chat, response_format=schema
            )
        except (openai.OpenAIError, ValidationError) as e:
            secrets = [self._api_key] if self._api_key else []
            # A truncated or filtered answer (LengthFinishReasonError, ...) carries its
            # completion, which was billed.
            completion = getattr(e, "completion", None)
            raise LLMError(
                redact(f"{self._label} request failed: {e}", secrets),
                **_usage(getattr(completion, "usage", None)),
            ) from None
        except (json.JSONDecodeError, AttributeError, TypeError) as e:
            # The SDK raises these when a 2xx body is not a chat completion: an HTML login
            # page from a proxy, truncated JSON, or `"choices": null` from a compatible server.
            raise LLMError(
                f"{self._label} returned a malformed response ({type(e).__name__})."
            ) from None

        # A rejected answer was still billed; its usage travels with the error.
        tokens = _usage(completion.usage)
        if not completion.choices:
            raise LLMError(f"{self._label} returned no completion choices.", **tokens)
        message = completion.choices[0].message
        if message.refusal:
            raise LLMError(f"{self._label} refused the request: {message.refusal}", **tokens)
        if message.parsed is None:
            raise LLMError(f"{self._label} returned no structured output.", **tokens)
        return StructuredResult(parsed=message.parsed, **tokens)


def _usage(usage: object) -> dict[str, int | None]:
    """completion_tokens already include reasoning tokens."""
    return {
        "input_tokens": getattr(usage, "prompt_tokens", None),
        "output_tokens": getattr(usage, "completion_tokens", None),
    }
