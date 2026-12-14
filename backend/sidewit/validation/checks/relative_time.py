"""Relative time: SQL that depends on the database clock instead of reference_time."""

from sqlglot import exp
from sqlglot.optimizer.scope import Scope

from sidewit.domain.dialect import cast_value
from sidewit.domain.metric import field_type
from sidewit.domain.params import DATE_TYPES
from sidewit.validation.checks.base import _MISSING, ValidatorBase
from sidewit.validation.sql_time import (
    TemporalValues,
    special_time_literal,
    temporal_inputs,
    temporal_type,
)
from sidewit.validation.sql_values import ValueOrigin

# Expressions whose value depends on the database's current time (PostgreSQL).
_CURRENT_TIME_NODES = (
    exp.CurrentTimestamp,  # NOW(), CURRENT_TIMESTAMP
    exp.CurrentDate,
    exp.CurrentTime,
    exp.Localtime,
    exp.Localtimestamp,
)
_CURRENT_TIME_FUNCTIONS = {
    "now",
    "clock_timestamp",
    "statement_timestamp",
    "transaction_timestamp",
    "timeofday",
}


class RelativeTimeChecks(ValidatorBase):
    # relative_time (policy) -----------------------------------------------------------

    def _check_relative_time(self, ast: exp.Expression, analyzed: bool) -> None:
        self.checks.append("relative_time")
        clocks = [node for node in ast.walk() if is_current_time(node)]
        for node in clocks:
            expression = node.sql(dialect=self.dialect)
            self._error(
                "relative_time_function",
                f"'{expression}' depends on the database clock; resolve the period from "
                "reference_time into a parameter instead.",
                expression,
            )
        if clocks:
            return  # Already rejected; do not add unverifiable-source errors for known clocks.
        temporal_fields = {
            (r.name, f.name)
            for r in self.context.resources
            for f in r.fields
            if field_type(f) in DATE_TYPES
        }
        if not analyzed:
            return
        analysis = self.analysis
        # Only text and parameters can carry special date words; clocks are found above.
        if any(
            isinstance(n, exp.Placeholder) or (isinstance(n, exp.Literal) and n.is_string)
            for q in analysis.unscoped
            for n in q.walk()
        ):
            self._error(
                "relative_time_unverifiable",
                "Date input in this subquery cannot be verified as independent of the database "
                "clock; move the value out of the subquery or use an absolute parameter.",
            )
        values = TemporalValues(analysis, temporal_fields)
        for scope in analysis.scopes:
            for node in analysis.owned(scope, exp.Expression):
                for source in temporal_inputs(node):
                    self._check_temporal_values(node, values.values(scope, source))

        def temporal(scope: Scope, operand: exp.Expression) -> bool:
            # The operand itself: TO_CHAR(date) or date::text is not temporal.
            return analysis.field(scope, operand) in temporal_fields or any(
                v.temporal for v in values.values(scope, operand)
            )

        for scope, c in self.comparisons:
            if temporal(scope, c.left):
                self._check_temporal_values(c.node, values.compared(scope, c.right, c.column))
            if c.right is not None and c.column is None and temporal(scope, c.right):
                self._check_temporal_values(c.node, values.values(scope, c.left))

    def _check_temporal_values(self, node: exp.Expression, origins: list[ValueOrigin]) -> None:
        for origin in origins:
            if origin.kind == "database":
                continue
            value = _MISSING
            if isinstance(origin.expression, exp.Literal) and origin.expression.is_string:
                value = origin.expression.this
            elif isinstance(origin.expression, exp.Placeholder):
                if self.values is None:
                    continue  # Static checks cannot decide an input value not supplied yet.
                value = self.values.get(origin.expression.name, _MISSING)
            if origin.kind == "unknown":
                self._error(
                    "relative_time_unverifiable",
                    "Date input cannot be verified as independent of the database clock; "
                    "use an absolute date/date-time parameter instead.",
                    node.sql(dialect=self.dialect),
                )
                continue
            if (
                isinstance(node, exp.Cast)
                and node.to.is_type(exp.DataType.Type.ARRAY)
                and isinstance(value, str)
                and origin.expression.find_ancestor(exp.Array) is None
            ):
                self._error(
                    "relative_time_unverifiable",
                    "Date arrays must use an explicit ARRAY constructor, not encoded text.",
                    node.sql(dialect=self.dialect),
                )
                continue
            for target in origin.casts:
                if temporal_type(target):
                    break  # Check the value before PostgreSQL interprets it as a date.
                if isinstance(value, str):
                    value = cast_value(value, target)
                    if value is None:
                        self._error(
                            "relative_time_unverifiable",
                            "Date input contains an unsupported cast; use an absolute "
                            "date/date-time parameter instead.",
                            node.sql(dialect=self.dialect),
                        )
                        break
            if isinstance(value, str) and special_time_literal(value):
                expression = node.sql(dialect=self.dialect)
                self._error(
                    "relative_time_function",
                    f"'{expression}' depends on the database clock; resolve the period from "
                    "reference_time into a parameter instead.",
                    expression,
                )


def is_current_time(node: exp.Expression) -> bool:
    if isinstance(node, _CURRENT_TIME_NODES):
        return True
    if isinstance(node, exp.Anonymous):
        name = node.name.lower()
        # age(x) with a single argument is measured from current_date.
        return name in _CURRENT_TIME_FUNCTIONS or (name == "age" and len(node.expressions) == 1)
    if isinstance(node, exp.Cast) and isinstance(node.this, exp.Literal) and node.this.is_string:
        return node.to.is_type(*exp.DataType.TEMPORAL_TYPES) and (
            special_time_literal(node.this.this)
        )
    return False
