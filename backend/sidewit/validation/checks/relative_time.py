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
            operand = _carried(operand)
            if isinstance(operand, exp.Add | exp.Sub):
                # date + 1, timestamp - interval '1 day': still a date
                sides = [operand.this, operand.expression]
                return any(_shift(s) for s in sides) and any(
                    temporal(scope, s) for s in sides if not _shift(s)
                )
            return analysis.field(scope, operand) in temporal_fields or any(
                v.temporal for v in values.values(scope, operand)
            )

        for scope, c in self.comparisons:
            if temporal(scope, c.left):
                self._check_temporal_values(c.node, values.compared(scope, c.right, c.column))
            if c.right is not None and c.column is None and temporal(scope, c.right):
                self._check_temporal_values(c.node, values.values(scope, c.left))

        # PostgreSQL gives an untyped literal the type of the other operands it is resolved
        # with: GREATEST(created_at, 'today'), ARRAY[created_at, 'today'], a UNION column,
        # created_at - 'today'. Where one operand is temporal, every operand is a date input.
        for scope in analysis.scopes:
            for node in analysis.owned(scope, *_UNIFYING):
                operands = _unified_operands(node)
                if _interval_step(node) or any(temporal(scope, o) for o in operands):
                    for operand in operands:
                        self._check_temporal_values(node, _untyped(values.values(scope, operand)))
            # A UNION column, or a VALUES column, has one type across its arms or rows.
            for shown, items in _columns(analysis, scope):
                origins = [
                    values.output(owner, index, frozenset())
                    if isinstance(item, int)
                    else values.values(owner, item)
                    for owner, item, index in items
                ]
                if any(v.temporal for found in origins for v in found) or any(
                    not isinstance(item, int) and temporal(owner, item) for owner, item, _ in items
                ):
                    for (_, item, _), found in zip(items, origins, strict=True):
                        where = item if isinstance(item, exp.Expression) else shown
                        self._check_temporal_values(where, _untyped(found))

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


# Constructs whose operands PostgreSQL resolves to one common type.
_UNIFYING = (
    exp.Coalesce,
    exp.Greatest,
    exp.Least,
    exp.Case,
    exp.If,
    exp.Array,
    exp.Overlaps,
    exp.Add,
    exp.Sub,
    exp.GenerateSeries,
    exp.ExplodingGenerateSeries,
)


def _unified_operands(node: exp.Expression) -> list[exp.Expression]:
    if isinstance(node, exp.Coalesce | exp.Greatest | exp.Least):
        return [node.this, *node.expressions]
    if isinstance(node, exp.Case):
        branches = [branch.args["true"] for branch in node.args.get("ifs") or []]
        default = node.args.get("default")
        return [*branches, default] if default is not None else branches
    if isinstance(node, exp.If):
        return [b for key in ("true", "false") if (b := node.args.get(key)) is not None]
    if isinstance(node, exp.Array):
        return [e for e in node.expressions if not isinstance(e, exp.Query)]
    if isinstance(node, exp.Overlaps):
        elements = [e for side in (node.this, node.expression) for e in _elements(side)]
        return [e for e in elements if not _interval(e)]  # (start, length) pairs
    if isinstance(node, exp.GenerateSeries | exp.ExplodingGenerateSeries):
        return [b for key in ("start", "end") if (b := node.args.get(key)) is not None]
    if isinstance(node, exp.Add | exp.Sub):
        # `x + interval '1 day'`, `x - '1 day'::interval`: the interval is not a date input.
        return [o for o in (node.this, node.expression) if not _interval(o)]
    return []


def _interval(node: exp.Expression) -> bool:
    node = node.unnest()
    return isinstance(node, exp.Interval) or (
        isinstance(node, exp.Cast) and node.to.is_type(exp.DataType.Type.INTERVAL)
    )


def _shift(node: exp.Expression) -> bool:
    """What a date moves by: an interval or an integer number of days."""
    node = node.unnest()
    return _interval(node) or (isinstance(node, exp.Literal) and node.is_int)


# Aggregates and window functions that return one of their input values unchanged.
_CARRIERS = (
    exp.Max,
    exp.Min,
    exp.AnyValue,
    exp.FirstValue,
    exp.LastValue,
    exp.NthValue,
    exp.Lag,
    exp.Lead,
)


def _carried(node: exp.Expression) -> exp.Expression:
    """MAX(created_at), LAG(created_at) OVER (...): the value is still a date."""
    while True:
        node = node.unnest()
        if isinstance(node, exp.Window):
            node = node.this
        elif isinstance(node, _CARRIERS) and isinstance(node.this, exp.Expression):
            node = node.this
        else:
            return node


def _untyped(origins: list[ValueOrigin]) -> list[ValueOrigin]:
    """Only literals and parameters take their type from the other operands; a computed
    value keeps its own type (text from `||` is not converted to a date)."""
    return [o for o in origins if o.kind == "expression"]


def _columns(analysis, scope: Scope) -> list[tuple[exp.Expression, list[tuple]]]:
    """Per column of a set operation or VALUES list: (node to report, [(scope, item, index)]).
    An item is the arm's projection when it can be read off a SELECT, else the column index
    (resolved through the arm's outputs)."""
    query = scope.expression
    if isinstance(query, exp.Values):
        rows = [row.expressions for row in query.expressions]
        width = min((len(row) for row in rows), default=0)
        return [(rows[0][i], [(scope, row[i], i) for row in rows]) for i in range(width)]
    if not isinstance(query, exp.SetOperation):
        return []
    outputs = analysis.outputs(scope)
    columns = []
    for index in range(len(outputs or [])):
        items = []
        for arm in scope.set_operation_scopes:
            select = arm.expression
            projection = (
                select.expressions[index]
                if isinstance(select, exp.Select)
                and index < len(select.expressions)
                and not any(p.is_star for p in select.expressions)
                else None
            )
            items.append((arm, projection if projection is not None else index, index))
        shown = next((item for _, item, _ in items if not isinstance(item, int)), query)
        columns.append((shown, items))
    return columns


def _elements(node: exp.Expression) -> list[exp.Expression]:
    node = node.unnest()
    return list(node.expressions) if isinstance(node, exp.Tuple) else [node]


def _interval_step(node: exp.Expression) -> bool:
    """generate_series(a, b, interval ...) is the timestamp form: a and b are dates."""
    if not isinstance(node, exp.GenerateSeries | exp.ExplodingGenerateSeries):
        return False
    step = node.args.get("step")
    return isinstance(step, exp.Interval) or (
        isinstance(step, exp.Cast) and step.to.is_type(exp.DataType.Type.INTERVAL)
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
