"""Deterministic SQL facts for golden expectations, not a proof of SQL equivalence."""

from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, build_scope
from sqlglot.schema import MappingSchema

from sidewit.domain.context import ContextDefinition
from sidewit.domain.dialect import Dialect, to_sqlglot
from sidewit.sql import COMPLEXITY_MESSAGE, parse_sql
from sidewit.validation.comparisons import FLIPPED, NEGATED
from sidewit.validation.sql_validator import is_current_time

_OPS: dict[type[exp.Expression], str] = {
    exp.EQ: "=",
    exp.NEQ: "!=",
    # IS [NOT] DISTINCT FROM: the null-safe forms compare the same values.
    exp.NullSafeEQ: "=",
    exp.NullSafeNEQ: "!=",
    exp.GT: ">",
    exp.GTE: ">=",
    exp.LT: "<",
    exp.LTE: "<=",
}


@dataclass(frozen=True)
class Comparison:
    field: str
    op: str
    literals: tuple[str | bool | Decimal, ...] = ()
    parameter: str | None = None
    # An IN list that also holds values other than literals (a parameter, an expression).
    opaque: bool = False


@dataclass
class SqlFacts:
    resources: set[str] = field(default_factory=set)
    fields: set[str] = field(default_factory=set)
    joins: set[frozenset[str]] = field(default_factory=set)
    aggregates: set[tuple[str, str, bool]] = field(default_factory=set)
    group_by: set[str] = field(default_factory=set)
    comparisons: list[Comparison] = field(default_factory=list)
    literals: list[str | bool | Decimal] = field(default_factory=list)
    constructs: set[str] = field(default_factory=set)


class AnalysisError(Exception):
    pass


def analyze(statement: str, dialect: Dialect, context: ContextDefinition) -> SqlFacts:
    sqlglot_dialect = to_sqlglot(dialect)
    try:
        statements = [s for s in parse_sql(statement, sqlglot_dialect) if s]
        if len(statements) != 1 or not isinstance(statements[0], exp.Query):
            raise AnalysisError("Exactly one SELECT query is required.")
        ast = statements[0]
        facts = SqlFacts()
        # Before qualify expands projection stars. COUNT(*) is not a projection star.
        if any(e.is_star for s in ast.find_all(exp.Select) for e in s.expressions):
            facts.constructs.add("select_star")
        if any(is_current_time(node) for node in ast.walk()):
            facts.constructs.add("relative_time_function")
        facts.literals = [
            value
            for node in ast.walk()
            if isinstance(node, exp.Literal | exp.Boolean | exp.Neg)
            and not isinstance(node.parent, exp.Neg)
            and (value := _literal(node)) is not None
        ]
        schema = {r.name: {f.name: "TEXT" for f in r.fields} for r in context.resources}
        ast = qualify(
            ast,
            schema=MappingSchema(schema, dialect=sqlglot_dialect, normalize=False),
            dialect=sqlglot_dialect,
            validate_qualify_columns=True,
            quote_identifiers=False,
            identify=False,
        )
        # Deliberately independent of the validator's lineage code: a validator bug must
        # not hide the same mistake from scoring.
        root = build_scope(ast)
        if root is None:
            raise AnalysisError("SQL has no query scope.")
        has_outer_join = any(
            join.side in {"LEFT", "RIGHT", "FULL"} for join in ast.find_all(exp.Join)
        )
        # Scopes whose conditions remove no result rows: the unread nullable side of a LEFT
        # JOIN, and everything under it. Parents come before children in this walk.
        unfiltered: set[int] = set()
        for scope in _reachable_scopes(root):
            filtering = id(scope) not in unfiltered
            if not filtering:
                unfiltered.update(id(child) for child in _children(scope))
            for _, source in scope.selected_sources.values():
                if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
                    facts.resources.add(source.name.lower())
            select = scope.expression
            if not isinstance(select, exp.Select):
                continue
            for column in select.find_all(exp.Column):
                if column.find_ancestor(exp.Select) is select:
                    if (ref := _base_field(scope, column)) is not None:
                        facts.fields.add(ref)
            for projection in select.expressions:
                for aggregate in projection.find_all(exp.AggFunc):
                    if aggregate.find_ancestor(exp.Select) is not select:
                        continue
                    if aggregate.find_ancestor(exp.Window) is not None:
                        continue
                    target = aggregate.this
                    distinct = isinstance(target, exp.Distinct)
                    if distinct:
                        if len(target.expressions) != 1:
                            continue
                        target = target.expressions[0]
                    ref = _base_field(scope, target)
                    if isinstance(aggregate, exp.Count) and not distinct:
                        # COUNT(non-null field) and COUNT(non-null literal) count rows.
                        if isinstance(target, exp.Star | exp.Literal):
                            ref = "*"
                        elif ref and not has_outer_join:
                            table, name = ref.split(".")
                            resource = context.find_resource(table)
                            if resource and any(
                                f.name.lower() == name and (not f.nullable or f.primary_key)
                                for f in resource.fields
                            ):
                                ref = "*"
                    if ref:
                        facts.aggregates.add((aggregate.key, ref, distinct))
            if group := select.args.get("group"):
                for expression in group.expressions:
                    if ref := _base_field(scope, expression):
                        facts.group_by.add(ref)

            def base(node: exp.Expression, s: Scope = scope) -> str | None:
                return _base_field(s, node)

            conditions: list[tuple[exp.Expression | None, Callable | None]] = [
                (select.args.get("where"), base),
                (select.args.get("having"), base),
            ]
            for join in select.args.get("joins") or []:
                conditions.append((join.args.get("on"), _join_constraints(scope, join, base)))
                if join.side == "LEFT" and not _reads(select, join.this.alias_or_name):
                    nullable = scope.selected_sources.get(join.this.alias_or_name)
                    if nullable is not None and isinstance(nullable[1], Scope):
                        unfiltered.add(id(nullable[1]))
            for condition, constraint_field in conditions:
                if condition is None:
                    continue
                facts.joins.update(_collect(condition, base)[1])
                if filtering and constraint_field is not None:
                    comparisons, _ = _collect(condition, constraint_field)
                    facts.comparisons.extend(sorted(comparisons, key=repr))
        return facts
    except RecursionError:
        raise AnalysisError(COMPLEXITY_MESSAGE) from None
    except sqlglot.errors.SqlglotError as e:
        raise AnalysisError(f"SQL could not be analyzed: {e}") from e


def _join_constraints(
    scope: Scope, join: exp.Join, field: Callable[[exp.Expression], str | None]
) -> Callable[[exp.Expression], str | None] | None:
    """Which fields' comparisons in a join's ON clause are constraints. An inner join's all
    remove rows. An outer join removes none from its preserved side: a LEFT JOIN's ON
    comparisons on the joined side constrain only when the query reads that side (e.g.
    sums its column); RIGHT and FULL joins contribute none."""
    if not join.side:
        return field
    alias = join.this.alias_or_name
    if join.side != "LEFT" or not _reads(scope.expression, alias):
        return None

    def nullable_field(node: exp.Expression) -> str | None:
        return field(node) if _column_table(node) == alias else None

    return nullable_field


def _reads(select: exp.Expression, alias: str) -> bool:
    """Whether the SELECT list of `select` reads a column of `alias`."""
    return any(
        column.table == alias and column.find_ancestor(exp.Select) is select
        for projection in select.expressions
        for column in projection.find_all(exp.Column)
    )


def _column_table(node: exp.Expression) -> str | None:
    while isinstance(node, exp.Alias | exp.Paren | exp.Cast | exp.Date | exp.TsOrDsToDate):
        node = node.this
    return node.table if isinstance(node, exp.Column) else None


def _children(scope: Scope) -> list[Scope]:
    return [
        *scope.subquery_scopes,
        *scope.set_operation_scopes,
        *(s for _, s in scope.selected_sources.values() if isinstance(s, Scope)),
    ]


def _reachable_scopes(root: Scope) -> list[Scope]:
    """Exclude unused CTE definitions; follow referenced CTEs, subqueries and UNION arms."""
    scopes: list[Scope] = []
    pending = [root]
    seen: set[int] = set()
    while pending:
        scope = pending.pop()
        if id(scope) in seen:
            continue
        seen.add(id(scope))
        scopes.append(scope)
        pending.extend(_children(scope))
    return scopes


def _base_field(
    scope: Scope, node: exp.Expression, seen: frozenset[tuple[int, str]] = frozenset()
) -> str | None:
    # Follow only direct column lineage and date/cast wrappers, not arbitrary arithmetic.
    while isinstance(node, exp.Alias | exp.Paren | exp.Cast | exp.Date | exp.TsOrDsToDate):
        node = node.this
    if not isinstance(node, exp.Column) or node.is_star:
        return None
    marker = (id(scope), node.sql())
    if marker in seen:
        return None
    seen = seen | {marker}
    current: Scope | None = scope
    while current is not None:
        source = next(
            (s for alias, (_, s) in current.selected_sources.items() if alias == node.table),
            None,
        )
        if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
            return f"{source.name}.{node.name}".lower()
        if isinstance(source, Scope):
            if not isinstance(source.expression, exp.Select):
                return None
            for index, output in enumerate(source.expression.expressions):
                name = source.outer_columns[index] if source.outer_columns else output.alias_or_name
                if name == node.name:
                    return _base_field(source, output, seen)
            return None
        if source is not None:
            return None
        current = current.parent
    return None


def _literal(node: exp.Expression) -> str | bool | Decimal | None:
    """Numbers as Decimal, so scoring can tell `7` from the string '007'."""
    while isinstance(node, exp.Cast | exp.Paren):
        node = node.this
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and node.this.is_number:
        number = _number(node.this.this)
        return number.copy_negate() if number is not None else f"-{node.this.this}"
    if isinstance(node, exp.Literal) and node.is_number:
        number = _number(node.this)
        return number if number is not None else node.this
    if isinstance(node, exp.Literal | exp.Boolean):
        return node.this
    return None


def _number(text: str) -> Decimal | None:
    try:
        number = Decimal(text.replace("_", ""))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _collect(
    node: exp.Expression, base_field: Callable[[exp.Expression], str | None], negated: bool = False
) -> tuple[set[Comparison], set[frozenset[str]]]:
    """Only predicates required by a Boolean condition count. OR keeps common predicates;
    NOT is applied before matching. Nested SELECTs have their own scope and conditions."""
    if isinstance(node, exp.Where | exp.Having | exp.Paren):
        return _collect(node.this, base_field, negated)
    if isinstance(node, exp.Not):
        return _collect(node.this, base_field, not negated)
    if isinstance(node, exp.And | exp.Or):
        left, right = (
            _collect(node.this, base_field, negated),
            _collect(node.expression, base_field, negated),
        )
        conjunction = isinstance(node, exp.And) != negated
        return (
            (left[0] | right[0], left[1] | right[1])
            if conjunction
            else (left[0] & right[0], left[1] & right[1])
        )
    if isinstance(node, exp.In):
        ref = base_field(node.this)
        if ref is None or node.args.get("query") is not None:
            return set(), set()
        # Mixed/multi-value parameter lists are intentionally unsupported.
        literals = tuple(v for e in node.expressions if (v := _literal(e)) is not None)
        parameter = (
            node.expressions[0].name
            if len(node.expressions) == 1 and isinstance(node.expressions[0], exp.Placeholder)
            else None
        )
        opaque = parameter is None and len(literals) != len(node.expressions)
        op = "not in" if negated else "in"
        return {Comparison(ref, op, literals, parameter, opaque)}, set()
    if isinstance(node, exp.Between) and not negated:
        lower = exp.GTE(this=node.this.copy(), expression=node.args["low"].copy())
        upper = exp.LTE(this=node.this.copy(), expression=node.args["high"].copy())
        a, b = _collect(lower, base_field), _collect(upper, base_field)
        return a[0] | b[0], a[1] | b[1]
    if type(node) not in _OPS:
        return set(), set()
    left, right = node.this, node.expression
    left_ref, right_ref = base_field(left), base_field(right)
    op = _OPS[type(node)]
    if negated:
        op = NEGATED[op]
    if left_ref and right_ref:
        joins = {frozenset((left_ref, right_ref))} if op == "=" else set()
        return set(), joins
    if left_ref:
        ref, other = left_ref, right
    elif right_ref:
        ref, other, op = right_ref, left, FLIPPED[op]
    else:
        return set(), set()
    while isinstance(other, exp.Cast | exp.Paren):
        other = other.this
    if (literal := _literal(other)) is not None:
        return {Comparison(ref, op, (literal,))}, set()
    if isinstance(other, exp.Placeholder):
        return {Comparison(ref, op, parameter=other.name)}, set()
    # Array inputs: `= ANY(:xs)` / `= SOME(:xs)` is a membership test, `<> ALL(:xs)` its
    # negation. SQLGlot parses SOME and ALL as anonymous functions.
    if (array := _quantified(other)) is not None:
        kind, operand = array
        # Map the written operator, then apply NOT: NOT (x = ALL(:xs)) is not `not in`.
        written = NEGATED[op] if negated else op
        array_op = {("ANY", "="): "in", ("ALL", "!="): "not in"}.get((kind, written))
        if array_op is not None and negated:
            array_op = "not in" if array_op == "in" else "in"
        while isinstance(operand, exp.Cast | exp.Paren):
            operand = operand.this
        if array_op is not None and isinstance(operand, exp.Placeholder):
            return {Comparison(ref, array_op, parameter=operand.name)}, set()
    return set(), set()


def _quantified(node: exp.Expression) -> tuple[str, exp.Expression] | None:
    if isinstance(node, exp.Any | exp.All):
        return ("ALL" if isinstance(node, exp.All) else "ANY"), node.this
    if (
        isinstance(node, exp.Anonymous)
        and node.name.upper() in {"ANY", "SOME", "ALL"}
        and len(node.expressions) == 1
    ):
        return ("ALL" if node.name.upper() == "ALL" else "ANY"), node.expressions[0]
    return None
