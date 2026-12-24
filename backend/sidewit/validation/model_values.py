"""Values the model wrote (SPEC §7.3): in generated SQL, metric inputs and saved Tool calls chosen
by Generate. Direct Tool invocation binds exactly what the caller sends.

- User wording that a field maps with `value_aliases` is replaced with the stored value, before
  validation. Every replacement is reported as a `value_alias_applied` warning.
- Text that is neither in the request nor in the Context was translated, reworded or guessed by
  the model. The query is valid but may match nothing, so it is reported as a
  `value_not_in_request` warning.
"""

import re
from collections import Counter
from collections.abc import Iterable
from typing import Any

from sqlglot import exp

from sidewit.domain.context import ContextDefinition, registered_constants, value_key
from sidewit.domain.dialect import Dialect
from sidewit.domain.issue import Issue
from sidewit.domain.params import InputType
from sidewit.sql import parse_query
from sidewit.validation.request_literals import documented_texts, mentioned
from sidewit.validation.sql_validator import (
    OperationAnalysis,
    ValidationResult,
    analyze_sql_operation,
)


def settle_model_values(
    statement: str,
    dialect: Dialect,
    definition: ContextDefinition,
    parameter_types: dict[str, InputType],
    parameters: dict[str, Any],
    request_text: str,
    *,
    documented: Iterable[str] = (),
    wrote_statement: bool = False,
) -> tuple[dict[str, Any], list[Issue]]:
    """`parameters` with aliased values replaced, and the warnings. `parameters` holds only what
    the model bound. `documented`: more texts it was shown, besides the Context.
    `wrote_statement`: the statement's constants are the model's too."""
    if not parameters and not wrote_statement:
        return parameters, []
    analysis = analyze_sql_operation(statement, dialect, definition, parameter_types)
    settled, warnings = _apply_aliases(statement, dialect, definition, parameters, analysis)
    sources = _sources([request_text, *_context_texts(definition), *documented])
    written = [
        (node.this, f"{node.this!r} compared with {ref}", ref)
        for node, ref in analysis.compared_text
        if wrote_statement and isinstance(node, exp.Literal)
    ]
    compared = {n.name for n, _ in analysis.compared_text if isinstance(n, exp.Placeholder)}
    for name, value in settled.items():
        if name in compared:
            items = value if isinstance(value, list) else [value]
            written += [(item, f"Parameter '{name}': {item!r}", name) for item in items]
    # The same constant may be compared with a field more than once.
    for text, label, ref in dict.fromkeys(written):
        if isinstance(text, str) and not _in_sources(text, sources):
            warnings.append(
                Issue(
                    code="value_not_in_request",
                    message=f"{label} is neither in the request nor in the Context. The model may "
                    "have translated or guessed it; check how the value is stored.",
                    ref=ref,
                )
            )
    return settled, warnings


# sources ------------------------------------------------------------------------------


def _context_texts(definition: ContextDefinition) -> list[str]:
    """Where the Context spells values: prose, listed values and registered constants."""
    fields = [field for resource in definition.resources for field in resource.fields]
    values = [
        *(value for field in fields for value in field.allowed_values),
        *(value for field in fields for value in field.known_values),
        *(value for field in fields for value in field.value_aliases.values()),
        *(constant.value for constant in registered_constants(definition)),
    ]
    return [
        *documented_texts(definition),
        *(metric.description for metric in definition.metrics),
        *(value for value in values if isinstance(value, str)),
    ]


def _sources(texts: Iterable[str]) -> str:
    # A key has no line break, so no value matches across two texts.
    return "\n".join(value_key(text) for text in texts)


def _in_sources(value: str, sources: str) -> bool:
    """Whether `value`, or each part of it as a LIKE pattern or as array text ('{A,B}'), is
    written in the sources. Text without letters (codes, '2026-03') is not judged: it is often a
    number or date in another notation."""
    if mentioned(value_key(value), sources):
        return True
    separators = r'[%{},"]' if value.startswith("{") else "%"
    parts = re.split(separators, value.replace("\\", ""))
    return all(
        mentioned(value_key(part), sources) for part in parts if any(c.isalpha() for c in part)
    )


# aliases ------------------------------------------------------------------------------


def _apply_aliases(
    statement: str,
    dialect: Dialect,
    definition: ContextDefinition,
    parameters: dict[str, Any],
    analysis: OperationAnalysis,
) -> tuple[dict[str, Any], list[Issue]]:
    """A value is replaced only when every field its parameter is compared with agrees on the
    target."""
    aliases = {
        (resource.name, field.name): {value_key(a): v for a, v in field.value_aliases.items()}
        for resource in definition.resources
        for field in resource.fields
        if field.value_aliases
    }
    if not aliases or not analysis.parameter_fields:
        return parameters, []
    uses = _value_uses(statement, dialect)
    result = dict(parameters)
    warnings: list[Issue] = []
    for name, value in parameters.items():
        refs = sorted(analysis.parameter_fields.get(name, ()))
        # Only a parameter whose every use is an (in)equality with aliased fields: a value
        # also used in LIKE, a projection or an unaliased comparison keeps its spelling.
        if (
            not refs
            or any(ref not in aliases for ref in refs)
            or analysis.parameter_compared.get(name, 0) != uses.get(name, 0)
        ):
            continue
        maps = [(ref, aliases[ref]) for ref in refs]
        if isinstance(value, list):
            result[name] = [_stored(name, item, maps, warnings) for item in value]
        else:
            result[name] = _stored(name, value, maps, warnings)
    return result, warnings


def _value_uses(statement: str, dialect: Dialect) -> Counter[str]:
    """Occurrences of each placeholder, not counting null tests (`CAST(:x AS text) IS NULL`
    guards an optional input without using its value)."""
    uses: Counter[str] = Counter()
    for node in parse_query(statement, dialect).tree.find_all(exp.Placeholder):
        outer: exp.Expression = node
        while isinstance(outer.parent, exp.Cast | exp.Paren):
            outer = outer.parent
        parent = outer.parent
        if isinstance(parent, exp.Is) and isinstance(parent.expression, exp.Null):
            continue
        uses[node.name] += 1
    return uses


def _stored(
    name: str,
    item: Any,
    maps: list[tuple[tuple[str, str], dict[str, str]]],
    warnings: list[Issue],
) -> Any:
    if not isinstance(item, str):
        return item
    targets = {mapping.get(value_key(item)) for _, mapping in maps}
    if len(targets) != 1 or None in targets:
        return item
    target = targets.pop()
    fields = ", ".join(".".join(ref) for ref, _ in maps)
    warnings.append(
        Issue(
            code="value_alias_applied",
            message=f"Parameter '{name}': {item!r} was replaced with the stored value "
            f"{target!r} (alias on {fields}).",
            ref=name,
        )
    )
    return target


def with_warnings(validation: ValidationResult, warnings: list[Issue]) -> ValidationResult:
    if not warnings:
        return validation
    return validation.model_copy(update={"warnings": [*warnings, *validation.warnings]})
