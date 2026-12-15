from dataclasses import dataclass
from typing import Literal, Protocol, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


class LLMError(Exception):
    """The provider call failed or returned no usable structured output. A response that was
    produced but rejected (refusal, schema mismatch, truncation) was still billed: its token
    usage travels with the error so Generation totals do not undercount."""

    def __init__(
        self, message: str, *, input_tokens: int | None = None, output_tokens: int | None = None
    ) -> None:
        super().__init__(message)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


@dataclass(frozen=True)
class Message:
    role: Literal["user", "assistant"]
    content: str


@dataclass(frozen=True)
class StructuredResult[T: BaseModel]:
    parsed: T
    input_tokens: int | None = None
    output_tokens: int | None = None


class LLMProvider(Protocol):
    """Contract ends at the provider DTO: returns `schema` parsed from structured output.
    Validation, conversion and repair are the caller's job."""

    name: str
    model: str

    async def generate_structured(
        self, system: str, messages: list[Message], schema: type[T]
    ) -> StructuredResult[T]: ...
