"""Context value aliases (SPEC §7.3): user wording the model bound -> the stored value.

Applied only to values the model wrote (generated SQL, metric inputs and saved Tool calls
chosen by Generate), before validation. Direct Tool invocation binds exactly what the caller
sends. Every replacement is reported as a `value_alias_applied` warning.
"""

from collections import Counter
from typing import Any

from sqlglot import exp
from sqlglot.errors import SqlglotError

from sidewit.domain.context import ContextDefinition, value_key
from sidewit.domain.dialect import Dialect, to_sqlglot
from sidewit.domain.issue import Issue
from sidewit.domain.params import InputType
from sidewit.sql import parse_sql
from sidewit.validation.sql_validator import ValidationResult, analyze_sql_operation


def apply_value_aliases(
    statement: str,
    dialect: Dialect,
    definition: ContextDefinition,
    parameter_types: dict[str, InputType],
    parameters: dict[str, Any],
) -> tuple[dict[str, Any], list[Issue]]:
    """Parameters with aliased values replaced, and one warning per replacement. A value is
    replaced only when every field its parameter is compared with agrees on the target."""
    aliases = {
        (resource.name, field.name): {value_key(a): v for a, v in field.value_aliases.items()}
        for resource in definition.resources
        for field in resource.fields
        if field.value_aliases
    }
    if not aliases or not parameters:
        return parameters, []
    analysis = analyze_sql_operation(statement, dialect, definition, parameter_types)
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
    try:
        statements = [st for st in parse_sql(statement, to_sqlglot(dialect)) if st]
    except (SqlglotError, RecursionError):
        return Counter()
    uses: Counter[str] = Counter()
    for tree in statements:
        for node in tree.find_all(exp.Placeholder):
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
