"""The kind of every value, as far as it decides where PostgreSQL reads text as a date.

PostgreSQL turns text into a date by itself in one case only: a string constant or a parameter
has no type of its own and takes the one that its place asks for. Everything else has a type,
and there text becomes a date only by a cast. To find each text that is read as a date it is
therefore enough to know which expressions are dates, text or neither, and which have no type.
"""

from collections.abc import Collection, Iterable
from typing import Literal

from sqlglot import exp
from sqlglot.optimizer.scope import Scope

from sidewit.domain.dialect import parsed_type
from sidewit.domain.params import DATE_TYPES, InputType, element_type, is_array_type
from sidewit.postgres.functions import POSTGRES_FUNCTIONS
from sidewit.postgres.types import TypeName
from sidewit.validation.functions import arguments, function_name
from sidewit.validation.sql_analysis import ColumnRef, FieldRef, SqlAnalysis

# "date": also a time or timestamp. "range": of dates. "dates", "ranges": an array of them. "text":
# whatever may hold any text, so also json. "other": numbers, booleans, intervals, ... "untyped":
# a string constant, a parameter or NULL. "unknown": of a user-defined type, or not worked out.
Kind = Literal["date", "dates", "range", "ranges", "text", "other", "untyped", "unknown"]
ARRAYS: frozenset[Kind] = frozenset({"dates", "ranges"})
DATES: frozenset[Kind] = ARRAYS | {"date", "range"}

_DATE = frozenset("date time timetz timestamp timestamptz".split())
_DATE_RANGE = frozenset(
    "daterange tsrange tstzrange datemultirange tsmultirange tstzmultirange".split()
)
_NEITHER = frozenset(
    """
bigserial bit bool box cid cidr circle float4 float8 inet int2 int4 int4multirange int4range int8
int8multirange int8range interval line lseg macaddr macaddr8 money numeric nummultirange numrange
oid path pg_lsn pg_snapshot point polygon serial serial2 serial4 serial8 smallserial tid
txid_snapshot uuid varbit xid xid8
""".split()
)

# What the functions of the policy return, if not a number, boolean or interval.
_TEXT_FUNCTIONS = frozenset(
    """
concat concat_ws decode encode initcap left ltrim md5 btrim regexp_replace replace reverse right
rtrim split_part string_agg substr substring timeofday to_char translate trim array_to_string
json_agg json_array json_array_elements json_build_array json_build_object json_extract_path
json_extract_path_text json_typeof jsonb_agg jsonb_array_elements jsonb_build_array
jsonb_build_object jsonb_typeof to_json to_jsonb json_each jsonb_each
""".split()
)
_DATE_FUNCTIONS = frozenset(
    """
date make_date make_timestamptz to_timestamp now clock_timestamp statement_timestamp
transaction_timestamp current_date current_time current_timestamp localtime localtimestamp
""".split()
)
_ELEMENT: dict[Kind, Kind] = {"dates": "date", "ranges": "range"}
_CONTAINER: dict[Kind, Kind] = {"date": "dates", "range": "ranges", "untyped": "text"}
_CONDITIONS = (exp.Predicate, exp.Connector, exp.Not, exp.Boolean, exp.MatchAgainst)
_NUMERIC_OPERATORS = (
    *(exp.Div, exp.Mod, exp.Pow, exp.Distance, exp.Neg, exp.BitwiseNot),
    *(exp.BitwiseAnd, exp.BitwiseOr, exp.BitwiseXor),
    *(exp.BitwiseLeftShift, exp.BitwiseRightShift),
)
JSON_OPERATORS = (
    *(exp.JSONExtract, exp.JSONExtractScalar, exp.JSONBExtract, exp.JSONBExtractScalar),
    exp.JSONBDeleteAtPath,
)


def type_kind(type_: TypeName | None) -> Kind:
    if type_ is None or not type_.built_in:
        # An extension type for text that ignores case; a domain may be over any type.
        return "text" if type_ is not None and type_.name == "citext" else "unknown"
    if type_.name in _DATE:
        return "dates" if type_.dimensions else "date"
    if type_.name in _DATE_RANGE:
        return "ranges" if type_.dimensions else "range"
    return "other" if type_.name in _NEITHER else "text"


def one_of(node: exp.Expression) -> list[exp.Expression] | None:
    """The operands of which `node` returns one as it is (or NULL): the results of CASE, the
    arguments of COALESCE, the argument of MAX. None if it returns something else."""
    if isinstance(node, exp.Case):
        results = [branch.args["true"] for branch in node.args["ifs"]]
        default = node.args.get("default")
        return [*results, default] if default is not None else results
    if isinstance(node, exp.Coalesce | exp.Greatest | exp.Least):
        return [node.this, *node.expressions]
    if isinstance(node, exp.Distinct):  # max(DISTINCT x)
        return node.expressions
    if isinstance(node, exp.WithinGroup) and isinstance(node.this, exp.PercentileDisc):
        return ordered(node)
    if (name := function_name(node)) in {"lag", "lead"}:  # (value, offset, default)
        return [*arguments(node)[:1], *arguments(node)[2:]]
    if name in {"max", "min", "first_value", "last_value", "nth_value"}:
        return arguments(node)[:1]
    if isinstance(node, _RETURN_FIRST) and isinstance(node.this, exp.Expression):
        return [node.this]
    return None


_RETURN_FIRST = (
    *(exp.Alias, exp.Paren, exp.Collate, exp.Subquery, exp.Nullif),
    *(exp.Window, exp.Filter, exp.IgnoreNulls, exp.RespectNulls, exp.Order),
)


def ordered(node: exp.WithinGroup) -> list[exp.Expression]:
    """`x` of `percentile_disc(0.5) WITHIN GROUP (ORDER BY x)`."""
    return [item.this for item in node.expression.expressions]


def common(kinds: Iterable[Kind]) -> Kind:
    """Of values that PostgreSQL gives one type: the first that has a type decides, and
    constants alone are text."""
    unknown = False
    for kind in kinds:
        if kind not in ("untyped", "unknown"):
            return kind
        unknown |= kind == "unknown"
    return "unknown" if unknown else "text"


class KindAnalysis:
    def __init__(
        self,
        analysis: SqlAnalysis,
        fields: dict[FieldRef, str],
        enums: Collection[tuple[str, str]],
        parameters: dict[str, InputType],
    ):
        """`fields`: the types of the Context. `enums`: its user-defined types, by schema and
        name, whose values it lists."""
        self.analysis = analysis
        self.fields = fields
        self.enums = enums
        self.parameters = parameters
        self._scopes = {id(scope.expression): scope for scope in analysis.scopes}
        self._kinds: dict[tuple[int, int], Kind] = {}

    def of(self, scope: Scope, node: exp.Expression) -> Kind:
        """The kind of an expression in `scope`."""
        key = (id(scope), id(node))
        if key not in self._kinds:
            self.analysis.budget.consume()
            self._kinds[key] = "untyped"  # while a recursive query reads itself
            self._kinds[key] = self._resolve(scope, node)
        return self._kinds[key]

    def column(self, column: ColumnRef) -> Kind:
        """The kind of a column of a FROM item or subquery."""
        if (field := self.analysis.stored_field(column)) is not None:
            return self._type(self.fields[field])
        if (value := self.analysis.function_value(column)) is not None:
            kind = self.of(value.scope, value.expression)
            return _ELEMENT.get(kind, kind) if value.elements else kind
        return common(
            "unknown" if written is None else self.of(*written)
            for written in self.analysis.written(column)
        )

    def _type(self, type_: str | exp.DataType) -> Kind:
        named = parsed_type(type_)
        return "other" if named is not None and named.identity in self.enums else type_kind(named)

    def _resolve(self, scope: Scope, node: exp.Expression) -> Kind:
        if isinstance(node, exp.Literal):
            return "untyped" if node.is_string else "other"
        if isinstance(node, exp.Null):
            return "untyped"
        if isinstance(node, exp.Placeholder):
            return self._parameter(node.name)
        if isinstance(node, exp.Cast):
            return self._type(node.to)
        if isinstance(node, exp.Column):
            columns = self.analysis.column_sources(scope, node)
            return common(map(self.column, columns)) if columns else "unknown"
        if isinstance(node, exp.Query) and not isinstance(node, exp.Subquery):
            query = self._scopes.get(id(node))
            return "unknown" if query is None else self.column((query, 0))
        if isinstance(node, exp.Alias | exp.Paren):
            return self.of(scope, node.this)
        if isinstance(node, exp.Nullif):  # as `=` has it, which may be the second one's
            return common(self.of(scope, operand) for operand in (node.this, node.expression))
        if (operands := one_of(node)) is not None:
            return common(self.of(scope, operand) for operand in operands)
        if isinstance(node, exp.WithinGroup):
            return self.of(scope, node.this)
        if isinstance(node, exp.Array):
            kind = common(self.of(scope, element) for element in node.expressions)
            return _CONTAINER.get(kind, kind)
        if isinstance(node, exp.Any | exp.All | exp.Bracket):
            kind = self.of(scope, node.this)
            return _ELEMENT.get(kind, kind)
        if isinstance(node, exp.AtTimeZone):
            return "date"
        if isinstance(node, (*_CONDITIONS, *_NUMERIC_OPERATORS)):
            return "other"
        if isinstance(node, JSON_OPERATORS):
            return "text"
        if isinstance(node, exp.Add | exp.Sub | exp.Mul | exp.DPipe):
            return self._operation(scope, node)
        return self._function(scope, node)

    def _parameter(self, name: str) -> Kind:
        declared = self.parameters.get(name)
        if declared is None:
            return "untyped"
        element = element_type(declared) if is_array_type(declared) else declared
        if element in DATE_TYPES:
            return "dates" if is_array_type(declared) else "date"
        return "untyped" if element == "string" else "other"

    def _operation(self, scope: Scope, node: exp.Binary) -> Kind:
        kinds = [self.of(scope, operand) for operand in (node.this, node.expression)]
        if isinstance(node, exp.DPipe):
            return next((kind for kind in kinds if kind in ARRAYS), "text")
        if "range" in kinds:
            return "range"
        if isinstance(node, exp.Mul):
            return "other"
        if "date" in kinds:
            # date + 1, but the difference of two dates is none, unless one is a time.
            moved = isinstance(node, exp.Add) or kinds == ["date", "other"]
            return "date" if moved else "unknown"
        return "unknown" if "unknown" in kinds else common(kinds)

    def _first(self, scope: Scope, nodes: list[exp.Expression]) -> Kind:
        return self.of(scope, nodes[0]) if nodes else "unknown"

    def _function(self, scope: Scope, node: exp.Expression) -> Kind:
        name = function_name(node)
        if name in {"lower", "upper"}:  # also the bounds of a range
            kind = self._first(scope, arguments(node))
            return {"range": "date", "other": "other"}.get(kind, "text")
        if name == "date_trunc":  # ('day', x), where x may be an interval
            return "other" if self._first(scope, arguments(node)[1:]) == "other" else "date"
        if name == "generate_series":
            kind = common(self.of(scope, bound) for bound in arguments(node)[:2])
            return "date" if kind == "text" else kind  # numbers would have a type
        if name in {"array_agg", "unnest"}:
            kind = common([self._first(scope, arguments(node))])
            return (_CONTAINER if name == "array_agg" else _ELEMENT).get(kind, kind)
        if name in _TEXT_FUNCTIONS:
            return "text"
        if name in _DATE_FUNCTIONS:
            return "date"
        return "other" if name in POSTGRES_FUNCTIONS else "unknown"
