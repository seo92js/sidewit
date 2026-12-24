"""The parameter contract: declared and used placeholders, null guards for optional
inputs, array inputs and placeholders hidden in string literals."""

import re
from collections.abc import Iterator

from sqlglot import exp

from sidewit.domain.issue import Issue
from sidewit.domain.params import (
    PARAM_NAME_PATTERN,
    is_array_type,
    value_matches_type,
)
from sidewit.sql import Query
from sidewit.validation.checks.base import _MISSING, ValidatorBase

# A `:name` inside a string literal, e.g. INTERVAL ':days days'. The lookbehind skips
# `::casts` and words such as 'env:prod'.
_LITERAL_PLACEHOLDER = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")
_TIME_TYPES = (*exp.DataType.TEMPORAL_TYPES, exp.DataType.Type.INTERVAL)


class ParameterChecks(ValidatorBase):
    # parameters -----------------------------------------------------------------------

    def _check_parameters(self, query: Query) -> None:
        self.checks.append("parameters")
        ast = query.tree
        used: set[str] = set()
        for placeholder in sorted(query.placeholders):
            name = placeholder[1:]
            if not placeholder.startswith(":"):
                self._error(
                    "unsupported_placeholder_style",
                    f"Placeholder '{placeholder}' is not supported; use named ':name' "
                    "placeholders.",
                    placeholder,
                )
            elif not PARAM_NAME_PATTERN.match(name):
                self._error(
                    "unsupported_placeholder_style",
                    f"Placeholder ':{name}' must match {PARAM_NAME_PATTERN.pattern}.",
                    name,
                )
            else:
                used.add(name)

        for name in sorted(used - self.declared.keys()):
            self._error(
                "undeclared_parameter",
                f"Placeholder ':{name}' has no declared parameter.",
                name,
            )
        for name in sorted(self.declared.keys() - used):
            self._error(
                "unused_parameter",
                f"Parameter '{name}' is declared but not used in the statement.",
                name,
            )
        self._check_null_guards(ast)
        self._check_array_parameters(ast)

        if self.values is None:
            return
        for name in sorted(self.values.keys() - self.declared.keys()):
            self._error("undeclared_parameter", f"Value given for undeclared '{name}'.", name)
        for name, param_type in sorted(self.declared.items()):
            value = self.values.get(name, _MISSING)
            if value is _MISSING:
                self._error("parameter_type_mismatch", f"No value for parameter '{name}'.", name)
            elif value is None and name in self.policy.nullable_parameters:
                continue
            elif not value_matches_type(value, param_type):
                self._error(
                    "parameter_type_mismatch",
                    f"Value {value!r} for '{name}' is not a valid {param_type}.",
                    name,
                )

    def _check_null_guards(self, ast: exp.Expression) -> None:
        """An omitted optional input is null; outside a guard it would silently turn its
        condition unknown. A guard is `(:x IS NULL OR <condition using :x> OR ...)` as its own
        AND condition of WHERE, HAVING, JOIN ON or FILTER, so omission drops exactly the
        conditions on the input."""
        nullable = self.policy.nullable_parameters & self.declared.keys()
        if not nullable:
            return
        self.checks.append("null_guards")
        guarded: set[int] = set()  # placeholders
        untyped: set[str] = set()
        for condition in _and_conditions(ast):
            tests: list[exp.Placeholder] = []
            used: list[set[str]] = []  # by each of the other conditions
            for alternative in _operands(condition, exp.Or):
                tested = _null_tested(alternative)
                if tested is not None and not alternative.args.get("negate"):
                    tests.append(tested)
                else:
                    used.append({p.this for p in _placeholders(alternative)})
            for test in tests:
                if not used or not all(test.this in names for names in used):
                    continue
                guarded |= {id(p) for p in _placeholders(condition) if p.this == test.this}
                if not isinstance(test.find_ancestor(exp.Cast, exp.Is), exp.Cast):
                    untyped.add(test.this)
        unguarded = {
            p.this for p in _placeholders(ast) if p.this in nullable and id(p) not in guarded
        }
        for name in sorted(unguarded):
            self._error(
                "optional_input_unguarded",
                f"Optional input ':{name}' has no default, so omitting it binds NULL. Use it only "
                f"inside a guard such as `(CAST(:{name} AS text) IS NULL OR column = :{name})`, "
                "written as its own AND condition of WHERE, HAVING, JOIN ON or FILTER.",
                name,
            )
        for name in sorted(untyped & nullable):
            self.warnings.append(
                Issue(
                    code="untyped_null_guard",
                    message=f"Cast ':{name}' in its IS NULL test, e.g. CAST(:{name} AS text). "
                    "Drivers that send each occurrence separately cannot infer an uncast "
                    "parameter's type there.",
                    ref=name,
                )
            )

    def _check_array_parameters(self, ast: exp.Expression) -> None:
        """Array inputs are compared element-wise only: `field = ANY(:xs)` or
        `field <> ALL(:xs)`, optionally cast to an array type, or tested by a null guard."""
        arrays = {name for name, kind in self.declared.items() if is_array_type(kind)}
        if not arrays:
            return
        self.checks.append("array_parameters")
        tested = {id(_null_tested(test)) for test in ast.find_all(exp.Is)}
        reported: set[str] = set()
        for placeholder in ast.find_all(exp.Placeholder):
            name = placeholder.this
            if name not in arrays or name in reported:
                continue
            if id(placeholder) in tested or _array_comparison(placeholder):
                continue
            reported.add(name)
            hint = (
                f"`field IN (:{name})` compares with one array value; write `field = ANY(:{name})`."
                if isinstance(placeholder.parent, exp.In)
                else f"Use it only as `field = ANY(:{name})` or `field <> ALL(:{name})`."
            )
            self._error("array_input_misused", f"Array input ':{name}' is misused. {hint}", name)

    # placeholder_safety ---------------------------------------------------------------

    def _check_placeholder_safety(self, ast: exp.Expression) -> None:
        """A `:name` in a string is text, as in `'{"active":true}'`. It was meant as a
        placeholder if a parameter has that name, if the string is nothing else, or if it is
        read as a date, time or interval, which have no such text."""
        self.checks.append("placeholder_safety")
        for literal in ast.find_all(exp.Literal):
            if not literal.is_string:
                continue
            cast = literal.parent
            timed = isinstance(cast, exp.Cast) and cast.to.is_type(*_TIME_TYPES)
            for match in _LITERAL_PLACEHOLDER.finditer(literal.this):
                if not (timed or match[1] in self.declared or match[0] == literal.this):
                    continue
                self._error(
                    "placeholder_in_literal",
                    f"Placeholder ':{match[1]}' inside string literal '{literal.this}' "
                    "will not be bound.",
                    match[1],
                )


def _placeholders(node: exp.Expression) -> Iterator[exp.Placeholder]:
    return node.find_all(exp.Placeholder)


def _and_conditions(ast: exp.Expression) -> Iterator[exp.Expression]:
    """The conditions that WHERE, HAVING, JOIN ON and FILTER (WHERE ...) join by AND."""
    for clause in ast.find_all(exp.Where, exp.Having, exp.Join):
        condition = clause.args.get("on") if isinstance(clause, exp.Join) else clause.this
        if condition is not None:
            yield from _operands(condition, exp.And)


def _operands(node: exp.Expression, connector: type[exp.Connector]) -> Iterator[exp.Expression]:
    node = node.unnest()
    if isinstance(node, connector):
        yield from _operands(node.this, connector)
        yield from _operands(node.expression, connector)
    else:
        yield node


def _null_tested(node: exp.Expression) -> exp.Placeholder | None:
    """`:x` of `:x IS [NOT] NULL`, also with a cast: `CAST(:x AS text) IS NULL`."""
    if not isinstance(node, exp.Is) or not isinstance(node.expression, exp.Null):
        return None
    subject = node.this
    while isinstance(subject, exp.Paren | exp.Cast):
        subject = subject.this
    return subject if isinstance(subject, exp.Placeholder) else None


def _array_comparison(placeholder: exp.Placeholder) -> bool:
    """`field = ANY(:xs)` / `= SOME(:xs)` or `field <> ALL(:xs)`, with the array optionally
    cast to an array type."""
    operand: exp.Expression = placeholder
    if (
        isinstance(operand.parent, exp.Cast)
        and operand.arg_key == "this"
        and operand.parent.to.is_type(exp.DataType.Type.ARRAY)
    ):
        operand = operand.parent
    while isinstance(operand.parent, exp.Paren):
        operand = operand.parent
    quantifier = operand.parent
    if isinstance(quantifier, exp.Any):
        return isinstance(quantifier.parent, exp.EQ)
    return isinstance(quantifier, exp.All) and isinstance(quantifier.parent, exp.NEQ)
