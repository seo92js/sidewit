"""Saved Tool catalog and deterministic validation of each selected call."""

import json
import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict
from sqlglot.errors import SqlglotError

from sidewit.domain.dialect import to_sqlglot
from sidewit.domain.params import DATE_TYPES, element_type, is_array_type
from sidewit.generation.clarification import CLARIFICATION_INSTRUCTIONS
from sidewit.generation.dto import LLMParameter, LLMPeriodBounds
from sidewit.generation.parameters import convert_parameter
from sidewit.generation.periods import bind_periods
from sidewit.generation.planners import GenerationInput
from sidewit.sql import parse_sql
from sidewit.store import ContextRecord, Store, ToolRecord
from sidewit.tools.service import (
    InvalidArguments,
    Invocation,
    ToolDisabled,
    ToolInvalid,
    effective_status,
    invoke,
)
from sidewit.validation.input_schema import parameter_types, required_inputs
from sidewit.validation.periods import period_inputs

MAX_CATALOG_CHARS = 100_000


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_name: str
    parameters: list[LLMParameter]
    periods: list[LLMPeriodBounds]


class ToolSelectionError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details or {}


def selection_context(
    candidates: list[ToolRecord], context: ContextRecord, request: GenerationInput
) -> str:
    """Bounded catalog and local reference time for plan selection."""
    catalog = json.dumps(
        [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.input_schema,
                "operation": t.operation,
                "status": effective_status(t, context),
                "period_inputs": [
                    {"start": start, "end": end} for start, end in _period_inputs(t, context)
                ],
            }
            for t in candidates
        ],
        ensure_ascii=False,
    )
    if len(catalog) > MAX_CATALOG_CHARS:
        raise ToolSelectionError(
            422, "tool_catalog_too_large", "Tool catalog exceeds selection limits."
        )
    local_time = request.reference_time.astimezone(ZoneInfo(context.timezone)).isoformat()
    return (
        f"\nReference time: {local_time}\nTimezone: {context.timezone}"
        f"\nContext: {json.dumps(context.definition, ensure_ascii=False)}"
        f"\nTool catalog: {catalog}" + CLARIFICATION_INSTRUCTIONS
    )


def _period_inputs(tool: ToolRecord, context: ContextRecord) -> list[tuple[str, str]]:
    # Only required scalar inputs: an optional bound may be omitted, and a period is one range.
    required = required_inputs(tool.input_schema)
    dates = [
        n
        for n, kind in parameter_types(tool.input_schema).items()
        if kind in DATE_TYPES and n in required
    ]
    if len(dates) < 2:
        return []
    try:
        ast = parse_sql(tool.operation["statement"], to_sqlglot(context.dialect))[0]
    except (SqlglotError, RecursionError):
        return []
    return period_inputs(ast, dates) if ast is not None else []


def unchanged_tool(
    store: Store, tool_id: uuid.UUID, version: int, details: dict[str, Any] | None = None
) -> ToolRecord:
    """The stored Tool, provided it is still the version that was selected."""
    current = store.tool_snapshot(tool_id)
    if current is None or current.version != version:
        raise ToolSelectionError(
            409, "tool_changed", "Selected Tool changed. Start a new request.", details
        )
    return current


def invoke_selection(
    selection: ToolCall,
    candidates: list[ToolRecord],
    store: Store,
    context: ContextRecord,
    reference_time: datetime,
) -> tuple[Invocation, ToolRecord]:
    selected = next((t for t in candidates if t.name == selection.tool_name), None)
    if selected is None:
        raise ToolSelectionError(
            422, "invalid_tool_selection", "Selected Tool is not in this Context."
        )
    current = unchanged_tool(store, selected.id, selected.version)
    types = parameter_types(selected.input_schema)
    arguments: dict[str, Any] = {}
    for parameter in selection.parameters:
        kind = types.get(parameter.name)
        # An array input is written as one parameter per element, each with the item type.
        array = is_array_type(kind)
        if (
            kind is None
            or parameter.type != element_type(kind)
            or (not array and parameter.name in arguments)
        ):
            raise ToolSelectionError(
                422,
                "invalid_tool_arguments",
                "Selected Tool arguments have invalid names or types.",
            )
        value = convert_parameter(parameter.value, parameter.type)
        if array:
            arguments.setdefault(parameter.name, []).append(value)
        else:
            arguments[parameter.name] = value
    required = set(required_inputs(selected.input_schema))
    period_types = {name: kind for name, kind in types.items() if name in required}
    periods = bind_periods(selection.periods, period_types, reference_time, context.timezone)
    if periods.errors:
        raise ToolSelectionError(
            422,
            "invalid_tool_arguments",
            "Selected Tool periods do not match its date inputs.",
            {"tool": current.name, "errors": [issue.model_dump() for issue in periods.errors]},
        )
    arguments.update(periods.values)
    try:
        invocation = invoke(
            store, current, context, arguments, period_parameters=periods.parameters
        )
    except ToolDisabled as exc:
        raise ToolSelectionError(409, "tool_disabled", "Selected Tool is disabled.") from exc
    except ToolInvalid as exc:
        raise ToolSelectionError(
            409,
            "tool_invalid",
            "Selected Tool is incompatible with the current Context.",
            {
                "tool": current.name,
                "validation_errors": [issue.model_dump() for issue in exc.errors],
            },
        ) from exc
    except InvalidArguments as exc:
        raise ToolSelectionError(
            422,
            "invalid_tool_arguments",
            "Selected Tool arguments do not satisfy its contract.",
            {"tool": current.name, "errors": [issue.model_dump() for issue in exc.errors]},
        ) from exc
    return invocation, current
