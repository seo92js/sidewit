"""One SQL/metric draft with one repair, without persistence or Tool selection."""

import logging
from dataclasses import dataclass, field
from typing import Any, Literal

from sidewit.domain.issue import Issue
from sidewit.generation.clarification import LLMClarification
from sidewit.generation.dto import LLMToolSuggestion
from sidewit.generation.planners import Plan, Planner, StatusOutput
from sidewit.generation.providers.base import LLMError, LLMProvider, Message, StructuredResult
from sidewit.security import redact
from sidewit.validation.sql_validator import ValidationResult

log = logging.getLogger(__name__)
# Route-neutral: the failing answer may be a metric plan, which contains no SQL.
PLANNING_FAILED = "Sidewit could not process this answer. Return a simpler answer."

MAX_ATTEMPTS = 2
Outcome = Literal["ok", "ambiguous", "unanswerable", "invalid", "llm_error"]


@dataclass
class DraftResult:
    outcome: Outcome = "llm_error"
    plan: Plan | None = None
    reason: str | None = None
    questions: list[LLMClarification] = field(default_factory=list)
    suggestion: LLMToolSuggestion | None = None
    errors: list[Issue] = field(default_factory=list)
    attempts: int = 0
    input_tokens: list[int] = field(default_factory=list)
    output_tokens: list[int] = field(default_factory=list)

    def add_usage(self, usage: StructuredResult[Any] | LLMError) -> None:
        if usage.input_tokens is not None:
            self.input_tokens.append(usage.input_tokens)
        if usage.output_tokens is not None:
            self.output_tokens.append(usage.output_tokens)


async def generate_draft(
    provider: LLMProvider, planner: Planner[Any], messages: list[Message]
) -> DraftResult:
    result = DraftResult()
    messages = list(messages)
    system = planner.system_prompt()
    for _ in range(MAX_ATTEMPTS):
        result.attempts += 1
        try:
            response = await provider.generate_structured(system, messages, planner.output_schema)
        except LLMError as exc:
            result.add_usage(exc)  # a rejected response was still billed
            result.outcome = "llm_error"
            result.reason = redact(f"LLM call failed: {exc}")
            return result
        result.add_usage(response)
        output: StatusOutput = response.parsed
        if output.status == "ambiguous" and not output.clarifications:
            result.outcome = "llm_error"
            result.reason = "LLM omitted clarification questions."
            return result
        if output.status != "ok":
            result.outcome = output.status
            result.reason = output.reason or "No reason provided."
            result.questions = output.clarifications if output.status == "ambiguous" else []
            result.plan = None
            result.errors = []
            return result
        result.plan = _plan(planner, response.parsed)
        if result.plan.kind == "ambiguous":
            result.outcome = "ambiguous"
            result.reason = result.plan.reason or "Clarification needed."
            result.questions = result.plan.clarifications
            result.errors = []
            return result
        if result.plan.kind == "ok":
            result.outcome = "ok"
            result.reason = None
            result.errors = []
            result.suggestion = output.tool_suggestion
            return result
        result.outcome = "invalid"
        result.reason = "Generation failed validation."
        result.errors = result.plan.validation.errors if result.plan.validation else []
        messages += [
            Message("assistant", output.model_dump_json()),
            Message("user", planner.repair_message(result.errors)),
        ]
    return result


def _plan(planner: Planner[Any], output: Any) -> Plan:
    """A planner bug that the model's output triggers counts as failed validation, so the
    request still gets its repair, its 422 and its history record (SPEC §5.3)."""
    try:
        return planner.plan(output)
    except Exception:
        log.error("Planning failed unexpectedly", exc_info=True)
        issue = Issue(code="sql_analysis_error", message=PLANNING_FAILED)
        return Plan(
            kind="invalid",
            validation=ValidationResult(valid=False, errors=[issue], warnings=[], checks=[]),
        )
