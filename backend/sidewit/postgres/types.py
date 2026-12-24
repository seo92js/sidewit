"""PostgreSQL's type names (gram.y: Typename) and what they refer to."""

from typing import NamedTuple

from sidewit.postgres.keywords import COLUMN_NAME, FUNCTION_OR_TYPE, RESERVED
from sidewit.postgres.tokens import Lexer, TokenReader, spelled, written

# The types of pg_catalog, which PostgreSQL searches first (versions 14 to 18), without arrays
# and pseudo-types; and the names CREATE TABLE takes for an integer with a sequence.
BUILT_IN_TYPES = frozenset(
    """
bigserial bit bool box bpchar bytea char cid cidr circle date datemultirange daterange float4
float8 inet int2 int4 int4multirange int4range int8 int8multirange int8range interval json jsonb
jsonpath line lseg macaddr macaddr8 money name numeric nummultirange numrange oid path pg_lsn
pg_snapshot point polygon refcursor regclass regcollation regconfig regdictionary regnamespace
regoper regoperator regproc regprocedure regrole regtype serial serial2 serial4 serial8
smallserial text tid time timestamp timestamptz timetz tsmultirange tsquery tsrange
tstzmultirange tstzrange tsvector txid_snapshot uuid varbit varchar xid xid8 xml
""".split()
)
# What the grammar's own names stand for, if they take no modifiers.
_FIXED = {
    **{"SMALLINT": "int2", "INT": "int4", "INTEGER": "int4", "BIGINT": "int8"},
    **{"REAL": "float4", "BOOLEAN": "bool", "JSON": "json"},
}
# The usual way to write some stored names.
_USUAL = {
    **{"int2": "smallint", "int4": "int", "int8": "bigint", "float4": "real", "bool": "boolean"},
    **{"float8": "double precision", "numeric": "decimal", "char": '"char"'},
}
_INTERVAL_FIELDS = {
    "YEAR": ("MONTH",),
    "MONTH": (),
    "DAY": ("HOUR", "MINUTE", "SECOND"),
    "HOUR": ("MINUTE", "SECOND"),
    "MINUTE": ("SECOND",),
    "SECOND": (),
}


class TypeName(NamedTuple):
    """A type by the name the database stores: `int4` for INTEGER, `varchar` with `(20)` for
    CHARACTER VARYING(20)."""

    name: str
    schema: str | None = None
    modifiers: str = ""  # `(10, 2)`; of an interval also ` day to second`
    dimensions: int = 0  # of an array

    @property
    def identity(self) -> tuple[str, str]:
        """(schema, name). A name without a schema is a built-in type or one of the public
        schema (search_path is not evaluated)."""
        if self.schema is not None:
            return self.schema, self.name
        return "pg_catalog" if self.name in BUILT_IN_TYPES else "public", self.name

    @property
    def built_in(self) -> bool:
        return self.identity[0] == "pg_catalog"

    def __str__(self) -> str:
        return self.unmodified() + self.modifiers + "[]" * self.dimensions

    def unmodified(self) -> str:
        """The name in the spelling people use, `int` for `int4`."""
        if not self.built_in:
            names = (self.schema, self.name) if self.schema else (self.name,)
            return ".".join(spelled(name, RESERVED | COLUMN_NAME) for name in names)
        if self.name == "bpchar" and self.modifiers:
            return "char"
        return _USUAL.get(self.name, self.name)


def parse_type(text: str) -> TypeName:
    """The type a text names. Raises SqlSyntaxError."""
    reader = TypeReader(list(Lexer(text)))
    type_ = reader.type_name()
    if reader:
        raise reader.expected("the end of the type")
    return type_


class TypeReader(TokenReader):
    def type_name(self) -> TypeName:
        type_ = self._interval_type() or self._grammar_type() or self._other_type()
        if type_ is None:
            raise self.expected("a type")
        return type_._replace(dimensions=self._dimensions())

    def _dimensions(self) -> int:
        if self.accept("ARRAY"):
            if self.accept_symbol("["):
                self._integer()
                self._close("]")
            return 1
        count = 0
        while self.accept_symbol("["):
            if not self.at_symbol("]"):
                self._integer()
            self._close("]")
            count += 1
        return count

    def _grammar_type(self) -> TypeName | None:
        """A type that the grammar has a rule for, except INTERVAL."""
        if (token := self.token) is None or token.kind != "word":
            return None
        if (fixed := _FIXED.get(token.text.upper())) is not None:
            self._position += 1
            return TypeName(fixed)
        if self.accept("DOUBLE", "PRECISION"):
            return TypeName("float8")
        if self.accept("FLOAT"):
            bits = int(self._length()[1:-1] or 53)
            if not 1 <= bits <= 53:
                raise self.error("the precision of FLOAT must be from 1 to 53.")
            return TypeName("float4" if bits <= 24 else "float8")
        for word in ("TIME", "TIMESTAMP"):
            if self.accept(word):
                length = self._length()
                if self.accept("WITH", "TIME", "ZONE"):
                    return TypeName(f"{word.lower()}tz", modifiers=length)
                self.accept("WITHOUT", "TIME", "ZONE")
                return TypeName(word.lower(), modifiers=length)
        if self._accept_one(("DECIMAL", "DEC", "NUMERIC")):
            return TypeName("numeric", modifiers=self._modifiers())
        if self.accept("BIT"):
            name = "varbit" if self.accept("VARYING") else "bit"
            return TypeName(name, modifiers=self._modifiers())
        if self.accept("VARCHAR"):
            return TypeName("varchar", modifiers=self._length())
        if self.at("NATIONAL", "CHARACTER") or self.at("NATIONAL", "CHAR"):
            self._position += 1
        if not self._accept_one(("CHARACTER", "CHAR", "NCHAR")):
            return None
        if self.accept("VARYING"):
            return TypeName("varchar", modifiers=self._length())
        return TypeName("bpchar", modifiers=self._length() or "(1)")

    def _interval_type(self) -> TypeName | None:
        if not self.accept("INTERVAL"):
            return None
        return TypeName("interval", modifiers=self._length() or self._interval_fields())

    def _interval_fields(self) -> str:
        """` year to month`, ` second(3)`."""

        def accept(word: str) -> bool:
            found = self.accept(word)
            if found and word == "SECOND":
                self._length()
            return found

        start = self._position
        for first, others in _INTERVAL_FIELDS.items():
            if accept(first):
                if others and self.accept("TO") and not any(accept(word) for word in others):
                    raise self.expected(" or ".join(others))
                return " " + written(self._tokens[start : self._position]).lower()
        return ""

    def _other_type(self) -> TypeName | None:
        names = []
        while self._accept_word() if names else self._accept_word(RESERVED, COLUMN_NAME):
            names.append(self._tokens[self._position - 1].stored_name())
            if not self.accept_symbol("."):
                schema = names[-2] if len(names) > 1 else None
                if schema == "pg_catalog" and names[-1] in BUILT_IN_TYPES:
                    schema = None
                return TypeName(names[-1], schema, self._modifiers())
        if names:
            raise self.expected("a name")
        return None

    def _modifiers(self) -> str:
        """`(10, 2)`, `(Point, 4326)`."""
        if not self.accept_symbol("("):
            return ""
        found = []
        while True:
            start = self._position
            if self.accept_symbol("-") or self.accept_symbol("+"):
                constant = self._accept_kind("number")
            else:
                constant = (
                    self._accept_kind("number")
                    or self._accept_kind("string")
                    or self._accept_word(RESERVED, FUNCTION_OR_TYPE)
                )
            found.append(written(self._tokens[start : self._position]))
            if constant and self.accept_symbol(")"):
                return f"({', '.join(found)})"
            if not constant or not self.accept_symbol(","):
                raise self.error("the parentheses after a type hold only constants and names.")

    def _length(self) -> str:
        """`(3)`, or nothing."""
        if not self.accept_symbol("("):
            return ""
        length = self._integer()
        self._close(")")
        return f"({length})"

    def _integer(self) -> str:
        token = self.token
        if token is None or token.kind != "number" or not token.text.isdecimal():
            raise self.expected("a whole number")
        self._position += 1
        return token.text

    def _close(self, symbol: str) -> None:
        if not self.accept_symbol(symbol):
            raise self.expected(symbol)
