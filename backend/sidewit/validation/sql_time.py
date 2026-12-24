"""Where a query reads text as a date, and which text that is: PostgreSQL's 'now', 'today',
'tomorrow' and 'yesterday' depend on the database's clock, as now() does.

sql_kinds.py says which expressions are dates. Text is read as one where a cast asks for it, and
a constant or parameter also where it takes the type of what it is used with.
"""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from sqlglot import exp
from sqlglot.optimizer.scope import Scope

from sidewit.domain.dialect import cast_value
from sidewit.validation.comparisons import NODES as COMPARISONS
from sidewit.validation.comparisons import Comparison
from sidewit.validation.functions import arguments, function_name
from sidewit.validation.sql_analysis import SqlAnalysis
from sidewit.validation.sql_kinds import (
    ARRAYS,
    DATES,
    JSON_OPERATORS,
    KindAnalysis,
    one_of,
    ordered,
)
from sidewit.validation.sql_values import DATABASE, UNKNOWN, ValueAnalysis, ValueOrigin

_WORDS = ("now", "today", "tomorrow", "yesterday")
# PostgreSQL reads these as whole runs of letters anywhere: '10:00yesterday' yes, 'todayx' no.
_SPECIAL_DATE_WORD = re.compile(rf"(?<![a-z])(?:{'|'.join(_WORDS)})(?![a-z])", re.I)
_CLOCKS = frozenset(
    """
now clock_timestamp statement_timestamp transaction_timestamp timeofday
current_date current_time current_timestamp localtime localtimestamp
""".split()
)


def special_time_literal(value: str) -> bool:
    # In the text of an array or range, quotes and backslashes are not part of a value.
    return _SPECIAL_DATE_WORD.search(re.sub(r'["\\]', "", value)) is not None


def is_current_time(node: exp.Expression) -> bool:
    if isinstance(node, exp.Cast) and isinstance(node.this, exp.Literal) and node.this.is_string:
        return node.to.is_type(*exp.DataType.TEMPORAL_TYPES) and (
            special_time_literal(node.this.this)
        )
    name = function_name(node)
    # age(x) with a single argument is measured from current_date.
    return name in _CLOCKS or (name == "age" and len(arguments(node)) == 1)


Operand = tuple[Scope, exp.Expression]


@dataclass(frozen=True)
class DateInput:
    node: exp.Expression  # the cast, function or operator that reads a date
    values: list[ValueOrigin]  # of one operand
    certain: bool  # False: of a type that Sidewit does not know, which may be a date


_RETURN_ONE_OF_SEVERAL = frozenset("case coalesce greatest least lag lead".split())
# These take text on their right, whatever is on their left.
_TEXT_OPERATORS = (
    *JSON_OPERATORS,
    *(exp.Like, exp.ILike, exp.SimilarTo, exp.RegexpLike, exp.RegexpILike, exp.Escape),
    exp.Collate,
)
# These, and the JSON operators, read their first operand as JSON or bytes, where a letter can
# be written as its number.
_DECODING_FUNCTIONS = frozenset(
    """
encode decode json_extract_path json_extract_path_text json_array_elements
jsonb_array_elements json_each jsonb_each
""".split()
)


class DateInputs(ValueAnalysis):
    """The values are the constants and parameters that an operand may return as they are, and
    UNKNOWN for text that the query puts together and could spell one of the words."""

    def __init__(
        self, analysis: SqlAnalysis, kinds: KindAnalysis, parameters: dict[str, Any] | None
    ):
        super().__init__(analysis)
        self.kinds = kinds
        self.parameters = parameters

    def all(self, comparisons: Iterable[tuple[Scope, Comparison]]) -> Iterator[DateInput]:
        for scope in self.analysis.scopes:
            for node in self.analysis.owned(scope, exp.Expression):
                if (converted := _converted(node)) is not None:
                    kind = self.kinds.of(scope, node)
                    if kind in DATES or kind == "unknown":
                        yield DateInput(node, self.values(scope, converted), kind in DATES)
                elif dates := _date_arguments(node):
                    yield from self._typed(node, [(scope, date) for date in dates], date=True)
                else:
                    yield from self._typed(node, [(scope, o) for o in self._one_type(scope, node)])
            for column in self._columns(scope):
                yield from self._typed(None, column)
        for scope, comparison in comparisons:
            if comparison.op != "like":
                right = self._compared(scope, comparison)
                yield from self._typed(comparison.node, [(scope, comparison.left), *right])

    def _typed(
        self, node: exp.Expression | None, operands: list[Operand | None], date: bool = False
    ) -> Iterator[DateInput]:
        """Operands of one type: that of those which have one, unless they are said to be dates.
        PostgreSQL refuses text that has a type there, so it does no harm to report a word in it."""
        kinds = ["unknown" if operand is None else self.kinds.of(*operand) for operand in operands]
        certain = date or not DATES.isdisjoint(kinds)
        if not certain and "unknown" not in kinds:
            return
        for operand, kind in zip(operands, kinds, strict=True):
            if operand is not None and kind in ("untyped", "text"):
                yield DateInput(node or operand[1], self.values(*operand), certain)

    def _one_type(self, scope: Scope, node: exp.Expression) -> list[exp.Expression]:
        """The operands of `node` to which PostgreSQL gives one type, except in comparisons."""
        name = function_name(node)
        if name in _RETURN_ONE_OF_SEVERAL:
            return one_of(node) or []
        if name == "array_position":
            return arguments(node)[:2]
        if isinstance(node, exp.Array):  # not ARRAY(SELECT ...)
            return [e for e in node.expressions if not isinstance(e, exp.Select | exp.SetOperation)]
        if isinstance(node, exp.In):  # comparisons only have it with each of the others
            return [node.this, *node.expressions]
        if isinstance(node, exp.WithinGroup):  # rank('today') WITHIN GROUP (ORDER BY paid_at)
            return [*node.this.expressions, *ordered(node)]
        if isinstance(node, exp.Overlaps):
            return [*node.this.unnest().expressions, *node.expression.unnest().expressions]
        if isinstance(node, exp.Binary) and not isinstance(
            node, (exp.Connector, *COMPARISONS, *_TEXT_OPERATORS)
        ):
            operands = [node.this, node.expression]
            kinds = [self.kinds.of(scope, operand) for operand in operands]
            if isinstance(node, exp.DPipe) and ARRAYS.isdisjoint(kinds):
                return []  # || of anything but arrays is of text
            return operands
        return []

    def _columns(self, scope: Scope) -> Iterator[list[Operand | None]]:
        """What each column of a set operation or VALUES is in its arms or rows."""
        if isinstance(scope.expression, exp.SetOperation | exp.Values):
            # The columns of the first arm may not be known.
            arms = map(self.analysis.outputs, [scope, *scope.set_operation_scopes])
            for position in range(max(len(outputs or []) for outputs in arms)):
                yield self.analysis.written((scope, position))

    def _compared(self, scope: Scope, comparison: Comparison) -> list[Operand | None]:
        if comparison.right is None:
            return []  # a row and a composite value, which PostgreSQL does not convert
        if comparison.column is None:
            return [(scope, comparison.right)]
        query = self.scopes.get(id(comparison.right))
        return [None] if query is None else self.analysis.written((query, comparison.column))

    def texts(self, value: ValueOrigin) -> list[str] | None:
        """The texts that a value can be, as far as the query and its inputs say; None if it is
        put together in a way that is not known."""
        if value.kind == "unknown":
            return None
        found: Any = None
        if isinstance(value.expression, exp.Literal):
            found = value.expression.this
        elif isinstance(value.expression, exp.Placeholder) and self.parameters is not None:
            found = self.parameters.get(value.expression.name)
        texts = [t for t in (found if isinstance(found, list) else [found]) if isinstance(t, str)]
        for target in value.casts:
            texts = [cast_value(text, target) for text in texts]
            if None in texts:
                return None
        return texts

    def values(
        self,
        scope: Scope,
        node: exp.Expression,
        seen: frozenset[tuple[int, int, bool]] = frozenset(),
        elements: bool = False,
    ) -> list[ValueOrigin]:
        return super().values(scope, node, seen)  # a word is found in the text of an array too

    def _resolve_values(
        self,
        scope: Scope,
        node: exp.Expression,
        seen: frozenset[tuple[int, int, bool]],
        elements: bool,
    ) -> list[ValueOrigin]:
        if self.kinds.of(scope, node) in DATES | {"other"}:
            return [DATABASE]  # no text: what it was read from is an input of its own
        if (operands := one_of(node)) is not None:
            return [value for operand in operands for value in self.values(scope, operand, seen)]
        if isinstance(node, exp.Tuple):  # ROW('today', 1)::order_item
            return [value for part in node.expressions for value in self.values(scope, part, seen)]
        return super()._resolve_values(scope, node, seen, elements)

    def _computed(
        self, scope: Scope, node: exp.Expression, seen: frozenset[tuple[int, int, bool]]
    ) -> list[ValueOrigin]:
        """Text of the database may be anything already. Without its letters, those of the
        constants have to make up a word."""
        operands, decoded = list(node.iter_expressions()), isinstance(node, JSON_OPERATORS)
        if decoded:
            operands = [node.this]
        elif function_name(node) in _DECODING_FUNCTIONS:
            operands, decoded = arguments(node)[:1], True
        values = [value for operand in operands for value in self.values(scope, operand, seen)]
        if all(value.kind == "database" and value.letters is None for value in values):
            return [DATABASE]
        letters: set[str] = set()
        for value in values:
            if decoded or (texts := self.texts(value)) is None:
                return [UNKNOWN]
            letters.update("".join(texts).lower(), value.letters or ())
        if any(letters.issuperset(word) for word in _WORDS):
            return [UNKNOWN]
        return [ValueOrigin("database", letters=frozenset(letters))]


def _converted(node: exp.Expression) -> exp.Expression | None:
    """`x` of `x::date` and `date(x)`."""
    if isinstance(node, exp.Cast):
        return node.this
    return arguments(node)[0] if function_name(node) == "date" and arguments(node) else None


def _date_arguments(node: exp.Expression) -> list[exp.Expression]:
    """The arguments of functions that are dates even if all of them are untyped constants."""
    if isinstance(node, exp.AtTimeZone):
        return [node.this]
    name = function_name(node)
    if name == "date_trunc":  # ('day', x)
        return arguments(node)[1:2]
    if name == "generate_series":  # (start, end, step)
        return arguments(node)[:2]
    return arguments(node) if name == "age" else []
