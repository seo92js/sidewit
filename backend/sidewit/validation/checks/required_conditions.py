"""Rule conditions that always apply: SQL may read their resource only as if through a view
that has the condition."""

from dataclasses import dataclass, replace
from typing import Any

from sqlglot import exp
from sqlglot.optimizer.scope import Scope

from sidewit.domain.context import ContextField
from sidewit.domain.dialect import identifier, unbounded_text
from sidewit.domain.metric import Comparison, FixedCondition, condition_sql, constant_meets
from sidewit.domain.params import matches_allowed_value
from sidewit.sql import render_sql
from sidewit.validation.checks.base import _MISSING
from sidewit.validation.checks.values import ValueChecks
from sidewit.validation.comparisons import FLIPPED, NEGATED, comparisons
from sidewit.validation.sql_analysis import unwrap_preserving
from sidewit.validation.sql_values import ValueOrigin

_STRICT = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.In, exp.Between)
_NULL_SAFE = (exp.NullSafeEQ, exp.NullSafeNEQ)


@dataclass(frozen=True)
class _Read:
    """A table in FROM, and a condition on one of its fields to prove of its rows."""

    scope: Scope
    table: exp.Table
    field: ContextField
    condition: FixedCondition
    # Whether the values given for parameters count. The same SQL can be run with others.
    with_values: bool = False

    def proving(self, op: Comparison, value: Any, with_values: bool = False) -> "_Read":
        condition = self.condition.model_copy(update={"op": op, "value": value})
        return replace(self, condition=condition, with_values=with_values)


class RequiredConditionChecks(ValueChecks):
    def _check_required_conditions(self, ast: exp.Expression) -> None:
        if not self.required:
            return
        self.checks.append("required_conditions")
        for table in ast.find_all(exp.Table):
            scope = self.analysis.scope_of(table)
            if not isinstance(table.this, exp.Identifier) or scope is None:
                continue
            if isinstance(self.analysis.selected(scope).get(table.alias_or_name), Scope):
                continue  # the name of a CTE, whose own reads are checked
            for field, rule in self.required.get(table.name, []):
                self._check_read(_Read(scope, table, field, rule.condition), rule.id)

    def _check_read(self, read: _Read, rule: str) -> None:
        """The condition belongs in the SELECT that reads the table: a filter further out
        comes after this SELECT has counted, ranked or limited the rows. For the same reason it
        belongs in the ON of an outer join that adds the table: `customers c LEFT JOIN orders o
        ON ... WHERE o.deleted_at IS NULL` loses the customers whose orders are all deleted."""
        required = read.condition
        resource, alias = read.table.name, read.table.alias_or_name
        column = exp.Column(this=identifier(read.field.name), table=identifier(alias))
        sql = condition_sql(render_sql(column, self.dialect), required)
        conditions, nulls = self.analysis.row_conditions(read.scope, alias)

        excluded = read.proving(NEGATED[required.op], required.value, with_values=True)
        if any(self._proves(excluded, c) for c, after_nulls in conditions if not after_nulls):
            self._error(
                "required_condition_conflict",
                f"This SELECT reads only {resource} rows that rule {rule} always leaves out "
                f"(`{sql}`), so it can never find any.",
                f"{resource}.{read.field.name}",
            )
            return
        exists = read.proving("!=", None)
        if any(
            self._proves(read, condition) and (not after_nulls or self._proves(exists, condition))
            for condition, after_nulls in conditions
        ):
            return
        place = (
            f"the ON of the outer join that adds {alias}, or for a FULL JOIN to a subquery that "
            "reads the table"
            if nulls
            else "the WHERE of that SELECT"
        )
        self._error(
            "required_condition_missing",
            f"Every SELECT that reads {resource} needs the condition `{sql}` (rule {rule}). Add "
            f"it as its own AND condition to {place}.",
            f"{resource}.{read.field.name}",
        )

    def _proves(self, read: _Read, node: exp.Expression, negated: bool = False) -> bool:
        """Whether every row for which `node` is true (`negated`: false) meets the condition."""
        self.analysis.budget.consume()
        node = node.unnest()
        if isinstance(node, exp.Not):
            return self._proves(read, node.this, not negated)
        if isinstance(node, exp.And | exp.Or):
            sides = (self._proves(read, side, negated) for side in (node.this, node.expression))
            return all(sides) if isinstance(node, exp.Or) != negated else any(sides)
        if isinstance(node, exp.Column):  # a boolean column by itself
            return self._reads(read, node) and _meets(read, "=", not negated)
        if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null | exp.Boolean):
            op = "=" if negated == bool(node.args.get("negate")) else "!="
            constant = node.expression.this if isinstance(node.expression, exp.Boolean) else None
            return self._reads(read, node.this) and _meets(read, op, constant)
        if isinstance(node, (*_STRICT, *_NULL_SAFE)):
            return self._comparison_proves(read, node, negated)
        return False

    def _comparison_proves(self, read: _Read, node: exp.Expression, negated: bool) -> bool:
        if isinstance(node.this.unnest(), exp.Tuple):
            return False  # `(a, b) <> (1, 2)` says nothing about `a`
        if negated and node.args.get("query") is not None:
            return False  # NOT IN of a query without rows is true of every row
        # Of `x IN (a, b)` and `x NOT BETWEEN a AND b` any part may be the true one; of
        # `x NOT IN (a, b)` and `x BETWEEN a AND b` all are.
        every = isinstance(node, exp.In) != negated or bool(node.args.get("symmetric"))
        proofs = [
            any(
                self._reads(read, column) and self._value_proves(read, node, op, value, negated)
                for column, op, value in (
                    (pair.left, pair.op, pair.right),
                    (pair.right, FLIPPED[pair.op], pair.left),
                )
            )
            for pair in comparisons(node)
        ]
        return all(proofs) if every else any(proofs)

    def _value_proves(
        self, read: _Read, node: exp.Expression, op: Comparison, value: Any, negated: bool
    ) -> bool:
        """Of a comparison `column op value`, also with the elements of an array."""
        elements, every = [value], True
        if isinstance(value, exp.Any | exp.All):
            every = isinstance(value, exp.Any) != negated
            written = _written_elements(value.this)
            if not every and not written:
                return False  # `x <> ALL (array)` of an empty array is true of every row
            elements = written or elements
        strict = isinstance(node, _STRICT)
        if strict and read.condition.value is None:
            return read.condition.op == "!="

        def proves(element: exp.Expression) -> bool:
            origins = self.value_analysis.values(read.scope, element)
            return bool(origins) and all(self._origin_proves(read, op, o, strict) for o in origins)

        return (all if every else any)(proves(element) for element in elements)

    def _origin_proves(
        self, read: _Read, op: Comparison, origin: ValueOrigin, strict: bool
    ) -> bool:
        if origin.kind != "expression":
            return False
        value, parameter, _ = self._resolve((read.table.name, read.field.name), origin)
        if value is _MISSING or isinstance(value, list) or value is None:
            return False
        if parameter is not None and not read.with_values:
            return False
        if strict and op == "!=" and isinstance(value, bool):
            op, value = "=", not value
        return _meets(read, op, value)

    def _reads(self, read: _Read, node: exp.Expression) -> bool:
        """Whether `node` is the condition's column of this very table."""
        column, _ = unwrap_preserving(node)
        return (
            isinstance(column, exp.Column)
            and self.analysis.field(read.scope, node) == (read.table.name, read.field.name)
            and any(t is read.table for t, _ in self.analysis.column_sources(read.scope, column))
        )


def _meets(read: _Read, op: Comparison, value: Any) -> bool:
    """Whether `column op value` (None: NULL) is the condition or, as an equality, implies it."""
    if op == "=":
        return constant_meets(read.field, value, read.condition) is True
    return op == read.condition.op and matches_allowed_value(value, read.condition.value)


def _written_elements(array: exp.Expression) -> list[exp.Expression]:
    """The elements of `ARRAY[...]`, also as text[]; none for an array from elsewhere."""
    array = array.unnest()
    while isinstance(array, exp.Cast) and array.to.is_type(exp.DataType.Type.ARRAY):
        if not all(unbounded_text(element) for element in array.to.expressions):
            return []
        array = array.this.unnest()
    elements = array.expressions if isinstance(array, exp.Array) else []
    return [] if any(isinstance(element, exp.Query) for element in elements) else elements
