"""Value origins for policy comparisons, using the structural analyzer's scopes.

A failed resolution is UNKNOWN, never a database value. Expressions retain their original
literal/parameter nodes; casts are carried separately so request-literal identity survives.
"""

from dataclasses import dataclass, replace
from typing import Literal

from sqlglot import exp
from sqlglot.optimizer.scope import Scope

from sidewit.domain.dialect import unbounded_text
from sidewit.validation.sql_analysis import SqlAnalysis, selected


@dataclass(frozen=True)
class ValueOrigin:
    kind: Literal["expression", "database", "unknown"]
    # For "unknown": set only for a constant used as array text ('{A,B}').
    expression: exp.Expression | None = None
    casts: tuple[exp.DataType, ...] = ()  # inner to outer
    temporal: bool = False  # Used by temporal analysis; text casts clear the result type.


UNKNOWN = ValueOrigin("unknown")
DATABASE = ValueOrigin("database")


class ValueAnalysis:
    def __init__(self, analysis: SqlAnalysis):
        self.analysis = analysis
        self.scopes = {id(scope.expression): scope for scope in analysis.scopes}
        self._values: dict[tuple[int, int], list[ValueOrigin]] = {}
        self._outputs: dict[tuple[int, int], list[ValueOrigin]] = {}
        self._cycles = 0

    def values(
        self, scope: Scope, node: exp.Expression, seen: frozenset[tuple[int, int]] = frozenset()
    ) -> list[ValueOrigin]:
        self.analysis.budget.consume()
        marker = (id(scope), id(node))
        if marker in seen:
            self._cycles += 1
            return [UNKNOWN]  # recursive output: no finite value proof
        if marker in self._values:
            return self._values[marker]
        cycles = self._cycles
        result = self._unique(self._resolve_values(scope, node, seen | {marker}))
        if cycles == self._cycles:
            self._values[marker] = result
        return result

    def column(self, scope: Scope, node: exp.Expression, index: int) -> list[ValueOrigin]:
        """Values of the index-th column of a subquery or VALUES list."""
        self.analysis.budget.consume()
        if isinstance(node, exp.Values):
            rows = node.expressions
            if any(index >= len(row.expressions) for row in rows):
                return [UNKNOWN]
            return [v for row in rows for v in self.values(scope, row.expressions[index])]
        query = self.scopes.get(id(node))
        outputs = self.analysis.outputs(query) if query is not None else None
        if outputs is None or index >= len(outputs):
            return [UNKNOWN]
        return self.output(query, index, frozenset())

    def compared(
        self, scope: Scope, value: exp.Expression | None, column: int | None
    ) -> list[ValueOrigin]:
        """Values on the right of a Comparison."""
        if value is None:
            return [UNKNOWN]
        if column is not None:
            return self.column(scope, value, column)
        return self.values(scope, value)

    def _unique(self, values: list[ValueOrigin]) -> list[ValueOrigin]:
        # Keep distinct AST literals: constant/request checks use their identities.
        unique = {}
        for value in values:
            self.analysis.budget.consume()
            unique.setdefault(
                (value.kind, id(value.expression), value.casts, value.temporal), value
            )
        return list(unique.values())

    def _resolve_values(
        self, scope: Scope, node: exp.Expression, seen: frozenset[tuple[int, int]]
    ) -> list[ValueOrigin]:
        if isinstance(node, exp.Alias | exp.Paren | exp.Collate):
            return self.values(scope, node.this, seen)
        if isinstance(node, exp.Cast):
            target = node.to
            if target.is_type(exp.DataType.Type.ARRAY):
                if len(target.expressions) != 1 or not unbounded_text(target.expressions[0]):
                    return [UNKNOWN]
                target = target.expressions[0]
                inner = self._elements(scope, node.this, seen)
            else:
                inner = self.values(scope, node.this, seen)
            return [replace(v, casts=(*v.casts, target)) for v in inner]
        if isinstance(node, exp.Subquery):
            return self.values(scope, node.this, seen)
        if isinstance(node, exp.Values):
            # SQLGlot creates a scope for FROM VALUES, but not scalar/IN VALUES.
            if any(len(row.expressions) != 1 for row in node.expressions):
                return [UNKNOWN]
            return [
                value
                for row in node.expressions
                for value in self.values(scope, row.expressions[0], seen)
            ]
        if isinstance(node, exp.Select | exp.SetOperation):
            query = self.scopes.get(id(node))
            outputs = self.analysis.outputs(query) if query is not None else None
            if outputs is None or len(outputs) != 1:
                return [UNKNOWN]
            return self.output(query, 0, seen)
        if isinstance(node, exp.Any | exp.All):
            if isinstance(node.this, exp.Subquery):
                return self.values(scope, node.this, seen)  # = ANY (SELECT ...): rows
            return self._elements(scope, node.this, seen)
        if isinstance(node, exp.Anonymous) and node.name.upper() in {"ANY", "ALL", "SOME"}:
            if len(node.expressions) == 1:
                return self._elements(scope, node.expressions[0], seen)
            return [UNKNOWN]
        if isinstance(node, exp.Array):
            return [v for e in node.expressions for v in self.values(scope, e, seen)]
        if isinstance(node, exp.Placeholder | exp.Literal | exp.Boolean):
            return [ValueOrigin("expression", node)]
        if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal):
            return [ValueOrigin("expression", node)]
        if isinstance(node, exp.Null):
            return [DATABASE]  # NULL does not assert membership in a scalar domain
        if isinstance(node, exp.Column) and not node.is_star:
            if node.table:
                source = self.analysis.find_source(scope, node.table, node)
                return self.source(source, node.name, seen)
            for current, env in self.analysis.reachable(scope, node):
                matches, opaque = self.analysis.candidates(current, env, node.name)
                if opaque or len(matches) > 1:
                    return [UNKNOWN]
                if matches:
                    sources = selected(current)
                    return [
                        value
                        for alias in matches[0].aliases
                        for value in self.source(sources.get(alias), node.name, seen)
                    ]
            return [UNKNOWN]
        # A computed database column is not a caller value. Other computations require
        # semantics we do not implement; retain UNKNOWN even if a parameter is hidden
        # behind a derived column or a CTE.
        children = [v for e in node.iter_expressions() for v in self.values(scope, e, seen)]
        return [DATABASE if children and all(v.kind == "database" for v in children) else UNKNOWN]

    def _elements(
        self, scope: Scope, node: exp.Expression, seen: frozenset[tuple[int, int]]
    ) -> list[ValueOrigin]:
        """Values of the elements of `node`, an array operand (of ANY/SOME/ALL or a cast to an
        array type). A constant there is array text ('{A,B}') that PostgreSQL decodes at run
        time; Sidewit does not decode it, so its elements are unknown. Only the elements of an
        ARRAY[...], ARRAY(SELECT ...) or bare ARRAY(VALUES ...) constructor (see
        `_constructed_element`), and array parameters, are traced."""
        return [
            replace(value, kind="unknown")
            if value.kind == "expression"
            and isinstance(value.expression, exp.Literal | exp.Neg)
            and not _constructed_element(value.expression)
            else value
            for value in self.values(scope, node, seen)
        ]

    def source(self, source, name: str, seen: frozenset[tuple[int, int]]) -> list[ValueOrigin]:
        if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
            names = self.analysis.source_names(source)
            return [DATABASE if names is not None and names.count(name) == 1 else UNKNOWN]
        if not isinstance(source, Scope):
            return [UNKNOWN]
        outputs = self.analysis.outputs(source)
        positions = [i for i, column in enumerate(outputs or []) if column.name == name]
        return self.output(source, positions[0], seen) if len(positions) == 1 else [UNKNOWN]

    def output(
        self, scope: Scope, index: int, seen: frozenset[tuple[int, int]]
    ) -> list[ValueOrigin]:
        self.analysis.budget.consume()
        marker = (id(scope), index)
        if marker in seen:
            self._cycles += 1
            return [UNKNOWN]
        if marker in self._outputs:
            return self._outputs[marker]
        cycles = self._cycles
        result = self._unique(self._resolve_output(scope, index, seen | {marker}))
        if cycles == self._cycles:
            self._outputs[marker] = result
        return result

    def _resolve_output(
        self, scope: Scope, index: int, seen: frozenset[tuple[int, int]]
    ) -> list[ValueOrigin]:
        node = scope.expression
        if isinstance(node, exp.SetOperation):
            return [v for arm in scope.set_operation_scopes for v in self.output(arm, index, seen)]
        if isinstance(node, exp.Values):
            return [
                value
                for row in node.expressions
                for value in self.values(scope, row.expressions[index], seen)
            ]
        outputs = self.analysis.outputs(scope)
        if outputs is None or index >= len(outputs):
            return [UNKNOWN]
        column = outputs[index]
        if column.origin is not None:
            return [DATABASE]
        if column.expression is None:
            return [UNKNOWN]
        return self.values(column.scope, column.expression, seen)


def _constructed_element(node: exp.Expression) -> bool:
    """Whether a constant is an element of an ARRAY[...] constructor or an output of an
    ARRAY(SELECT ...) / bare ARRAY(VALUES ...) subquery (and so one value), not array text.
    A cast to an array type on the way (`ARRAY['{A}'::text[]]`) makes it array text again,
    and so does text that reads as an array (`'{A,B}'`, `'[1:2]={A,B}'`): when another element
    is an array (`ARRAY['{A,B}', tags]`), PostgreSQL decodes the literal to match it."""
    if isinstance(node, exp.Literal) and node.is_string and node.this.lstrip()[:1] in ("{", "["):
        return False
    child, parent = node, node.parent
    while isinstance(parent, exp.Paren | exp.Cast | exp.Collate | exp.Alias | exp.Neg):
        if isinstance(parent, exp.Cast) and parent.to.this == exp.DataType.Type.ARRAY:
            return False
        child, parent = parent, parent.parent
    if isinstance(parent, exp.Tuple) and isinstance(parent.parent, exp.Values):
        parent = parent.parent
    elif isinstance(parent, exp.Select) and child.arg_key == "expressions":
        pass
    else:
        return isinstance(parent, exp.Array)
    while isinstance(parent, exp.Select | exp.Values | exp.SetOperation | exp.Subquery):
        parent = parent.parent
    return isinstance(parent, exp.Array)
