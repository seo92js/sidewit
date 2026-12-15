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
from sidewit.validation.checks.base import _MISSING, ValidatorBase

# A `:name` inside a string literal, e.g. INTERVAL ':days days'. The lookbehind skips
# `::casts` and words such as 'env:prod'.
_LITERAL_PLACEHOLDER = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")


class ParameterChecks(ValidatorBase):
    # parameters -----------------------------------------------------------------------

    def _check_parameters(self, ast: exp.Expression) -> None:
        self.checks.append("parameters")
        used: set[str] = set()
        for node in ast.find_all(exp.Placeholder, exp.Parameter):
            name = node.this if isinstance(node, exp.Placeholder) else None
            if not isinstance(name, str) or not name:
                self._error(
                    "unsupported_placeholder_style",
                    f"Placeholder '{node.sql(dialect=self.dialect)}' is not supported; "
                    "use named ':name' placeholders.",
                    node.sql(dialect=self.dialect),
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
        condition unknown. A guard is `(:x IS NULL OR <condition using :x>)` as a top-level
        conjunct of WHERE, HAVING, JOIN ON or FILTER, so omission drops exactly that
        condition."""
        nullable = self.policy.nullable_parameters & self.declared.keys()
        if not nullable:
            return
        self.checks.append("null_guards")
        placeholders = [p for p in ast.find_all(exp.Placeholder) if p.this in nullable]
        guards: dict[str, set[int]] = {}
        tests: set[int] = set()
        untyped: set[str] = set()
        for placeholder in placeholders:
            found = _null_test(placeholder)
            condition = _guard_condition(found[0]) if found is not None else None
            if condition is None or not any(
                p.this == placeholder.this for p in condition.find_all(exp.Placeholder)
            ):
                continue
            guards.setdefault(placeholder.this, set()).add(id(condition))
            tests.add(id(placeholder))
            if found is not None and not found[1]:
                untyped.add(placeholder.this)
        reported: set[str] = set()
        for placeholder in placeholders:
            name = placeholder.this
            if id(placeholder) in tests or name in reported:
                continue
            if any(id(node) in guards.get(name, ()) for node in _ancestors(placeholder)):
                continue
            reported.add(name)
            self._error(
                "optional_input_unguarded",
                f"Optional input ':{name}' has no default, so omitting it binds NULL. Use it only "
                f"inside a guard such as `(CAST(:{name} AS text) IS NULL OR column = :{name})`, "
                "written as its own AND condition of WHERE, HAVING, JOIN ON or FILTER.",
                name,
            )
        for name in sorted(untyped):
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
        reported: set[str] = set()
        for placeholder in ast.find_all(exp.Placeholder):
            name = placeholder.this
            if name not in arrays or name in reported:
                continue
            if _null_test(placeholder) is not None or _array_comparison(placeholder):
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
        self.checks.append("placeholder_safety")
        # N'...' is a string too; SQLGlot gives it its own node.
        for literal in ast.find_all(exp.Literal, exp.National):
            if isinstance(literal, exp.Literal) and not literal.is_string:
                continue
            for match in _LITERAL_PLACEHOLDER.finditer(literal.this):
                self._error(
                    "placeholder_in_literal",
                    f"Placeholder ':{match.group(1)}' inside string literal '{literal.this}' "
                    "will not be bound.",
                    match.group(1),
                )


def _ancestors(node: exp.Expression) -> Iterator[exp.Expression]:
    parent = node.parent
    while parent is not None:
        yield parent
        parent = parent.parent


def _null_test(placeholder: exp.Placeholder) -> tuple[exp.Is, bool] | None:
    """The `:x IS NULL` or `CAST(:x AS t) IS NULL` test whose subject is this placeholder,
    and whether the parameter is cast there."""
    subject: exp.Expression = placeholder
    typed = False
    if isinstance(subject.parent, exp.Cast) and subject.arg_key == "this":
        subject, typed = subject.parent, True
    test = subject.parent
    if (
        isinstance(test, exp.Is)
        and subject.arg_key == "this"
        and isinstance(test.expression, exp.Null)
    ):
        return test, typed
    return None


def _guard_condition(test: exp.Is) -> exp.Expression | None:
    """For `(<test> OR <condition>)` written as a top-level conjunct of WHERE, HAVING,
    JOIN ON or FILTER (WHERE ...), the condition the test guards."""
    operand: exp.Expression = test
    while isinstance(operand.parent, exp.Paren):
        operand = operand.parent
    disjunction = operand.parent
    if not isinstance(disjunction, exp.Or) or not _top_level_conjunct(disjunction):
        return None
    return disjunction.expression if operand is disjunction.this else disjunction.this


def _top_level_conjunct(node: exp.Expression) -> bool:
    while isinstance(node.parent, exp.Paren | exp.And):
        node = node.parent
    parent = node.parent
    return isinstance(parent, exp.Where | exp.Having) or (
        isinstance(parent, exp.Join) and parent.args.get("on") is node
    )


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
    if isinstance(quantifier, exp.Any | exp.All) and operand.arg_key == "this":
        kind = "ALL" if isinstance(quantifier, exp.All) else "ANY"
    elif (
        isinstance(quantifier, exp.Anonymous)
        and quantifier.name.upper() in {"ANY", "SOME", "ALL"}
        and len(quantifier.expressions) == 1
    ):
        kind = "ALL" if quantifier.name.upper() == "ALL" else "ANY"
    else:
        return False
    comparison = quantifier.parent
    if quantifier.arg_key != "expression":
        return False
    return isinstance(comparison, exp.EQ) if kind == "ANY" else isinstance(comparison, exp.NEQ)
