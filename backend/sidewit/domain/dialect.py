import re
from decimal import ROUND_HALF_UP, Decimal, localcontext
from functools import lru_cache
from typing import Literal

from sqlglot import exp

from sidewit.domain.params import ParamType, exact_number
from sidewit.postgres.errors import SqlError
from sidewit.postgres.keywords import FUNCTION_OR_TYPE, RESERVED
from sidewit.postgres.tokens import needs_quotes
from sidewit.postgres.types import TypeName, parse_type

Dialect = Literal["postgresql"]  # v0.1 officially supports PostgreSQL only

_BOOLEAN_WORDS = {"true": True, "yes": True, "false": False, "no": False}


def postgres_bool(text: str) -> bool | None:
    """PostgreSQL boolean input rules; None for text PostgreSQL rejects."""
    word = text.strip().lower()
    if word in {"1", "on"}:
        return True
    if word in {"0", "off", "of"}:
        return False
    matches = {v for full, v in _BOOLEAN_WORDS.items() if word and full.startswith(word)}
    return matches.pop() if len(matches) == 1 else None


def identifier(name: str) -> exp.Identifier:
    """An identifier that resolves to exactly `name`, as the database stores it."""
    return exp.to_identifier(name, quoted=needs_quotes(name, RESERVED | FUNCTION_OR_TYPE))


def unbounded_text(to: exp.DataType) -> bool:
    """`::text` or `::varchar` without a length: casting a string to it keeps the string.
    A length (`::varchar(1)`) or `char` (which is `char(1)`) can truncate."""
    return to.is_type(exp.DataType.Type.TEXT) or (
        to.is_type(exp.DataType.Type.VARCHAR, exp.DataType.Type.NVARCHAR) and not to.expressions
    )


Scalar = str | int | float | bool


_INTEGER_BITS = {
    exp.DataType.Type.SMALLINT: 16,
    exp.DataType.Type.INT: 32,
    exp.DataType.Type.BIGINT: 64,
}


def cast_result_type(source: str, to: exp.DataType) -> str | None:
    """Verified source/target pairs, including modifier validity. None means unsupported.

    These are scalar value categories, not a replacement for PostgreSQL type resolution.
    CHAR, floating point, user-defined types and numeric-to-text formatting are excluded.
    """
    params = _type_params(to)
    if params is None:
        return None
    if to.is_type(exp.DataType.Type.TEXT, exp.DataType.Type.VARCHAR):
        valid = not params or (
            to.is_type(exp.DataType.Type.VARCHAR)
            and len(params) == 1
            and 1 <= params[0] <= 10485760
        )
        return "string" if source == "string" and valid else None
    if to.this in _INTEGER_BITS:
        return "integer" if source in {"string", "integer", "number"} and not params else None
    if to.is_type(exp.DataType.Type.DECIMAL):
        valid = not params or (
            len(params) <= 2
            and 1 <= params[0] <= 1000
            and (len(params) == 1 or -1000 <= params[1] <= 1000)
        )
        return "number" if source in {"string", "integer", "number"} and valid else None
    if to.is_type(exp.DataType.Type.BOOLEAN):
        return "boolean" if source in {"string", "boolean"} and not params else None
    return None


def cast_value(value: Scalar, to: exp.DataType) -> Scalar | None:
    """Evaluate only cast pairs declared by cast_result_type; None is never success.

    Python scalar types preserve string versus numeric input between casts. SQL numeric
    literals must enter as numbers. Integral narrowing validates the target's bounds.
    """
    source = (
        "boolean"
        if isinstance(value, bool)
        else "integer"
        if isinstance(value, int)
        else "number"
        if isinstance(value, float)
        else "string"
    )
    result = cast_result_type(source, to)
    if result is None:
        return None
    params = _type_params(to) or []
    if result == "string":
        return value[: params[0]] if params else value
    if result == "boolean":
        return value if isinstance(value, bool) else postgres_bool(value)
    if isinstance(value, str):
        word = value.strip()
        if result == "integer" and not re.fullmatch(r"[+-]?[0-9]+", word):
            return None  # text-to-int does not accept decimal points or exponents
        number = exact_number(word)
        if number is None:
            return None
    else:
        number = value
    decimal = Decimal(repr(number) if isinstance(number, float) else number)
    if result == "integer":
        integer = int(_round(decimal, 0))
        bits = _INTEGER_BITS[to.this]
        return integer if -(2 ** (bits - 1)) <= integer < 2 ** (bits - 1) else None
    if not params:
        return number
    precision, scale = params[0], params[1] if len(params) > 1 else 0
    rounded = _round(decimal, scale)
    if rounded and rounded.copy_abs().adjusted() >= precision - scale:
        return None
    return exact_number(str(rounded))


def _round(number: Decimal, scale: int) -> Decimal:
    # PostgreSQL numeric precision is independent of Python's default 28-digit context.
    # Reserve one extra digit for carry (9.99 -> 10.0); do not mutate global precision.
    with localcontext() as context:
        context.prec = max(28, len(number.as_tuple().digits), number.adjusted() + scale + 2)
        return number.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)


def _type_params(to: exp.DataType) -> list[int] | None:
    """`varchar(20)` -> [20], `numeric(4, 2)` -> [4, 2]."""
    params = []
    for param in to.expressions:
        value = param.this if isinstance(param, exp.DataTypeParam) else param
        if not (isinstance(value, exp.Literal) and value.is_int):
            return None
        params.append(int(value.this))
    return params


_SCALAR_TYPES: dict[str, ParamType] = {
    **dict.fromkeys(("int2", "int4", "int8"), "integer"),
    **dict.fromkeys(("smallserial", "serial", "bigserial"), "integer"),
    **dict.fromkeys(("serial2", "serial4", "serial8"), "integer"),
    **dict.fromkeys(("numeric", "float4", "float8"), "number"),
    "bool": "boolean",
    **dict.fromkeys(("text", "varchar", "bpchar", "uuid"), "string"),
    "date": "date",
    **dict.fromkeys(("timestamp", "timestamptz"), "date-time"),
}


def parsed_type(type_: str | exp.DataType) -> TypeName | None:
    """The type that a text or a cast in a query names, or None if the text names none."""
    return _parsed_type(type_ if isinstance(type_, str) else type_.sql(dialect="postgres"))


@lru_cache(maxsize=4096)
def _parsed_type(text: str) -> TypeName | None:
    try:
        return parse_type(text)
    except SqlError:
        return None


def scalar_type(text: str) -> ParamType | None:
    """The kind of value a column of this type holds. None for the rest, which fails closed:
    arrays, json, time, interval, money, and user-defined or extension types such as citext."""
    type_ = parsed_type(text)
    if type_ is None or type_.dimensions or not type_.built_in:
        return None
    return _SCALAR_TYPES.get(type_.name)


def holds_text(text: str) -> bool:
    """Whether values of a column of this type are written as text: text itself, a user-defined
    or extension type (an enum, citext), or an array of either."""
    type_ = parsed_type(text)
    return type_ is not None and (not type_.built_in or _SCALAR_TYPES.get(type_.name) == "string")


def user_type_identity(type_: str | exp.DataType) -> tuple[str, str] | None:
    """(schema, name) of the user-defined type of a Context field (text) or of a cast in a
    query. None for built-in types and arrays."""
    named = parsed_type(type_)
    return None if named is None or named.built_in or named.dimensions else named.identity
