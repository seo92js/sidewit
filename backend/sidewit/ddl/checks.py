"""Reads the values a CHECK constraint allows for a column, when it lists them."""

from collections.abc import Mapping
from dataclasses import dataclass

from sqlglot import exp

from sidewit.domain.context import ScalarValue
from sidewit.domain.dialect import (
    Dialect,
    cast_value,
    unbounded_text,
    user_type_identity,
)
from sidewit.domain.params import exact_number
from sidewit.sql import parse_query


class CheckValueError(ValueError):
    pass


# Labels by the (schema, name) of their enum type.
Enums = Mapping[tuple[str, str], list[str]]


def common_values(first: list[ScalarValue], second: list[ScalarValue]) -> list[ScalarValue]:
    """In the first list's order."""
    keys = {_key(value) for value in second}
    return [value for value in first if _key(value) in keys]


def _key(value: ScalarValue) -> tuple[bool, ScalarValue]:
    return isinstance(value, bool), value  # True is not the number 1


@dataclass(frozen=True)
class ValueList:
    """The values a condition allows for one column. A CHECK only rejects rows for which it is
    false, so NULL always passes and is not listed."""

    values: list[ScalarValue] | None  # None: the condition lists them, but not readably
    unreadable: bool = False  # some value is not a plain literal

    def and_(self, other: "ValueList") -> "ValueList":
        if self.values is None or other.values is None:
            values = other.values if self.values is None else self.values
        else:
            values = common_values(self.values, other.values)
        return ValueList(values, self.unreadable or other.unreadable)

    def or_(self, other: "ValueList") -> "ValueList":
        if self.values is None or other.values is None:
            return ValueList(None, True)
        values = {_key(value): value for value in [*self.values, *other.values]}
        return ValueList(list(values.values()), self.unreadable or other.unreadable)


def value_lists(condition: str, dialect: Dialect, enums: Enums) -> dict[str, ValueList]:
    """The columns a CHECK limits to listed values. Raises SqlError for a condition the SQL
    parser cannot read."""
    select = parse_query(f"SELECT CAST({condition} AS boolean)", dialect).tree
    return _Reader(enums).conditions(select.expressions[0].this)


@dataclass(frozen=True)
class _Reader:
    enums: Enums

    def conditions(self, condition: exp.Expression) -> dict[str, ValueList]:
        condition = condition.unnest()
        if isinstance(condition, exp.And):
            lists: dict[str, ValueList] = {}
            for term in condition.flatten():
                for column, found in self.conditions(term).items():
                    lists[column] = lists[column].and_(found) if column in lists else found
            return lists
        if isinstance(condition, exp.Or):
            # A branch that does not limit the column lets any value pass.
            lists, *branches = [self.conditions(term) for term in condition.flatten()]
            for branch in branches:
                lists = {c: found.or_(branch[c]) for c, found in lists.items() if c in branch}
            return lists
        if isinstance(condition, exp.Is):
            # IS NULL allows no other value; IS NOT NULL (`negate`) says nothing about them.
            null = isinstance(condition.expression, exp.Null) and not condition.args.get("negate")
            column = _column(condition.this) if null else None
            return {} if column is None else {column.name: ValueList([])}
        return self._comparison(condition)

    def _comparison(self, condition: exp.Expression) -> dict[str, ValueList]:
        """`col IN (...)`, `col = value` (either way round) or `col = ANY (ARRAY[...])`."""
        column = _column(condition.this) if condition.this is not None else None
        elements: list[exp.Expression] | None = None
        casts: list[exp.DataType] = []  # of the whole array, the outer one first
        if isinstance(condition, exp.In) and condition.expressions:
            elements = condition.expressions
        elif isinstance(condition, exp.EQ) and isinstance(condition.expression, exp.Any):
            array = condition.expression.this
            while isinstance(array, exp.Paren | exp.Cast):
                casts += [array.to] if isinstance(array, exp.Cast) else []
                array = array.this
            elements = array.expressions if isinstance(array, exp.Array) else None
        elif isinstance(condition, exp.EQ):
            left, right = condition.this, condition.expression
            elements = [right]
            if column is None:
                column, elements = _column(right), [left]
        else:
            return {}
        if column is None or any(e.find(exp.Column) for e in elements or []):
            return {}  # not a list for one column
        values: list[ScalarValue] | None = None if elements is None else []
        for element in elements or []:
            value = self._literal(element)
            for to in reversed(casts):
                value = self._cast(value, _element_type(to))
            if value is None:
                values = None
                break
            assert values is not None
            values.append(value)
        found = ValueList(None, True) if values is None else ValueList([]).or_(ValueList(values))
        return {column.name: found}

    def _literal(self, node: exp.Expression) -> ScalarValue | None:
        """The value of 'A', 'A'::varchar, -1, '1'::integer (the number 1), 'true'::boolean.
        None when it is not a literal, or a cast whose result cannot be stated exactly
        ('1.5'::integer is an error; dates and the like are not imported)."""
        node = node.unnest()
        if isinstance(node, exp.Cast):
            return self._cast(self._literal(node.this), node.to)
        if isinstance(node, exp.Literal):
            return node.this if node.is_string else _number(node.this)
        if isinstance(node, exp.Neg):
            if isinstance(node.this, exp.Literal) and node.this.is_number:
                return _number("-" + node.this.this)
            inner = self._literal(node.this)  # `::` binds tighter than minus
            is_number = isinstance(inner, int | float) and not isinstance(inner, bool)
            return -inner if is_number else None
        return bool(node.this) if isinstance(node, exp.Boolean) else None

    def _cast(self, value: ScalarValue | None, to: exp.DataType) -> ScalarValue | None:
        if value is None:
            return None
        identity = user_type_identity(to)
        if identity is not None:
            # Only an enum declared by this DDL can prove a label-preserving cast.
            return value if value in self.enums.get(identity, []) else None
        if to.is_type(exp.DataType.Type.BPCHAR) and not to.expressions:
            # How PostgreSQL writes the values of a char(n) column; trailing spaces are padding.
            return value.rstrip(" ") if isinstance(value, str) else None
        return cast_value(value, to)


def _number(text: str) -> int | float:
    number = exact_number(text)
    if number is None:
        raise CheckValueError(
            f"Numeric CHECK value {text} must be finite and representable exactly."
        )
    return number


def _column(node: exp.Expression) -> exp.Column | None:
    """The column a value list constrains: `col`, or `(col)::text` as pg_dump writes a
    varchar column. Only an unbounded text cast keeps the column's value; a list on
    `col::varchar(1)` constrains a truncation, not the column itself."""
    node = node.unnest()
    while isinstance(node, exp.Cast) and unbounded_text(node.to):
        node = node.this.unnest()
    is_name = isinstance(node, exp.Column) and isinstance(node.this, exp.Identifier)
    return node if is_name else None


def _element_type(to: exp.DataType) -> exp.DataType:
    """`text[]` -> text."""
    inner = to.expressions[0] if to.is_type(exp.DataType.Type.ARRAY) and to.expressions else to
    return inner if isinstance(inner, exp.DataType) else to
