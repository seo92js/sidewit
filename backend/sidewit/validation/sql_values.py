"""Value origins for policy comparisons, using the structural analyzer's scopes.

A failed resolution is UNKNOWN, never a database value. Expressions retain their original
literal/parameter nodes; casts are carried separately so request-literal identity survives.
"""

from dataclasses import dataclass, replace
from typing import Literal

from sqlglot import exp
from sqlglot.optimizer.scope import Scope

from sidewit.domain.dialect import unbounded_text
from sidewit.validation.functions import arguments, function_name
from sidewit.validation.sql_analysis import ColumnRef, SqlAnalysis

_Seen = frozenset[tuple[int, int, bool]]


@dataclass(frozen=True)
class ValueOrigin:
    kind: Literal["expression", "database", "unknown"]
    # For "unknown": set only for a constant used as array text ('{A,B}').
    expression: exp.Expression | None = None
    casts: tuple[exp.DataType, ...] = ()  # inner to outer
    # Of a "database" text put together with constants: the letters of those (sql_time.py).
    letters: frozenset[str] | None = None


UNKNOWN = ValueOrigin("unknown")
DATABASE = ValueOrigin("database")


class ValueAnalysis:
    def __init__(self, analysis: SqlAnalysis):
        self.analysis = analysis
        self.scopes = {id(scope.expression): scope for scope in analysis.scopes}
        self._values: dict[tuple[int, int, bool], list[ValueOrigin]] = {}
        self._cycles = 0

    def values(
        self,
        scope: Scope,
        node: exp.Expression,
        seen: _Seen = frozenset(),
        elements: bool = False,
    ) -> list[ValueOrigin]:
        """The values of `node`, or of the elements of the array it is (`elements`). A constant
        array is text ('{A,B}') that PostgreSQL decodes at run time and Sidewit does not, so its
        elements are unknown."""
        self.analysis.budget.consume()
        marker = (id(scope), id(node), elements)
        if marker in seen:
            self._cycles += 1
            return []  # a recursive query hands on values of its other arms
        if marker in self._values:
            return self._values[marker]
        cycles = self._cycles
        result = self._unique(self._resolve_values(scope, node, seen | {marker}, elements))
        if cycles == self._cycles:
            self._values[marker] = result
        return result

    def column(
        self, column: ColumnRef, seen: _Seen = frozenset(), elements: bool = False
    ) -> list[ValueOrigin]:
        """Values of a column of a FROM item or subquery."""
        self.analysis.budget.consume()
        if self.analysis.stored_field(column) is not None:
            return [DATABASE]
        if (value := self.analysis.function_value(column)) is not None:
            return self.values(value.scope, value.expression, seen, elements or value.elements)
        return [
            value
            for written in self.analysis.written(column)
            for value in ([UNKNOWN] if written is None else self.values(*written, seen, elements))
        ]

    def compared(
        self, scope: Scope, value: exp.Expression | None, column: int | None
    ) -> list[ValueOrigin]:
        """Values on the right of a Comparison."""
        if value is None:
            return [UNKNOWN]
        if column is not None:
            query = self.scopes.get(id(value))
            return [UNKNOWN] if query is None else self.column((query, column))
        return self.values(scope, value)

    def _unique(self, values: list[ValueOrigin]) -> list[ValueOrigin]:
        # Keep distinct AST literals: constant/request checks use their identities.
        unique = {}
        for value in values:
            self.analysis.budget.consume()
            key = (value.kind, id(value.expression), value.casts, value.letters)
            unique.setdefault(key, value)
        return list(unique.values())

    def _resolve_values(
        self, scope: Scope, node: exp.Expression, seen: _Seen, elements: bool
    ) -> list[ValueOrigin]:
        if isinstance(node, exp.Alias | exp.Paren | exp.Collate | exp.Subquery):
            return self.values(scope, node.this, seen, elements)
        if isinstance(node, exp.Cast):
            target = node.to
            if target.is_type(exp.DataType.Type.ARRAY):
                if len(target.expressions) != 1 or not unbounded_text(target.expressions[0]):
                    return [UNKNOWN]
                target, elements = target.expressions[0], True
            inner = self.values(scope, node.this, seen, elements)
            return [replace(v, casts=(*v.casts, target)) for v in inner]
        if isinstance(node, exp.Select | exp.SetOperation):
            query = self.scopes.get(id(node))
            outputs = self.analysis.outputs(query) if query is not None else None
            if outputs is None or len(outputs) != 1:
                return [UNKNOWN]
            return self.column((query, 0), seen, elements)
        if isinstance(node, exp.Any | exp.All):  # = ANY (SELECT ...) compares with its rows
            return self.values(scope, node.this, seen, not isinstance(node.this, exp.Subquery))
        if isinstance(node, exp.Bracket):
            return self.values(scope, node.this, seen, elements=True)
        if function_name(node) == "unnest":
            return self.values(scope, arguments(node)[0], seen, elements=True)
        if isinstance(node, exp.Array):
            parts = [(e, _reads_as_array(e)) for e in node.expressions]
            return [v for e, is_array in parts for v in self.values(scope, e, seen, is_array)]
        if isinstance(node, exp.Placeholder):
            return [ValueOrigin("expression", node)]
        constant = node.this if isinstance(node, exp.Neg) else node
        if isinstance(constant, exp.Literal | exp.Boolean):
            return [ValueOrigin("unknown" if elements else "expression", node)]
        if isinstance(node, exp.Null):
            return [DATABASE]  # NULL does not assert membership in a scalar domain
        if isinstance(node, exp.Column) and not node.is_star:
            columns = self.analysis.column_sources(scope, node)
            return [v for c in columns for v in self.column(c, seen, elements)] or [UNKNOWN]
        return self._computed(scope, node, seen)

    def _computed(self, scope: Scope, node: exp.Expression, seen: _Seen) -> list[ValueOrigin]:
        # A computed database column is not a caller value. Other computations require
        # semantics we do not implement; retain UNKNOWN even if a parameter is hidden
        # behind a derived column or a CTE.
        children = [v for e in node.iter_expressions() for v in self.values(scope, e, seen)]
        return [DATABASE if children and all(v.kind == "database" for v in children) else UNKNOWN]


def _reads_as_array(element: exp.Expression) -> bool:
    """Whether PostgreSQL may read an element of ARRAY[...] as an array of its own: in
    `ARRAY['{A,B}', tags]` it converts the text to the type of `tags`."""
    text = element.unnest()
    return isinstance(text, exp.Literal) and text.is_string and text.this.lstrip()[:1] in {"{", "["}
