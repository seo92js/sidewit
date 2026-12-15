"""Saved Tool catalog and deterministic validation of each selected call."""

import json
import uuid
from datetime import datetime
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict
from sqlglot.errors import SqlglotError

from sidewit.domain.dialect import Dialect, to_sqlglot
from sidewit.domain.issue import Issue
from sidewit.domain.params import DATE_TYPES, element_type, is_array_type
from sidewit.generation.clarification import CLARIFICATION_INSTRUCTIONS
from sidewit.generation.dto import LLMParameter, LLMPeriodBounds
from sidewit.generation.parameters import convert_parameter
from sidewit.generation.periods import bind_periods
from sidewit.generation.planners import GenerationInput
from sidewit.generation.tool_ranking import rank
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
from sidewit.validation.value_aliases import apply_value_aliases, with_warnings

# Characters of catalog JSON sent to the planner; larger catalogs are shortlisted.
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


def _catalog_entry(tool: ToolRecord, context: ContextRecord) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": tool.description,
        "input_schema": tool.input_schema,
        "operation": tool.operation,
        "status": effective_status(tool, context),
        "period_inputs": [
            {"start": start, "end": end} for start, end in _period_inputs(tool, context)
        ],
    }


def _search_text(tool: ToolRecord) -> str:
    """What a request is matched against: name, description, inputs and the saved SQL."""
    parts = [tool.name.replace("_", " "), tool.description, tool.description]
    properties = tool.input_schema.get("properties", {})
    for name, prop in properties.items() if isinstance(properties, dict) else []:
        parts.append(name.replace("_", " "))
        if isinstance(prop, dict):
            parts.append(str(prop.get("description", "")))
            items = prop.get("items")
            for spec in (prop, items if isinstance(items, dict) else {}):
                if isinstance(spec.get("enum"), list):
                    parts.extend(str(value) for value in spec["enum"])
    parts.append(str(tool.operation.get("statement", "")))
    return "\n".join(parts)


def shortlist_tools(
    candidates: list[ToolRecord], context: ContextRecord, request: GenerationInput
) -> tuple[list[ToolRecord], list[str]]:
    """The Tools sent to the planner, in catalog order. All of them when the catalog fits
    MAX_CATALOG_CHARS; otherwise the most relevant to the request that fit, each in full
    (SQL included). A Tool left out cannot be selected; its part is generated instead.
    Also returns the names of Tools too large to ever fit, so the record can show them."""
    sizes = [
        len(json.dumps(_catalog_entry(tool, context), ensure_ascii=False)) for tool in candidates
    ]
    oversized = [
        tool.name
        for tool, size in zip(candidates, sizes, strict=True)
        if 2 + size > MAX_CATALOG_CHARS
    ]
    # json.dumps of a list: brackets plus ", " between entries.
    if 2 + sum(sizes) + 2 * max(len(sizes) - 1, 0) <= MAX_CATALOG_CHARS:
        return list(candidates), oversized
    order = rank(request.intent, [_search_text(tool) for tool in candidates])
    chosen: set[int] = set()
    used = 2
    for index in order:
        cost = sizes[index] + (2 if chosen else 0)
        if used + cost <= MAX_CATALOG_CHARS:
            chosen.add(index)
            used += cost
    return [tool for index, tool in enumerate(candidates) if index in chosen], oversized


def selection_context(
    candidates: list[ToolRecord], context: ContextRecord, request: GenerationInput
) -> str:
    """Catalog (already shortlisted) and local reference time for plan selection."""
    catalog = json.dumps([_catalog_entry(tool, context) for tool in candidates], ensure_ascii=False)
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
    return list(_statement_periods(tool.operation["statement"], context.dialect, tuple(dates)))


@lru_cache(maxsize=1024)
def _statement_periods(
    statement: str, dialect: Dialect, dates: tuple[str, ...]
) -> tuple[tuple[str, str], ...]:
    # Cached: every Generate sizes and serializes each Tool's catalog entry.
    try:
        ast = parse_sql(statement, to_sqlglot(dialect))[0]
    except (SqlglotError, RecursionError):
        return ()
    return tuple(period_inputs(ast, list(dates))) if ast is not None else ()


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
    # Only the pairs the catalog advertised: any two date inputs would let the model pair
    # bounds of different columns, e.g. (ordered_from, paid_to), and widen the window.
    listed = set(_period_inputs(current, context))
    unlisted = [
        Issue(
            code="period_invalid",
            message=f"'{item.start}'/'{item.end}' is not one of this Tool's period_inputs.",
            ref=item.start,
        )
        for item in selection.periods
        if (item.start, item.end) not in listed
    ]
    if unlisted:
        raise ToolSelectionError(
            422,
            "invalid_tool_arguments",
            "Selected Tool periods do not match its period_inputs.",
            {"tool": current.name, "errors": [issue.model_dump() for issue in unlisted]},
        )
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
    # Values the model wrote take the Context's stored spelling (direct invoke does not).
    arguments, alias_warnings = apply_value_aliases(
        current.operation["statement"],
        context.dialect,
        store.definition(context),
        types,
        arguments,
    )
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
    if alias_warnings:
        invocation = invocation._replace(
            validation=with_warnings(invocation.validation, alias_warnings)
        )
    return invocation, current
