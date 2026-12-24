"""How PostgreSQL's parser reads a query: the SELECT part of its grammar (gram.y).

This is the only check of syntax. SQLGlot drops a trailing comma, skips a missing operand and
takes the syntax of other databases, so what it reads may still fail in PostgreSQL. No tree is
built here: the result holds only what SQLGlot's tree does not tell reliably. No table, type or
function is looked up.
"""

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

from sidewit.postgres.errors import SqlComplexityError, SqlSyntaxError, StatementNotAllowedError
from sidewit.postgres.functions import TRIMS
from sidewit.postgres.keywords import COLUMN_NAME, FUNCTION_OR_TYPE, NEEDS_AS, RESERVED
from sidewit.postgres.tokens import Token, spelled, written
from sidewit.postgres.types import TypeName, TypeReader

MAX_NESTING = 32

# Operator precedence, lowest first.
_OR, _AND, _NOT, _IS, _COMPARE, _MATCH, _OTHER = range(1, 8)
_ADD, _MULTIPLY, _POWER, _AT, _COLLATE, _SIGN, _CAST = range(8, 15)
_NOT_CHAINED = {_IS, _COMPARE, _MATCH}  # `a = b = c` needs parentheses
_WORD_LEVELS = {
    **{"OR": _OR, "AND": _AND, "IS": _IS, "ISNULL": _IS, "NOTNULL": _IS},
    **dict.fromkeys(("BETWEEN", "IN", "LIKE", "ILIKE", "SIMILAR"), _MATCH),
    **{"OPERATOR": _OTHER, "AT": _AT, "COLLATE": _COLLATE},
}
_SYMBOL_LEVELS = {
    **dict.fromkeys(("=", "<", ">", "<=", ">=", "<>", "!="), _COMPARE),
    **{"+": _ADD, "-": _ADD, "*": _MULTIPLY, "/": _MULTIPLY, "%": _MULTIPLY, "^": _POWER},
    "::": _CAST,
}
_OPERATOR = re.compile(r"(?!=>$)[~!@#^&|`?+\-*/%<>=]+")
_NUMBER = re.compile(r"([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?")

_SET_OPERATIONS = ("UNION", "INTERSECT", "EXCEPT")
_AFTER_SELECT = ("ORDER", "LIMIT", "OFFSET", "FETCH", "FOR")
_AFTER_COLUMNS = (
    *("INTO", "FROM", "WHERE", "GROUP", "HAVING", "WINDOW"),
    *_SET_OPERATIONS,
    *_AFTER_SELECT,
)
_DATA_CHANGES = ("INSERT", "UPDATE", "DELETE", "MERGE")
_JOINS = ("JOIN", "CROSS", "NATURAL", "LEFT", "RIGHT", "FULL", "INNER")
# Functions called without parentheses; the clocks may take a precision.
_SESSION = (
    *("CURRENT_CATALOG", "CURRENT_DATE", "CURRENT_ROLE", "CURRENT_USER", "SESSION_USER"),
    *("SYSTEM_USER", "USER"),
)
_CLOCKS = ("CURRENT_TIME", "CURRENT_TIMESTAMP", "LOCALTIME", "LOCALTIMESTAMP")
# Their arguments have clauses of their own, which are not read.
_UNREAD = (
    *("JSON_ARRAYAGG", "JSON_OBJECTAGG", "JSON_SERIALIZE", "JSON_TABLE", "MERGE_ACTION"),
    *("XMLCONCAT", "XMLELEMENT", "XMLEXISTS", "XMLFOREST", "XMLPARSE", "XMLPI", "XMLROOT"),
    *("XMLSERIALIZE", "XMLTABLE"),
)
_NORMAL_FORMS = ("NFC", "NFD", "NFKC", "NFKD")
# With PostgreSQL's abbreviations (datetime.c). It looks an unknown one up only when it runs.
_EXTRACT_FIELDS = frozenset(
    """
c cent centuries century d day days decade decades decs dow doy epoch h hour hours hr hrs isodow
isoyear j jd julian m microsecon microsecond microseconds mil millennia millennium millisecon
millisecond milliseconds mils min mins minute minutes mon mons month months ms msec mseconds msecs
qtr quarter s sec second seconds secs timezone timezone_h timezone_hour timezone_m timezone_minute
us usec usecond useconds usecs w week weeks y year years yr yrs
""".split()
)


class Operand(NamedTuple):
    """An operation that is an operand of another one without parentheses around it: `b * c`
    in `a + b * c`. Also one in GROUPING SETS, CUBE or ROLLUP."""

    start: int  # of its tokens
    end: int
    operator: str  # the one it applies last
    of: str
    side: Literal["left", "right"]


class WrittenType(NamedTuple):
    """Where a type is written that a value is converted to."""

    end: int  # of its tokens
    type: TypeName
    constant: int | None  # the string of `date '2024-01-01'`


class Call(NamedTuple):
    function: str
    position: int  # of the token with its name
    arguments: int | None  # how many; None for `count(*)`


@dataclass
class QueryReading:
    # As the database looks them up: `lower`, `"Lower"`, `pg_catalog.lower`. Also those with a
    # syntax of their own: `coalesce`, `extract`, `current_date`.
    functions: set[str] = field(default_factory=set)
    # Those with a list of arguments. The grammar itself counts them in `extract(... FROM ...)`.
    calls: list[Call] = field(default_factory=list)
    operators: set[str] = field(default_factory=set)
    placeholders: set[str] = field(default_factory=set)  # as written, also `$1`, `?` and `%s`
    selects_star: bool = False  # `*` or `t.*` as an output column
    # The tokens that name a table, a column, an alias or an argument.
    names: set[int] = field(default_factory=set)
    types: dict[int, WrittenType] = field(default_factory=dict)  # by their first token
    operands: set[Operand] = field(default_factory=set)
    # Tokens that mean nothing: LATERAL before a function, the name in `t.* AS x`, and parentheses
    # around a whole query or join, as in `((SELECT 1))`. The clauses after `(SELECT 1)` in
    # `(SELECT 1) LIMIT 2` are clauses of that SELECT.
    redundant: set[int] = field(default_factory=set)
    # The arguments of functions that are not read (_UNREAD): start, end.
    unread: dict[int, int] = field(default_factory=dict)
    aliased_joins: set[int] = field(default_factory=set)  # the `(` of `(a JOIN b ON c) AS d`
    # Functions and queries in FROM without an alias: the last token, and the name they have.
    unnamed: dict[int, str] = field(default_factory=dict)
    value_lists: dict[int, int] = field(default_factory=dict)  # `VALUES (1), (2)`: start, end


def read_query(tokens: Sequence[Token]) -> QueryReading:
    """Raises SqlSyntaxError where PostgreSQL's parser would, for a statement that starts with
    SELECT, WITH, VALUES or a parenthesis, and StatementNotAllowedError where the statement
    writes or locks. Placeholders of other tools (`?`, `%s`) pass: a later check explains why
    they are not accepted."""
    try:
        reader = _Query(tokens)
        reader.query()
        if reader:
            raise reader.unexpected()
    except RecursionError:
        raise SqlComplexityError from None
    return reader.found


class _Query(TypeReader):
    def __init__(self, tokens: Sequence[Token]) -> None:
        super().__init__(tokens)
        self.found = QueryReading()
        self._closing = _pairs(tokens)

    # helpers ----------------------------------------------------------------------------

    def unexpected(self) -> SqlSyntaxError:
        token = self.token
        if token is None:
            return self.error("the statement is not complete.")
        hint = ""
        if token.kind == "word" and token.text.upper() in RESERVED | FUNCTION_OR_TYPE:
            hint = " (a reserved keyword needs double quotes to be a name)"
        return self.error(f"{token} is not expected here{hint}.")

    def _coming(self, offset: int) -> Token | None:
        position = self._position + offset
        return self._tokens[position] if position < len(self._tokens) else None

    def _word(self, offset: int = 0) -> str:
        """The unquoted word at this distance, in upper case, or ''."""
        token = self._coming(offset)
        return token.text.upper() if token is not None and token.kind == "word" else ""

    def _symbol(self, offset: int = 0) -> str:
        token = self._coming(offset)
        return token.text if token is not None and token.kind == "symbol" else ""

    def _require(self, *words: str) -> None:
        if not self.accept(*words):
            raise self.unexpected()

    def _require_one(self, words: Iterable[str]) -> None:
        if not self._accept_one(words):
            raise self.unexpected()

    def _require_symbol(self, text: str) -> None:
        if not self.accept_symbol(text):
            raise self.unexpected()

    def _items(self, read: Callable[[], object]) -> int:
        """One or more, separated by commas; returns how many."""
        read()
        count = 1
        while self.accept_symbol(","):
            read()
            count += 1
        return count

    def _in_parentheses[Read](self, read: Callable[[], Read]) -> Read:
        self._require_symbol("(")
        found = read()
        self._require_symbol(")")
        return found

    def _expressions(self) -> int:
        return self._items(self.expression)

    # names ------------------------------------------------------------------------------

    def _accept_name(self, *excluded: frozenset[str]) -> bool:
        """A quoted name or a word in none of these keyword categories, for anything but a
        function, a type or an operator."""
        found = self._accept_word(*excluded)
        if found:
            self.found.names.add(self._position - 1)
        return found

    def _accept_column_name(self) -> bool:
        """Also the name of a table or an alias (gram.y: ColId)."""
        return self._accept_name(RESERVED, FUNCTION_OR_TYPE)

    def _name(self) -> None:
        if not self._accept_column_name():
            raise self.unexpected()

    def _label(self) -> None:
        """After AS or a dot, where every keyword is a name."""
        if not self._accept_name():
            raise self.unexpected()

    def _qualified_name(self) -> None:
        self._name()
        while self.accept_symbol("."):
            self._label()

    def _names(self) -> None:
        self._in_parentheses(lambda: self._items(self._name))

    # queries ----------------------------------------------------------------------------

    def _encloses_query(self, opening: int | None = None) -> bool:
        """The parentheses that open here hold a query, not an expression or a join."""
        if opening is None:
            if not self.at_symbol("("):
                return False
            opening = self._position
        first, second = self._tokens[opening + 1], self._tokens[opening + 2 : opening + 3]
        if first.kind == "word":
            if first.text.upper() == "VALUES":  # `(values)` is a column
                return bool(second) and second[0].text == "("
            return first.text.upper() in {"SELECT", "WITH", "TABLE"}
        if first.kind != "symbol" or first.text != "(" or not self._encloses_query(opening + 1):
            return False
        after = self._closing[opening + 1] + 1
        return after == self._closing[opening] or any(
            self._tokens[after].is_word(word) for word in (*_SET_OPERATIONS, *_AFTER_SELECT)
        )

    def _subquery(self) -> set[str]:
        self._require_symbol("(")
        clauses = self.query()
        self._require_symbol(")")
        return clauses

    def query(self) -> set[str]:
        """Returns the clauses around its SELECT. `(SELECT 1 LIMIT 1) LIMIT 2` has two of one
        kind, as parentheses alone do not make another query."""
        clauses: set[str] = set()

        def add(clause: str) -> None:
            if clause in clauses:
                raise self.error(f"this query has more than one {clause} clause.")
            clauses.add(clause)

        if self.accept("WITH"):
            if self._word(1) != "AS" and self._symbol(1) != "(":  # those name a query `recursive`
                self.accept("RECURSIVE")
            self._items(self._common_table)
            if self._word() in _DATA_CHANGES:
                raise StatementNotAllowedError(
                    f"Only SELECT queries are allowed; got {self._word()}."
                )
            add("WITH")
        start = self._position
        inner = self._select()
        if self._word() in _SET_OPERATIONS:
            inner = set()
            while self._accept_one(_SET_OPERATIONS):
                self._accept_one(("ALL", "DISTINCT"))
                self._select()
        elif self._tokens[start].text == "(":
            self.found.redundant |= {start, self._closing[start]}
        for clause in inner:
            add(clause)
        if self.at("ORDER"):
            add("ORDER BY")
            self._order()
        while self._word() in {"LIMIT", "OFFSET", "FETCH"}:
            add("OFFSET" if self.at("OFFSET") else "LIMIT")
            if self._limit() and "ORDER BY" not in clauses:
                raise self.error("WITH TIES needs an ORDER BY.")
        if self.at("FOR"):
            raise StatementNotAllowedError("Locking clauses (FOR UPDATE/SHARE) are not allowed.")
        if self._word() in _SET_OPERATIONS:
            raise self.error(
                f"a query with its own ORDER BY or LIMIT needs parentheses before {self._word()}."
            )
        return clauses

    def _common_table(self) -> None:
        self._name()
        if self.at_symbol("("):
            self._names()
        self._require("AS")
        if self.accept("NOT") or self.at("MATERIALIZED"):
            self._require("MATERIALIZED")
        if self.at_symbol("(") and self._word(1) in _DATA_CHANGES:
            raise StatementNotAllowedError(f"{self._word(1)} is not allowed inside a query.")
        self._subquery()
        if self.accept("SEARCH"):
            self._require_one(("DEPTH", "BREADTH"))
            self._require("FIRST", "BY")
            self._items(self._name)
            self._require("SET")
            self._name()
        if self.accept("CYCLE"):
            self._items(self._name)
            self._require("SET")
            self._name()
            if self.accept("TO"):
                self._primary()
                self._require("DEFAULT")
                self._primary()
            self._require("USING")
            self._name()

    def _select(self) -> set[str]:
        """An operand of UNION and the like; returns the clauses of a query in parentheses."""
        if self.at_symbol("("):
            return self._subquery()
        start = self._position
        if self.accept("VALUES"):
            self._items(lambda: self._in_parentheses(self._expressions))
            self.found.value_lists[start] = self._position
            return set()
        if self.at("TABLE"):
            raise self.error("TABLE is not supported here; write SELECT * FROM.")
        self._require("SELECT")
        if self.accept("DISTINCT"):
            if self.accept("ON"):
                self._in_parentheses(self._expressions)
            self._items(self._output_column)
        else:
            self.accept("ALL")
            # PostgreSQL allows a SELECT without columns.
            if self and not self.at_symbol(")") and self._word() not in _AFTER_COLUMNS:
                self._items(self._output_column)
        if self.at("INTO"):
            raise StatementNotAllowedError("SELECT INTO is not allowed.")
        if self.accept("FROM"):
            self._items(self._from_item)
        if self.accept("WHERE"):
            self.expression()
        if self.accept("GROUP", "BY"):
            self._accept_one(("ALL", "DISTINCT"))
            self._items(self._grouping)
        if self.accept("HAVING"):
            self.expression()
        if self.accept("WINDOW"):
            self._items(self._named_window)
        return set()

    def _output_column(self) -> None:
        if self.accept_symbol("*"):
            self.found.selects_star = True
            return
        self.expression()
        end = self._position
        if self.accept("AS"):
            self._label()
        else:
            self._accept_name(NEEDS_AS)
        if self._tokens[end - 1].text == "*":  # `t.*`
            self.found.selects_star = True
            self.found.redundant.update(range(end, self._position))

    def _grouping(self, *, in_set: bool = False) -> None:
        def item() -> None:
            self._grouping(in_set=True)

        if self._word() in {"CUBE", "ROLLUP"} and self._symbol(1) == "(":
            self._position += 1
            self._in_parentheses(lambda: self._items(lambda: self._right("GROUPING SETS", 0)))
        elif self.accept("GROUPING", "SETS"):
            self._in_parentheses(lambda: self._items(item))
        elif self._symbol() == "(" and self._symbol(1) == ")":
            self._position += 2
        elif in_set:
            self._right("GROUPING SETS", 0)
        else:
            self.expression()

    def _order(self) -> None:
        self._require("ORDER", "BY")
        self._items(self._sort_key)

    def _sort_key(self) -> None:
        self.expression()
        if self.accept("USING"):
            self._operator()
        else:
            self._accept_one(("ASC", "DESC"))
        if self.accept("NULLS"):
            self._require_one(("FIRST", "LAST"))

    def _limit(self) -> bool:
        """LIMIT, OFFSET or FETCH; returns whether it is WITH TIES."""
        if self.accept("LIMIT"):
            if not self.accept("ALL"):
                self.expression()
            if self.at_symbol(","):
                raise self.error("LIMIT x, y is not PostgreSQL syntax; use LIMIT y OFFSET x.")
        elif self.accept("OFFSET"):
            start = self._position
            self.expression()
            if self._word() in {"ROW", "ROWS"}:
                self._position = start
                self._row_count()
        else:
            self._require("FETCH")
            self._require_one(("FIRST", "NEXT"))
            if self._word() in {"ROW", "ROWS"}:
                self._position += 1
            else:
                self._row_count()
            if not self.accept("ONLY"):
                self._require("WITH", "TIES")
                return True
        return False

    def _row_count(self) -> None:
        """`5 ROWS`, `(1 + 1) ROWS`, but not `1 + 1 ROWS`."""
        if self.accept_symbol("+") or self.accept_symbol("-"):
            if not self._accept_kind("number"):
                raise self.unexpected()
        else:
            self._primary()
        self._require_one(("ROW", "ROWS"))

    # windows ----------------------------------------------------------------------------

    def _named_window(self) -> None:
        self._name()
        self._require("AS")
        self._window()

    def _window(self) -> None:
        self._require_symbol("(")
        if self._word() not in {"PARTITION", "RANGE", "ROWS", "GROUPS"}:
            self._accept_column_name()  # of another window
        if self.accept("PARTITION", "BY"):
            self._expressions()
        if self.at("ORDER"):
            self._order()
        if self._accept_one(("RANGE", "ROWS", "GROUPS")):
            self._frame()
        self._require_symbol(")")

    def _frame(self) -> None:
        between = self.accept("BETWEEN")
        first = last = self._frame_bound()
        if between:
            self._require("AND")
            last = self._frame_bound()
        # Without BETWEEN it ends at the current row.
        if first == 4 or (last == 0 if between else first > 2) or first > last:
            raise self.error("this window frame ends before it starts.")
        if self.accept("EXCLUDE") and not (
            self.accept("CURRENT", "ROW") or self.accept("NO", "OTHERS")
        ):
            self._require_one(("GROUP", "TIES"))

    def _frame_bound(self) -> int:
        """Its place from UNBOUNDED PRECEDING (0) through CURRENT ROW (2) to UNBOUNDED
        FOLLOWING (4)."""
        if self.accept("CURRENT", "ROW"):
            return 2
        unbounded = self.accept("UNBOUNDED")
        if not unbounded:
            self.expression()
        if self.accept("PRECEDING"):
            return 0 if unbounded else 1
        self._require("FOLLOWING")
        return 4 if unbounded else 3

    # FROM -------------------------------------------------------------------------------

    def _from_item(self) -> bool:
        """A table with its joins; returns whether it is a join."""
        joined = self._table()
        while self._word() in _JOINS:
            self._join()
            joined = True
        return joined

    def _join(self) -> None:
        if self.accept("CROSS"):
            self._require("JOIN")
            self._table()
            return
        natural = self.accept("NATURAL")
        if self._accept_one(("LEFT", "RIGHT", "FULL")):
            self.accept("OUTER")
        else:
            self.accept("INNER")
        self._require("JOIN")
        self._table()
        if natural:
            return
        while self._word() in _JOINS:  # a JOIN b JOIN c ON ... ON ...
            self._join()
        if self.accept("ON"):
            self.expression()
        elif self.accept("USING"):
            self._names()
            if self.accept("AS"):
                self._name()
        else:
            raise self.error(
                "JOIN needs an ON or USING clause (use CROSS JOIN for a cross product)."
            )

    def _table(self) -> bool:
        """A table, function or query with its alias, or a join in parentheses. Returns
        whether it is such a join and has no alias."""
        if self.at_symbol("(") and not self._encloses_query():
            opening = self._position
            inner = self._position = opening + 1
            if not self._from_item():
                raise self.error("parentheses in FROM may only enclose a JOIN or a subquery.")
            if self._closing.get(inner) == self._position - 1:  # `((a JOIN b ON c))`
                self.found.redundant |= {inner, self._closing[inner]}
            self._require_symbol(")")
            if not self._alias():
                return True
            self.found.aliased_joins.add(opening)
            return False
        lateral = self.accept("LATERAL")
        if self.at_symbol("("):
            self._subquery()
            if not self._alias():  # nothing can refer to this name
                end = self._position - 1
                self.found.unnamed[end] = f"unnamed_subquery {end}"
            return False
        if lateral:
            self.found.redundant.add(self._position - 1)
        functions: list[str | None] = []
        if self.accept("ROWS", "FROM"):
            self._in_parentheses(lambda: self._items(lambda: functions.append(self._rows_from())))
        else:
            functions.append(self._function())
        if functions[0] is not None:
            self._function_alias(functions[0])
        elif lateral:
            raise self.unexpected()
        else:
            self._table_name()
            self._alias()
            if self.accept("TABLESAMPLE"):
                start = self._position
                if not self._function_name():
                    raise self.unexpected()
                method = _reference(self._tokens[start : self._position])
                self.found.functions.add(f"tablesample {method}")
                self._in_parentheses(self._expressions)
                if self.accept("REPEATABLE"):
                    self._in_parentheses(self.expression)
        return False

    def _table_name(self) -> None:
        if not self.accept("ONLY"):
            self._qualified_name()
            self.accept_symbol("*")
        elif self.at_symbol("("):
            self._in_parentheses(self._qualified_name)
        else:
            self._qualified_name()

    def _alias(self) -> bool:
        if self.accept("AS"):
            self._name()
        elif not self._accept_column_name():
            return False
        if self.at_symbol("("):
            self._names()
        return True

    def _rows_from(self) -> str:
        name = self._function()
        if name is None:
            raise self.unexpected()
        if self.accept("AS"):
            self._column_definitions()
        return name

    def _function_alias(self, name: str) -> None:
        self.accept("WITH", "ORDINALITY")
        end = self._position - 1
        if self.accept("AS"):
            if self.at_symbol("("):
                self._column_definitions()
                return
            self._name()
        elif not self._accept_column_name():
            self.found.unnamed[end] = name
            return
        if self.at_symbol("("):  # `f(x, y)`, or `f(x int, y text)` for a record
            if self._symbol(2) in {",", ")"}:
                self._names()
            else:
                self._column_definitions()

    def _column_definitions(self) -> None:
        def definition() -> None:
            self._name()
            self._type()
            if self.accept("COLLATE"):
                self._qualified_name()

        self._in_parentheses(lambda: self._items(definition))

    # expressions ------------------------------------------------------------------------

    def expression(self, minimum: int = 0, *, bounded: bool = False) -> str | None:
        """An operand and the operators after it that bind tighter than `minimum`; returns the
        operator applied last. `bounded` is the lower bound of BETWEEN: AND ends it, and fewer
        operators are allowed (gram.y: b_expr)."""
        start = self._position
        last = self._operand(bounded)
        while (level := self._level(bounded)) is not None and level >= minimum:
            if level == minimum and level in _NOT_CHAINED:
                raise self.error("a comparison of a comparison needs parentheses.")
            if level == minimum:
                break  # from left to right: a - b - c
            end = self._position
            operator = self._operation(level, bounded)
            self._group(start, end, last, operator, "left")
            last = operator
        return last

    def _right(self, of: str, minimum: int, *, bounded: bool = False) -> None:
        """The operand after the operator `of`."""
        start = self._position
        last = self.expression(minimum, bounded=bounded)
        self._group(start, self._position, last, of, "right")

    def _group(
        self, start: int, end: int, operator: str | None, of: str, side: Literal["left", "right"]
    ) -> None:
        if operator is not None:
            self.found.operands.add(Operand(start, end, operator, of, side))

    def _level(self, bounded: bool) -> int | None:
        """The precedence of the operator that comes next."""
        if symbol := self._symbol():
            return _SYMBOL_LEVELS.get(symbol, _OTHER if _OPERATOR.fullmatch(symbol) else None)
        word, second = self._word(), self._word(1)
        if word == "OPERATOR":
            return _OTHER if self._symbol(1) == "(" else None
        if bounded:
            distinct = self.at("IS", "DISTINCT") or self.at("IS", "NOT", "DISTINCT")
            return _IS if distinct else None
        if word == "NOT":  # NOT LIKE, NOT IN and so on
            return _MATCH if _WORD_LEVELS.get(second) == _MATCH else None
        if word == "SIMILAR" and second != "TO":  # substring(x SIMILAR y ESCAPE z)
            return None
        return _WORD_LEVELS.get(word)

    def _operation(self, level: int, bounded: bool) -> str:
        """The operator that comes next and what follows it; returns the operator."""
        if level == _IS:
            return self._is(bounded)
        if level == _MATCH:
            return self._match()
        if level == _COMPARE or _OTHER <= level <= _POWER:
            operator = self._operator()
            if bounded or not self._quantified():
                self._right(operator, level, bounded=bounded)
            return operator
        word = self._word() or "::"
        self._position += 1
        if level in {_OR, _AND}:
            self._right(word, level)
        elif level == _CAST:
            self._type()
        elif level == _COLLATE:
            self._qualified_name()
        elif not self.accept("LOCAL"):
            self._require("TIME", "ZONE")
            self._right(word, _AT)
        return word

    def _operator(self) -> str:
        """`=`, `||` or `OPERATOR(pg_catalog.=)`."""
        start = self._position
        in_parentheses = self.accept("OPERATOR")
        if in_parentheses:
            self._require_symbol("(")
            while self._accept_word(RESERVED, FUNCTION_OR_TYPE):
                self._require_symbol(".")
        if not _OPERATOR.fullmatch(self._symbol()):
            raise self.unexpected()
        self._position += 1
        if in_parentheses:
            self._require_symbol(")")
        operator = "".join(token.text for token in self._tokens[start : self._position])
        self.found.operators.add(operator)
        return "OPERATOR" if in_parentheses else operator

    def _quantified(self) -> bool:
        """ANY, ALL or SOME, with an array or a query, after an operator."""
        if not self._accept_one(("ANY", "ALL", "SOME")):
            return False
        self._list_or_query(self.expression)
        return True

    def _list_or_query(self, read: Callable[[], object]) -> None:
        if self._encloses_query():
            self._subquery()
        else:
            self._in_parentheses(read)

    def _match(self) -> str:
        self.accept("NOT")
        operator = self._word()
        self._position += 1
        if operator == "BETWEEN":
            self._accept_one(("SYMMETRIC", "ASYMMETRIC"))
            self._right(operator, 0, bounded=True)
            self._require("AND")
            self._right(operator, _MATCH)
        elif operator == "IN":
            self._list_or_query(self._expressions)
        else:  # LIKE, ILIKE or SIMILAR TO
            if operator == "SIMILAR":
                self._require("TO")
            elif self._quantified():
                return operator
            self._right(operator, _MATCH)
            if self.accept("ESCAPE"):
                self._right("ESCAPE", _MATCH)
        return operator

    def _is(self, bounded: bool) -> str:
        if self._accept_one(("ISNULL", "NOTNULL")):
            return "IS"
        self._require("IS")
        self.accept("NOT")
        if self.accept("DISTINCT"):
            self._require("FROM")
            self._right("IS", _IS, bounded=bounded)
        elif self.accept("JSON"):
            self._accept_one(("VALUE", "ARRAY", "OBJECT", "SCALAR"))
            if self._accept_one(("WITH", "WITHOUT")):
                self._require("UNIQUE")
                self.accept("KEYS")
        elif not self._accept_one(("NULL", "TRUE", "FALSE", "UNKNOWN", "DOCUMENT")):
            self._accept_one(_NORMAL_FORMS)
            self._require("NORMALIZED")
        return "IS"

    # operands ---------------------------------------------------------------------------

    def _operand(self, bounded: bool) -> str | None:
        """With the operators before it; returns the first of them."""
        if not bounded and self.accept("NOT"):
            self._right("NOT", _NOT)
            return "NOT"
        sign = self._symbol()
        if self.accept_symbol("+") or self.accept_symbol("-"):
            self._right(f"prefix {sign}", _SIGN, bounded=bounded)
            return f"prefix {sign}"
        if self._other_placeholder():
            return None
        if self._level(bounded) == _OTHER:  # ~ x
            operator = f"prefix {self._operator()}"
            self._right(operator, _OTHER, bounded=bounded)
            return operator
        return self._primary()

    def _other_placeholder(self) -> bool:
        """`?`, `%s` or `%(name)s`."""
        start = self._position
        found = self.accept_symbol("?")
        if not found and self.accept_symbol("%"):
            if self.accept_symbol("(") and self._accept_word():
                self.accept_symbol(")")
            found = self.accept("S")
        if found:
            self.found.placeholders.add(written(self._tokens[start : self._position]))
        else:
            self._position = start
        return found

    def _primary(self) -> str | None:
        """An operand without operators (gram.y: c_expr), or two periods with OVERLAPS."""
        token = self.token
        if token is None:
            raise self.unexpected()
        if token.kind == "string":
            self._position += 1
            if (following := self.token) is not None and following.kind == "string":
                raise self.error(
                    "string constants next to each other must be on separate lines; use || to "
                    "concatenate."
                )
        elif token.kind == "number":
            if not _NUMBER.fullmatch(token.text):
                raise self.unexpected()
            self._position += 1
        elif token.kind == "parameter":
            self._position += 1
            self.found.placeholders.add(token.text)
            self._parts()
        elif self.at_symbol("("):
            return self._parentheses()
        elif self.at("ROW") and self._symbol(1) == "(":
            return self._row()
        elif self.at("EXISTS") and self._symbol(1) == "(":
            self._position += 1
            self._subquery()
        elif self.accept("CASE"):
            self._case()
        elif self.accept("ARRAY"):
            if self.at_symbol("("):
                self._subquery()
            else:
                self._array()
        elif not (
            self._accept_one(("TRUE", "FALSE", "NULL"))
            or self._typed_constant()
            or self._function(in_expression=True) is not None
        ):
            self._name()
            self._parts()
        return None

    def _parentheses(self) -> str | None:
        if self._encloses_query():
            self._subquery()
            self._parts()
            return None
        self._require_symbol("(")
        count = self._expressions()
        self._require_symbol(")")
        if count > 1:
            return self._overlaps(count)
        self._parts()
        return None

    def _row(self) -> str | None:
        self._require("ROW")
        self._require_symbol("(")
        count = 0 if self.at_symbol(")") else self._expressions()
        self._require_symbol(")")
        return self._overlaps(count)

    def _overlaps(self, count: int) -> str | None:
        """After a row of `count` values."""
        if not self.accept("OVERLAPS"):
            return None
        self.accept("ROW")
        if self._in_parentheses(self._expressions) != 2 or count != 2:
            raise self.error("OVERLAPS takes two values on each side.")
        return "OVERLAPS"

    def _parts(self) -> None:
        """`.field`, `.*`, `[1]` and `[1:2]` after a name, a parameter or parentheses."""
        while True:
            if self.accept_symbol("."):
                if self.accept_symbol("*"):
                    return
                self._label()
            elif self.accept_symbol("["):
                if not self.at_symbol(":"):
                    self.expression()
                if self.accept_symbol(":") and not self.at_symbol("]"):
                    self.expression()
                self._require_symbol("]")
            else:
                return

    def _case(self) -> None:
        if not self.at("WHEN"):
            self.expression()
        self._require("WHEN")
        while True:
            self.expression()
            self._require("THEN")
            self.expression()
            if not self.accept("WHEN"):
                break
        if self.accept("ELSE"):
            self.expression()
        self._require("END")

    def _array(self) -> None:
        self._require_symbol("[")
        if not self.at_symbol("]"):
            self._items(self._array if self.at_symbol("[") else self.expression)
        self._require_symbol("]")

    # functions --------------------------------------------------------------------------

    def _function(self, *, in_expression: bool = False) -> str | None:
        """A call, also of a function written without parentheses or with keywords between its
        arguments. Returns the name PostgreSQL gives its result (parse_target.c), or None if
        no function is here."""
        start, word = self._position, self._word()
        if word in _SESSION or word in _CLOCKS:
            self._position += 1
            self.found.functions.add(word.lower())
            if word in _CLOCKS and self.at_symbol("("):
                self._length()
            return word.lower()
        if self.accept("COLLATION", "FOR"):
            self.found.functions.add("collation for")
            self._in_parentheses(self.expression)
            return "pg_collation_for"
        special = _SPECIAL_ARGUMENTS.get(word)
        if special is not None and self._symbol(1) == "(":
            self._position += 1
            if word != "CAST":
                self.found.functions.add(word.lower())
            count = self._in_parentheses(lambda: special(self))
            if count is not None:
                self.found.calls.append(Call(word.lower(), start, count))
            side = self._tokens[start + 2].text.upper()
            return TRIMS.get(side, "btrim") if word == "TRIM" else word.lower()
        if not self._function_name() or not self.at_symbol("("):
            self._position = start
            if not self.accept("CURRENT_SCHEMA"):
                return None
            self.found.functions.add(word.lower())
            return word.lower()
        last = self._position - 1
        name = self._tokens[start : self._position]
        self.found.functions.add(_reference(name))
        self.found.names.update(range(start, last, 2))  # its schema
        count, own = self._in_parentheses(self._argument_list)
        self.found.calls.append(Call(_reference(name), last, count))
        if in_expression:
            if self.at("WITHIN") and own:
                raise self.error(f"a call with {own} cannot have WITHIN GROUP.")
            if self.accept("WITHIN"):
                self._require("GROUP")
                self._in_parentheses(self._order)
            if self.accept("FILTER"):
                self._require_symbol("(")
                self._require("WHERE")
                self.expression()
                self._require_symbol(")")
            if self.accept("OVER"):
                if self.at_symbol("("):
                    self._window()
                else:
                    self._name()
        return name[-1].stored_name()

    def _function_name(self) -> bool:
        if self._symbol(1) != ".":
            return self._accept_word(RESERVED, COLUMN_NAME)
        found = self._accept_word(RESERVED, FUNCTION_OR_TYPE)
        while found and self.accept_symbol("."):
            found = self._accept_word()
        return found

    def _arguments(self) -> int | None:
        return self._argument_list()[0]

    def _argument_list(self) -> tuple[int | None, str]:
        """How many arguments, and the word that says how an aggregate takes them."""
        if self.at_symbol(")"):
            return 0, ""
        if self.at_symbol("*") and self._symbol(1) == ")":
            self._position += 1
            return None, ""
        own = "DISTINCT" if self.at("DISTINCT") else ""
        plain = not self._accept_one(("ALL", "DISTINCT"))
        count = 0
        while True:
            variadic = plain and self.accept("VARIADIC")
            self._argument()
            count += 1
            if variadic or not self.accept_symbol(","):
                break
        if self.at("ORDER"):
            self._order()
            own = "ORDER BY"
        return count, "VARIADIC" if variadic else own

    def _argument(self) -> None:
        if self._symbol(1) in {":=", "=>"}:
            if not self._accept_name(RESERVED, COLUMN_NAME):
                raise self.unexpected()
            self._position += 1
        self.expression()

    def _cast(self) -> None:
        self.expression()
        self._require("AS")
        self._type()

    def _extract(self) -> None:
        token, name = self.token, None
        if self._accept_kind("string"):
            name = token.string_value() if token else None
        elif self._accept_word(RESERVED, COLUMN_NAME):
            name = token.stored_name() if token else None
        if name is None or name.lower() not in _EXTRACT_FIELDS:
            raise self.error(f"{token} is not a field that EXTRACT can read.")
        self._require("FROM")
        self.expression()

    def _position_in(self) -> None:
        self.expression(bounded=True)
        self._require("IN")
        self.expression(bounded=True)

    def _trim(self) -> int:
        self._accept_one(("BOTH", "LEADING", "TRAILING"))
        count = 0 if self.at("FROM") else self._expressions()
        if count < 2 and self.accept("FROM"):
            count += self._expressions()
        return count

    def _substring(self) -> int | None:
        if self.at_symbol(")"):
            return 0
        count = self._items(self._argument)
        if count == 1 and self.accept("SIMILAR"):
            self.expression()
            self._require("ESCAPE")
            self.expression()
            return None
        for first, second in (("FROM", "FOR"), ("FOR", "FROM")):
            if count == 1 and self.accept(first):
                self.expression()
                if self.accept(second):
                    self.expression()
                return None
        return count

    def _overlay(self) -> None:
        if not self.at_symbol(")") and self._items(self._argument) == 1:
            self._require("PLACING")
            self.expression()
            self._require("FROM")
            self.expression()
            if self.accept("FOR"):
                self.expression()

    def _nullif(self) -> None:
        self.expression()
        self._require_symbol(",")
        self.expression()

    def _skip_arguments(self) -> None:
        start = self._position
        self._position = self._closing[start - 1]
        self.found.unread[start] = self._position

    def _normalize(self) -> None:
        self.expression()
        if self.accept_symbol(","):
            self._require_one(_NORMAL_FORMS)

    # types ------------------------------------------------------------------------------

    def _type(self) -> None:
        start = self._position
        self._record_type(start, self.type_name())

    def _record_type(self, start: int, type_: TypeName, constant: int | None = None) -> None:
        self.found.types[start] = WrittenType(self._position, type_, constant)

    def _typed_constant(self) -> bool:
        """`date '2024-01-01'`, `interval '1' day` or `timestamp(3) with time zone '...'`."""
        start = self._position
        type_: TypeName | None
        if interval := self.accept("INTERVAL"):
            type_ = TypeName("interval", modifiers=self._length())
        elif self._word() in COLUMN_NAME | {"DOUBLE"}:
            type_ = self._grammar_type()
        else:
            type_ = self._constant_type()
        constant = self._position
        if type_ is None or not self._accept_kind("string"):
            self._position = start
            return False
        if interval and not type_.modifiers:
            type_ = type_._replace(modifiers=self._interval_fields())
        self._record_type(start, type_, constant)
        return True

    def _constant_type(self) -> TypeName | None:
        """The name of any other type looks like a function's, also with its modifiers."""
        start = self._position
        if not self._function_name():
            return None
        after = self._closing[self._position] + 1 if self.at_symbol("(") else self._position
        self._position = start
        followed = after < len(self._tokens) and self._tokens[after].kind == "string"
        return self._other_type() if followed else None


# Functions whose arguments the grammar reads by a rule of their own.
_SPECIAL_ARGUMENTS: dict[str, Callable[[_Query], int | None]] = {
    **{"CAST": _Query._cast, "TREAT": _Query._cast, "EXTRACT": _Query._extract},
    **{"POSITION": _Query._position_in, "TRIM": _Query._trim, "OVERLAY": _Query._overlay},
    **{"SUBSTRING": _Query._substring, "NULLIF": _Query._nullif, "NORMALIZE": _Query._normalize},
    **dict.fromkeys(("COALESCE", "GREATEST", "LEAST", "GROUPING"), _Query._expressions),
    # Keywords since version 16. Their own clauses (ABSENT ON NULL, RETURNING) are not read.
    **dict.fromkeys(("JSON_ARRAY", "JSON_OBJECT", "JSON_SCALAR"), _Query._arguments),
    **dict.fromkeys(("JSON_VALUE", "JSON_QUERY", "JSON_EXISTS"), _Query._arguments),
    **dict.fromkeys(_UNREAD, _Query._skip_arguments),
}


def _reference(name: Sequence[Token]) -> str:
    """The name of a function, `lower` or `pg_catalog.lower`, with quotes where they matter."""
    parts = [token.stored_name() for token in name if token.kind != "symbol"]
    return ".".join(spelled(part, RESERVED | COLUMN_NAME) for part in parts)


def _pairs(tokens: Sequence[Token]) -> dict[int, int]:
    """The position of the `)` or `]` that closes every `(` or `[`."""
    pairs: dict[int, int] = {}
    opened: list[int] = []
    for position, token in enumerate(tokens):
        if token.kind != "symbol":
            continue
        if token.text in {"(", "["}:
            opened.append(position)
            if len(opened) > MAX_NESTING:
                raise SqlComplexityError
        elif token.text in {")", "]"}:
            if not opened or tokens[opened[-1]].text + token.text not in {"()", "[]"}:
                raise SqlSyntaxError(f"'{token.text}' closes nothing.", token.line)
            pairs[opened.pop()] = position
    if opened:
        opening = tokens[opened[-1]]
        raise SqlSyntaxError(f"'{opening.text}' is not closed.", opening.line)
    return pairs
