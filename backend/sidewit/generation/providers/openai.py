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
            raise LLMError(redact(f"{self._label} request failed: {e}", secrets)) from None
        except (json.JSONDecodeError, AttributeError, TypeError) as e:
            # The SDK raises these when a 2xx body is not a chat completion: an HTML login
            # page from a proxy, truncated JSON, or `"choices": null` from a compatible server.
            raise LLMError(
                f"{self._label} returned a malformed response ({type(e).__name__})."
            ) from None

        if not completion.choices:
            raise LLMError(f"{self._label} returned no completion choices.")
        message = completion.choices[0].message
        if message.refusal:
            raise LLMError(f"{self._label} refused the request: {message.refusal}")
        if message.parsed is None:
            raise LLMError(f"{self._label} returned no structured output.")
        usage = completion.usage
        return StructuredResult(
            parsed=message.parsed,
            input_tokens=usage.prompt_tokens if usage else None,
            output_tokens=usage.completion_tokens if usage else None,
        )
