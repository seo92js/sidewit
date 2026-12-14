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
        try:
            completion = await self.client.chat.completions.parse(
                model=self.model,
                messages=[
                    {"role": "system", "content": system},
                    *({"role": m.role, "content": m.content} for m in messages),
                ],
                response_format=schema,
            )
        except (openai.OpenAIError, ValidationError) as e:
            secrets = [self._api_key] if self._api_key else []
            label = "OpenAI-compatible server" if self.name == "openai-compatible" else "OpenAI"
            raise LLMError(redact(f"{label} request failed: {e}", secrets)) from None

        if not completion.choices:
            raise LLMError("OpenAI returned no completion choices.")
        message = completion.choices[0].message
        if message.refusal:
            raise LLMError(f"OpenAI refused the request: {message.refusal}")
        if message.parsed is None:
            raise LLMError("OpenAI returned no structured output.")
        usage = completion.usage
        return StructuredResult(
            parsed=message.parsed,
            input_tokens=usage.prompt_tokens if usage else None,
            output_tokens=usage.completion_tokens if usage else None,
        )
