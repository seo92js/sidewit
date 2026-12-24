import re
from datetime import datetime
from zoneinfo import ZoneInfo

from sidewit.domain.context import ContextDefinition, ContextField, Rule, metric_conditions
from sidewit.domain.dialect import Dialect, identifier
from sidewit.domain.issue import Issue
from sidewit.domain.metric import condition_sql, field_type
from sidewit.domain.params import DATE_TYPES, sql_literal
from sidewit.generation.clarification import CLARIFICATION_INSTRUCTIONS
from sidewit.generation.periods import PERIOD_KINDS, PERIOD_LIMITS
from sidewit.generation.prompts import template
from sidewit.postgres.functions import POSTGIS
from sidewit.sql import render_sql

PROMPT_VERSION = "generate_v12"
# Bookkeeping timestamps record row maintenance, not a business event, so they never make a
# period ambiguous. Matched on letters only: updated_at, updatedAt, updatedat (PostgreSQL's
# folding of an unquoted updatedAt) and LAST_MODIFIED_DATE are one naming habit. Abbreviations
# (upd_dt) are left to the model; a field description settles any name.
_BOOKKEEPING = re.compile(
    r"(updated?|modif(y|ied|ication)|deleted?|deletion|archived?|sync(ed)?)"
    r"(at|on|date|dt|time|stamp|ts|utc)*$"
)


def render_system_prompt(
    definition: ContextDefinition, dialect: Dialect, timezone: str, reference_time: datetime
) -> str:
    local = reference_time.astimezone(ZoneInfo(timezone))
    return template(PROMPT_VERSION).substitute(
        clarification_instructions=CLARIFICATION_INSTRUCTIONS,
        dialect=dialect,
        timezone=timezone,
        reference_time=local.isoformat(),
        reference_weekday=local.strftime("%A"),
        period_kinds=PERIOD_KINDS,
        period_limits=PERIOD_LIMITS,
        context=render_context(definition) + render_identifier_hints(definition, dialect),
    )


def render_context(definition: ContextDefinition) -> str:
    lines = [
        "## SQL function policy",
        "Use supported PostgreSQL query functions. Common examples: count, sum, avg, min, "
        "max, coalesce, lower, upper, length, substring, date_trunc, extract, row_number. "
        "Unknown/custom functions, dynamic SQL, administrative functions and file/sequence "
        "operations are forbidden.",
        "Supported spatial functions: "
        + (", ".join(sorted(POSTGIS)) if "postgis" in definition.sql_extensions else "none")
        + ".",
        "Schema-qualified functions and escape/Unicode string literals are forbidden. "
        "Use bound parameters for user values.",
        "",
        "## Resources",
    ]
    if not definition.resources:
        lines.append("(none)")
    for resource in definition.resources:
        lines.append(
            f"- {resource.name}" + (f": {resource.description}" if resource.description else "")
        )
        for field in resource.fields:
            attrs = [field.type]
            if field.primary_key:
                attrs.append("primary key")
            elif not field.nullable:
                attrs.append("not null")
            line = f"  - {field.name} ({', '.join(attrs)})"
            if field.description:
                line += f": {field.description}"
            if field.allowed_values:
                values = ", ".join(sql_literal(v) for v in field.allowed_values)
                line += f" Allowed values (exact): {values}."
            line += value_hints(field)
            lines.append(line)
        undescribed_dates = [f.name for f in resource.fields if _period_candidate(f)]
        if len(undescribed_dates) > 1:
            # A fact, not an instruction: when to ask is the system prompt's rule.
            lines.append(
                f"  {resource.name} dates with no documented period basis: "
                + ", ".join(undescribed_dates)
                + "."
            )

    lines.append("")
    lines.append("## Relations")
    lines.extend([f"- {r.from_} → {r.to}" for r in definition.relations] or ["(none)"])

    lines.append("")
    lines.append("## Business rules")
    lines.extend([_render_rule(r) for r in definition.rules] or ["(none)"])
    return "\n".join(lines)


def value_hints(field: ContextField) -> str:
    """Known values and aliases as facts on the field line (no template change)."""
    text = ""
    if field.known_values:
        values = ", ".join(sql_literal(v) for v in field.known_values)
        text += f" Known stored values (exact spelling; others may exist): {values}."
    if field.value_aliases:
        pairs = ", ".join(
            f"{sql_literal(a)} → {sql_literal(v)}" for a, v in field.value_aliases.items()
        )
        text += f" User wording → stored value: {pairs}."
    return text


HYBRID_PROMPT_VERSION = "hybrid_v7"


def render_hybrid_prompt(
    definition: ContextDefinition, dialect: Dialect, timezone: str, reference_time: datetime
) -> str:
    """generate_v12 (the SQL route) followed by the registered metrics and routing rules."""
    return render_system_prompt(definition, dialect, timezone, reference_time) + template(
        HYBRID_PROMPT_VERSION
    ).substitute(metrics=render_metrics(definition), period_kinds=PERIOD_KINDS)


def render_metrics(definition: ContextDefinition) -> str:
    lines: list[str] = []
    for metric in definition.metrics:
        aggregate = metric.aggregate
        target = "*" if aggregate.kind == "row_count" else aggregate.field
        function = {"row_count": "COUNT", "non_null_count": "COUNT"}.get(
            aggregate.kind, aggregate.kind.upper()
        )
        distinct = "DISTINCT " if aggregate.distinct else ""
        lines.append(f"- {metric.id}: {metric.description}")
        lines.append(f"  measure: {function}({distinct}{target}) over {metric.resource}")
        if metric.joins:
            joins = ", ".join(f"{j.from_} = {j.to}" for j in metric.joins)
            lines.append(f"  inner joins: {joins}")
        if fixed := metric_conditions(definition, metric):
            filters = " AND ".join(condition_sql(f.field, f) for f in fixed)
            lines.append(f"  fixed filters: {filters}")
        if metric.inputs:
            inputs = ", ".join(
                f"{i.name} ({i.type}): {i.field} {i.op} :{i.name}" for i in metric.inputs
            )
            lines.append(f"  inputs: {inputs}")
        if metric.group_by:
            lines.append(f"  group by: {', '.join(metric.group_by)}")
        if metric.time_fields:
            default = f" (default {metric.default_time_field})" if metric.default_time_field else ""
            lines.append(f"  period fields: {', '.join(metric.time_fields)}{default}")
    return "\n".join(lines) or "(none)"


def render_identifier_hints(definition: ContextDefinition, dialect: Dialect) -> str:
    """SQL spellings from the same quoting rules used by the metric compiler."""
    lines: list[str] = []
    for resource in definition.resources:
        table = identifier(resource.name)
        fields = [identifier(field.name) for field in resource.fields]
        if table.quoted or any(column.quoted for column in fields):
            table_sql = render_sql(table, dialect)
            lines.append(f"- Resource SQL: {table_sql}")
            lines.extend(
                f"  - Field SQL: {table_sql}.{render_sql(column, dialect)}" for column in fields
            )
    if not lines:
        return ""
    return (
        "\n\n## Exact SQL identifiers\n"
        "These resources or fields require quoting. Use these exact SQL spellings; "
        "with an alias, replace only the resource qualifier, keeping the field spelling.\n"
        + "\n".join(lines)
    )


def render_repair_message(
    errors: list[Issue],
    definition: ContextDefinition | None = None,
    dialect: Dialect = "postgresql",
) -> str:
    listed = "\n".join(
        f"- [{e.code}] {e.message}" + (f" (ref: {e.ref})" if e.ref else "") for e in errors
    )
    hints = ""
    if definition is not None and any(
        error.code in {"unknown_resource", "unknown_field"} for error in errors
    ):
        identifiers = render_identifier_hints(definition, dialect)
        if identifiers:
            hints = (
                "\n\nCheck identifier quoting before concluding that data is missing. "
                "PostgreSQL folds unquoted names to lowercase. A registered mixed-case name "
                "must retain its double quotes, for both tables and columns. "
                "Do not guess a replacement for a genuinely unknown name." + identifiers
            )
    return (
        "The SQL in your previous response failed SQL or request-parameter validation:\n"
        f"{listed}\n\n"
        "Return a corrected response for the same question, following every rule. "
        "If the data context cannot answer the question, return status `unanswerable` or "
        "`ambiguous` instead of guessing." + hints
    )


def _period_candidate(field: ContextField) -> bool:
    """An undescribed date/time field that could plausibly define a requested period."""
    return (
        not field.description
        and field_type(field) in DATE_TYPES
        and not _is_bookkeeping(field.name)
    )


def _is_bookkeeping(name: str) -> bool:
    return bool(_BOOKKEEPING.search(re.sub(r"[^a-z]", "", name.lower())))


def _render_rule(rule: Rule) -> str:
    """A rule's constant is appended so the model writes it as a literal, and where the
    condition belongs if it always applies."""
    line = f"- [{rule.id}] {rule.text}"
    if rule.condition is not None:
        condition = condition_sql(rule.condition.field, rule.condition)
        line += f" (fixed: {condition}; always a SQL literal, never an input)"
    if rule.always and rule.condition is not None:
        resource = rule.condition.field.partition(".")[0]
        line += (
            f" (required: every SELECT that reads {resource}, subqueries included, has this as its "
            "own AND condition in its WHERE, or, for a table that an outer join adds, in that ON. "
            "A question about the rows it leaves out is unanswerable.)"
        )
    return line
