"""Generate: question + Context → validated Operation, or ambiguous/unanswerable
(SPEC §5.3, §6). Tries saved Tools first, then the planner/repair loop, and records the
Generation; the planners own the prompts and provider DTOs."""

import time
from dataclasses import dataclass, field
from datetime import UTC
from typing import Any

from sidewit.domain.context import ContextDefinition
from sidewit.domain.issue import Issue
from sidewit.domain.operation import step_id
from sidewit.generation.clarification import (
    MAX_CLARIFICATION_ANSWERS,
    MAX_CONTINUATION_CHARACTERS,
    LLMClarification,
    continuation_characters,
    user_message,
)
from sidewit.generation.draft import DraftResult, Outcome, generate_draft
from sidewit.generation.history import GenerationHistory, GenerationRecord
from sidewit.generation.mixed_plan import generate_remaining
from sidewit.generation.planners import GenerationInput, Planner, planner_for
from sidewit.generation.providers.base import LLMError, LLMProvider, Message, Usage
from sidewit.generation.tool_plan import (
    PROMPT_VERSION as PLAN_PROMPT_VERSION,
)
from sidewit.generation.tool_plan import (
    PlannedDraftOperation,
    PlannedOperation,
    PlannedToolOperation,
    ToolPlanSelection,
    check_plan,
    invoke_plan,
    plan_prompt,
)
from sidewit.generation.tool_selection import (
    ToolSelectionError,
    shortlist_tools,
    unchanged_tool,
)
from sidewit.observability import annotate
from sidewit.security import redact
from sidewit.store import ContextRecord, Store, ToolRecord


class ContextDeleted(Exception):
    """The Context was deleted while the model was answering; nothing was recorded."""


@dataclass
class GenerationResult:
    outcome: Outcome
    record: GenerationRecord
    errors: list[Issue]


@dataclass
class _Answer:
    outcome: Outcome
    errors: list[Issue] = field(default_factory=list)


@dataclass
class _Run:
    """What one request is answered from, and what answering it has used so far."""

    store: Store
    provider: LLMProvider
    context: ContextRecord
    definition: ContextDefinition
    request: GenerationInput
    planner: Planner[Any]
    messages: list[Message]
    record: GenerationRecord
    usage: Usage = field(default_factory=Usage)


async def generate(
    store: Store,
    history: GenerationHistory,
    provider: LLMProvider,
    context: ContextRecord,
    definition: ContextDefinition,
    request: GenerationInput,
) -> GenerationResult:
    """`definition` is the parsed `context.definition`. Raises InvalidGenerateRequest before
    calling the provider when the request options cannot apply to the Context."""
    planner = planner_for(
        definition,
        context.allow_generated_sql,
        context.dialect,
        context.timezone,
        request,
    )
    messages = [Message("user", user_message(request.question, request.clarification_answers))]
    record = GenerationRecord(
        context_id=context.id,
        context_version=context.version,
        question=request.question,
        clarification_answers=[a.model_dump() for a in request.clarification_answers],
        reference_time=request.reference_time.astimezone(UTC),
        provider=provider.name,
        model=provider.model,
        prompt_version=planner.prompt_version,
    )
    annotate(generation_id=str(record.id))
    started = time.monotonic()
    run = _Run(store, provider, context, definition, request, planner, messages, record)
    answer = _Answer("llm_error")
    failure: ToolSelectionError | None = None
    try:
        answer = await _answer_with_tools(run) or await _answer_with_planner(run)
        if answer.outcome == "ambiguous" and not _can_continue(run):
            answer = _Answer("unanswerable")
            _conclude(
                record,
                "unanswerable",
                "This request needs more clarification than the continuation limits allow. "
                "Split it into smaller requests and include the details already provided.",
            )
    except ToolSelectionError as exc:
        # Diagnostics and usage are recorded as for any other outcome. A failed selection or
        # invocation never falls back to generation.
        record.reason = f"{exc.code}: {exc}"
        failure = exc

    record.latency_ms = round((time.monotonic() - started) * 1000)
    record.attempts = run.usage.attempts
    record.input_tokens = run.usage.input_tokens
    record.output_tokens = run.usage.output_tokens
    # The Context is not held while the model answers, so it may have been deleted since.
    current_context = store.context_snapshot(context.id)
    if current_context is None:
        raise ContextDeleted(context.id)
    if current_context.version != record.context_version:
        _conclude(record, "failed", "Context changed. Start a new request.")
        failure = ToolSelectionError(409, "context_changed", record.reason)
    history.add(record)
    if failure is not None:
        failure.details = {**failure.details, "generation_id": str(record.id)}
        raise failure
    return GenerationResult(outcome=answer.outcome, record=record, errors=answer.errors)


async def _answer_with_tools(run: _Run) -> _Answer | None:
    """Reuses saved Tools and generates only the parts they leave uncovered. None when the
    planner should answer the whole question: no Tools to offer, or none fits any part."""
    record = run.record
    candidates = _offered_tools(run)
    if not candidates:
        return None
    record.prompt_version = PLAN_PROMPT_VERSION
    try:
        response = await run.provider.generate_structured(
            plan_prompt(candidates, run.context, run.request), run.messages, ToolPlanSelection
        )
    except LLMError as exc:
        run.usage.count(exc)
        record.reason = redact(f"LLM call failed: {exc}")
        return _Answer("llm_error")
    run.usage.count(response)
    selection = response.parsed
    record.tool_selection = selection.model_dump(mode="json")
    context = _unchanged_context(run)  # before paying for tasks that could not be used
    check_plan(selection)
    if selection.route == "generate":
        record.prompt_version += "+" + run.planner.prompt_version
        return None
    if selection.route == "plan":
        operations = invoke_plan(
            selection, candidates, run.store, context, run.request.reference_time
        )
        return await _complete_plan(run, operations, selection.generated_tasks)
    _conclude(record, selection.route, selection.reason)
    _clarify(record, selection.clarifications)
    return _Answer(selection.route)


def _offered_tools(run: _Run) -> list[ToolRecord]:
    """Enabled Tools the planner may select. Large catalogs are shortlisted by relevance;
    Tools left out cannot be selected. Metric options bypass saved Tools."""
    if run.request.options.any():
        return []
    enabled = [tool for tool in run.store.tool_snapshots(run.context.id) if tool.enabled]
    if not enabled:
        return []
    candidates, oversized = shortlist_tools(enabled, run.context, run.request)
    run.record.tool_catalog = {
        "total": len(enabled),
        "included": [t.name for t in candidates],
        "oversized": oversized,
    }
    return candidates


async def _complete_plan(
    run: _Run, operations: list[PlannedOperation], tasks: list[str]
) -> _Answer:
    """Adds the generated tasks to the invoked Tools. All steps succeed or the plan fails."""
    if tasks:
        drafts = await generate_remaining(
            tasks, run.provider, run.context, run.definition, run.request
        )
        run.record.prompt_version += "+" + run.planner.prompt_version
        for draft in drafts:
            run.usage.merge(draft.usage)
        # Recheck ALL selected Tools after generation; never mix snapshots. Invocation is
        # deterministic per Context and Tool version; generate() checks the Context last.
        _require_selected_tools_unchanged(operations, run.store)
        steps = list(enumerate(zip(tasks, drafts, strict=True), start=len(operations) + 1))
        failures = [(position, d) for position, (_, d) in steps if d.outcome != "ok"]
        if failures:
            return _failed_task(run.record, failures)
        operations = [
            *operations,
            *(_generated_step(position, task, draft) for position, (task, draft) in steps),
        ]
    run.record.operations = [step.model_dump(mode="json") for step in operations]
    run.record.status = "ok"
    return _Answer("ok")


def _generated_step(position: int, task: str, draft: DraftResult) -> PlannedDraftOperation:
    plan = draft.plan
    assert plan is not None and plan.operation is not None and plan.validation is not None
    return PlannedDraftOperation(
        id=step_id(position),
        task=task,
        source="metric" if plan.binding else "generated_sql",
        operation=plan.operation,
        validation=plan.validation,
        metric_binding=plan.binding,
        tool_suggestion=draft.suggestion,
    )


# The failure a plan reports when several of its tasks fail.
_FAILURE_PRIORITY: tuple[Outcome, ...] = ("llm_error", "invalid", "unanswerable", "ambiguous")


def _failed_task(record: GenerationRecord, failures: list[tuple[int, DraftResult]]) -> _Answer:
    """For ambiguity, only the first unresolved task's questions are kept. Follow-up answers
    replan the whole request; do not merge questions whose identical wording may refer to
    different tasks."""
    position, failed = min(failures, key=lambda item: _FAILURE_PRIORITY.index(item[1].outcome))
    _apply_draft(record, failed)
    if failed.outcome == "invalid":
        raise ToolSelectionError(
            422,
            "generation_invalid",
            "A generated step failed validation.",
            {
                "step_id": step_id(position),
                "validation_errors": [e.model_dump() for e in failed.errors],
            },
        )
    return _Answer(failed.outcome, failed.errors)


async def _answer_with_planner(run: _Run) -> _Answer:
    draft = await generate_draft(run.provider, run.planner, run.messages)
    run.usage.merge(draft.usage)
    _apply_draft(run.record, draft)
    return _Answer(draft.outcome, draft.errors)


def _can_continue(run: _Run) -> bool:
    """Whether answers to the recorded questions still fit a follow-up request."""
    answered, questions = run.request.clarification_answers, run.record.clarification_questions
    # Reserve at least one character per answer. Actual free-text length remains
    # checked by the UI and request schema; it cannot be known in advance.
    minimum_characters = continuation_characters(run.request.question, answered)
    minimum_characters += sum(len(q["question"]) + 1 for q in questions)
    return (
        len(answered) + len(questions) <= MAX_CLARIFICATION_ANSWERS
        and minimum_characters <= MAX_CONTINUATION_CHARACTERS
    )


def _unchanged_context(run: _Run) -> ContextRecord:
    current = run.store.context_snapshot(run.context.id)
    if current is None:
        raise ContextDeleted(run.context.id)
    if current.version != run.context.version:
        raise ToolSelectionError(409, "context_changed", "Context changed. Start a new request.")
    return current


def _require_selected_tools_unchanged(operations: list[PlannedOperation], store: Store) -> None:
    """Every selected Tool still exists (same id) at the version it was invoked with."""
    for step in operations:
        if not isinstance(step, PlannedToolOperation):
            continue
        unchanged_tool(
            store, step.selected_tool.id, step.selected_tool.version, {"step_id": step.id}
        )


def _conclude(record: GenerationRecord, status: str, reason: str | None) -> None:
    """A non-SQL answer: no operation, validation, suggestion or binding is kept."""
    record.status = status
    record.reason = reason
    record.operation = record.validation = record.tool_suggestion = None
    record.metric_binding = None
    record.operations = None
    record.clarification_questions = []


def _clarify(record: GenerationRecord, questions: list[LLMClarification]) -> None:
    record.clarification_questions = [
        {
            "id": f"{record.id}:{index}",
            "question": q.question,
            "options": list(dict.fromkeys(q.options)),
        }
        for index, q in enumerate(questions)
    ]


def _apply_draft(record: GenerationRecord, draft: DraftResult) -> None:
    _conclude(record, "ok" if draft.outcome == "ok" else "failed", draft.reason)
    if draft.outcome in {"ambiguous", "unanswerable"}:
        record.status = draft.outcome
        if draft.questions:
            _clarify(record, draft.questions)
        return
    if draft.plan is not None:
        record.operation = (
            draft.plan.operation.model_dump(mode="json") if draft.plan.operation else None
        )
        record.validation = (
            draft.plan.validation.model_dump(mode="json") if draft.plan.validation else None
        )
        record.metric_binding = draft.plan.binding.model_dump() if draft.plan.binding else None
    record.tool_suggestion = draft.suggestion.model_dump() if draft.suggestion else None
