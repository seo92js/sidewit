"""Reads and writes SQL: PostgreSQL's grammar decides what a text says, SQLGlot builds the tree.

SQLGlot reads the SQL of many databases. It has its own ideas of what a keyword is, which
strings belong together and which operator binds tighter, so it is not given the text as written
but a plain form of what PostgreSQL's grammar read: no comments, names in quotes and as the
database stores them, one spelling of each type, one kind of string constant, and parentheses
where SQLGlot would group operators differently.

Untrusted SQL is bounded before recursive parsing and before recursive analysis of its tree.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.dialects.postgres import Postgres
from sqlglot.errors import SqlglotError
from sqlglot.generator import Generator
from sqlglot.tokens import TokenType

from sidewit.domain.dialect import Dialect
from sidewit.postgres.errors import (
    COMPLEXITY_MESSAGE,
    MultipleStatementsError,
    SqlComplexityError,
    SqlError,
    SqlSyntaxError,
    StatementNotAllowedError,
    UnsupportedStringError,
)
from sidewit.postgres.functions import AGGREGATES, ARGUMENTS
from sidewit.postgres.grammar import Call, Operand, QueryReading, read_query
from sidewit.postgres.keywords import COMMANDS, FUNCTION_OR_TYPE, RESERVED
from sidewit.postgres.tokens import Lexer, Token, needs_quotes, quoted
from sidewit.postgres.types import TypeName

__all__ = [
    "COMPLEXITY_MESSAGE",
    "SQLGLOT",
    "AnalysisBudget",
    "MultipleStatementsError",
    "Query",
    "SqlComplexityError",
    "SqlError",
    "SqlSyntaxError",
    "StatementNotAllowedError",
    "UnsupportedStringError",
    "parse_query",
    "render_sql",
]

MAX_TOKENS = 20000
MAX_AST_DEPTH = 64
MAX_AST_NODES = 10000
MAX_ANALYSIS_WORK = 50000

# How tightly SQLGlot's parser binds operators, for those it reads. An operation needs
# parentheses as an operand when its own number is lower than the one its position asks for.
_SQLGLOT_BINDING: dict[str, tuple[int, int, int]] = {  # (left operand, itself, right operand)
    "OR": (1, 1, 2),
    "AND": (2, 2, 3),
    "NOT": (0, 10, 3),
    **dict.fromkeys(("=", "<>", "!="), (3, 3, 4)),
    **dict.fromkeys(("<", ">", "<=", ">="), (4, 4, 5)),
    **dict.fromkeys(("IS", "BETWEEN", "IN", "LIKE", "ILIKE", "SIMILAR", "OVERLAPS"), (5, 5, 6)),
    **dict.fromkeys(("||", "&", "|", "#", "<<", ">>", "->", "->>", "#>", "#>>", "?"), (6, 6, 7)),
    **dict.fromkeys(("+", "-", "COLLATE"), (7, 7, 8)),
    **dict.fromkeys(("*", "/", "%", "<->"), (8, 8, 9)),
    "AT": (8, 8, 10),
    "^": (9, 9, 10),
    "::": (11, 11, 11),
    "GROUPING SETS": (0, 0, 6),
}
_PREFIX = (0, 10, 10)
_OTHER_OPERATOR = (5, 5, 6)
# It writes these as what binds looser: `a !~ b` as `NOT a ~ b`, and `a ~~ b` as `a LIKE b`.
_WRITTEN_LOOSER = frozenset("!~ !~* ~~ ~~* IS IN BETWEEN SIMILAR".split())
_CONNECTIVES = {"OR", "AND", "NOT"}
_QUANTIFIERS = {"any": exp.Any, "some": exp.Any, "all": exp.All}
# Types that are keywords to SQLGlot and cannot be followed by [] there: `oid`, `regclass`.
_KEYWORD_TYPES = frozenset(
    word.lower()
    for word, token in Postgres.Tokenizer.KEYWORDS.items()
    if token is TokenType.OBJECT_IDENTIFIER
)


class _Parser(Postgres.Parser):
    """SQLGlot reads the functions of many databases, each by rules of its own. Here a function
    is its name and its arguments as written, except for the forms PostgreSQL's grammar has a
    rule for, and aggregates, which SQLGlot's qualify() tells apart (eval/analysis.py)."""

    FUNCTIONS = {
        name: read
        for name, read in Postgres.Parser.FUNCTIONS.items()
        if name.lower() in AGGREGATES | {"array", "coalesce", "greatest", "least", "nullif"}
    }
    FUNCTION_PARSERS = {
        name: Postgres.Parser.FUNCTION_PARSERS[name]
        for name in ("CAST", "EXTRACT", "NORMALIZE", "OVERLAY", "POSITION", "SUBSTRING", "TRIM")
    }
    NO_PAREN_FUNCTION_PARSERS = {
        name: Postgres.Parser.NO_PAREN_FUNCTION_PARSERS[name]
        for name in ("ANY", "CASE", "VARIADIC")
    }


class _Writer(Postgres.Generator):
    """SQLGlot writes for a driver and in words of its own: `:p` as `%(p)s`, `a ^ 2` as
    `POWER(a, 2)`, `ARRAY[(SELECT 1), 2]` without the 2, and `f(DISTINCT a, b)` as a CASE for
    which it parses its own text. What this one writes means what was read."""

    NAMED_PLACEHOLDER_TOKEN = ":"
    MULTI_ARG_DISTINCT = True
    TRANSFORMS = {
        **Postgres.Generator.TRANSFORMS,
        exp.Pow: lambda self, e: self.binary(e, "^"),
        exp.Sqrt: lambda self, e: f"|/ {self.sql(e, 'this')}",
        exp.Cbrt: lambda self, e: f"||/ {self.sql(e, 'this')}",
        exp.BitwiseNot: lambda self, e: f"~ {self.sql(e, 'this')}",
        exp.CurrentTime: lambda *_: "CURRENT_TIME",
    }
    placeholder_sql = Generator.placeholder_sql

    def array_sql(self, expression: exp.Array) -> str:
        elements = self.expressions(expression, flat=True)
        if any(isinstance(e, exp.Select | exp.SetOperation) for e in expression.expressions):
            return f"ARRAY({elements})"
        return f"ARRAY[{elements}]"


class _Postgres(Postgres):
    """SQLGlot has one node for `var_samp` and `variance`; this keeps the name in its `meta`."""

    PRESERVE_ORIGINAL_NAMES = True
    Parser = _Parser
    Generator = _Writer


SQLGLOT: dict[Dialect, type[Postgres]] = {"postgresql": _Postgres}


class AnalysisBudget:
    """Bound lineage work as well as SQL size; a small CTE DAG can expand exponentially."""

    def __init__(self) -> None:
        self.remaining = MAX_ANALYSIS_WORK

    def consume(self, steps: int = 1) -> None:
        self.remaining -= steps
        if self.remaining < 0:
            raise SqlComplexityError


@dataclass(frozen=True)
class Query:
    tree: exp.Query  # names are as the database stores them, quoted only where it matters
    # As postgres.grammar.QueryReading has them.
    types: frozenset[TypeName]  # that values are converted to
    functions: frozenset[str]
    operators: frozenset[str]
    placeholders: frozenset[str]
    selects_star: bool


def parse_query(statement: str, dialect: Dialect) -> Query:
    """The one query in the text. Raises SqlError."""
    tokens = _one_statement(statement)
    command = tokens[0].text.upper() if tokens[0].kind == "word" else ""
    if command in COMMANDS - {"SELECT", "WITH", "VALUES", "TABLE"}:
        raise StatementNotAllowedError(f"Only SELECT queries are allowed; got {command}.")
    reading = read_query(tokens)
    _check_calls(tokens, reading.calls)
    text = _plain_form(tokens, reading)
    try:
        tree = sqlglot.parse_one(text, read=SQLGLOT[dialect])
    except RecursionError:
        raise SqlComplexityError from None
    except SqlglotError as e:
        raise SqlError(f"Sidewit cannot read this SQL: {_reason(e)}") from e
    _check_size(tree)
    _settle(tree)
    return Query(
        tree,
        frozenset(written.type for written in reading.types.values()),
        frozenset(reading.functions),
        frozenset(reading.operators),
        frozenset(reading.placeholders),
        reading.selects_star,
    )


def render_sql(node: exp.Expression, dialect: Dialect) -> str:
    """The text of a tree or of a part of one, for people and for the application to run."""
    return node.sql(dialect=SQLGLOT[dialect])


def _one_statement(text: str) -> list[Token]:
    statements: list[list[Token]] = [[]]
    for count, token in enumerate(Lexer(text)):
        if count >= MAX_TOKENS:
            raise SqlComplexityError
        if token.kind == "symbol" and token.text == ";":
            statements.append([])
        else:
            statements[-1].append(token)
    found = [statement for statement in statements if statement]
    if not found:
        raise SqlError("SQL statement is empty.")
    if len(found) > 1:
        raise MultipleStatementsError(f"Exactly one statement is allowed; found {len(found)}.")
    return found[0]


def _check_calls(tokens: Sequence[Token], calls: Iterable[Call]) -> None:
    for name, position, count in calls:
        if name not in ARGUMENTS or (name == "count" and count is None):
            continue
        least, most = ARGUMENTS[name]
        if count is None or count < least or (most is not None and count > most):
            takes = f"{least} to {most}" if most else f"at least {least}"
            takes = str(least) if least == most else takes
            plural = "" if (most or least) == 1 else "s"
            found = "*" if count is None else count
            raise SqlError(
                f"Line {tokens[position].line}: function '{name}' takes {takes} argument{plural}, "
                f"not {found}."
            )


def _plain_form(tokens: Sequence[Token], reading: QueryReading) -> str:
    """On the same lines as the original, for SQLGlot's error messages."""
    before, after = [0] * len(tokens), [0] * len(tokens)
    for operand in reading.operands:
        if _needs_parentheses(operand):
            before[operand.start] += 1
            after[operand.end - 1] += 1
    names = reading.names | {c.position for c in reading.calls if c.function not in ARGUMENTS}
    words = [
        quoted(token.stored_name()) if position in names else _plain_word(token)
        for position, token in enumerate(tokens)
    ]
    for start, (end, type_, constant) in reading.types.items():
        text = _plain_type(type_)
        if constant is not None:
            text = f"CAST({words[constant]} AS {text})"
        words[start:end] = [text] + [""] * (end - start - 1)
    for position in reading.redundant:
        words[position] = ""
    for start, end in reading.unread.items():
        words[start:end] = [""] * (end - start)
    for position in reading.aliased_joins:  # hide the tables of the join as this query does
        words[position] = "( select * from"
    for start, end in reading.value_lists.items():  # a query, with PostgreSQL's name for them
        words[start], words[end - 1] = "select * from ( values", ') ) as "*VALUES*"'
    for position, name in reading.unnamed.items():
        words[position] += f" as {quoted(name)}"
    pieces: list[str] = []
    line = 1
    for position, (token, word) in enumerate(zip(tokens, words, strict=True)):
        pieces.append("\n" * (token.line - line) or " ")
        pieces += ["(" * before[position], word, ")" * after[position]]
        line = max(line, token.line) + word.count("\n")
    return "".join(pieces)


def _settle(tree: exp.Expression) -> None:
    """What the plain form cannot settle. Names are quoted only where PostgreSQL needs it, and
    what means the same is the same node: an interval type whatever its fields, `ROW(a, b)` and
    `(a, b)`, and a quantifier, which is an Any or All of a Paren (an array) or a Subquery.
    SQLGlot reads `= ANY (a)`, `= SOME (a)`, `= ALL (a)` and `= ALL (SELECT 1)` in five ways."""
    for name in tree.find_all(exp.Identifier):
        if not isinstance(name.parent, exp.DataType):  # other words are keywords there
            name.set("quoted", needs_quotes(name.this, RESERVED | FUNCTION_OR_TYPE))
    for type_ in tree.find_all(exp.DataType):
        if isinstance(type_.this, exp.Interval):  # `interval day to second`
            type_.set("expressions", [type_.this.args["unit"]])
            type_.set("this", exp.DataType.Type.INTERVAL)
    for node in list(tree.find_all(exp.Anonymous, exp.Any, exp.All)):
        if isinstance(node, exp.Anonymous):  # `"all"(a)` has an Identifier
            if node.this == "row":
                node.replace(exp.Tuple(expressions=node.expressions))
            elif (quantifier := _QUANTIFIERS.get(node.this)) is not None:
                node.replace(quantifier(this=exp.Paren(this=node.expressions[0])))
        elif not isinstance(node.this, exp.Paren | exp.Subquery):
            node.set("this", exp.Subquery(this=node.this))


def _needs_parentheses(operand: Operand) -> bool:
    def binding(operator: str) -> tuple[int, int, int]:
        default = _PREFIX if operator.startswith("prefix") else _OTHER_OPERATOR
        return _SQLGLOT_BINDING.get(operator, default)

    if operand.operator in _WRITTEN_LOOSER and operand.of not in _CONNECTIVES:
        return True
    left, _, right = binding(operand.of)
    return binding(operand.operator)[1] < (left if operand.side == "left" else right)


def _plain_word(token: Token) -> str:
    if token.kind == "word":
        return token.stored_name()
    if token.kind != "string":
        return token.text
    value = token.string_value()
    if value is None:
        raise UnsupportedStringError(
            f"Line {token.line}: string constants with a prefix such as E'...' or U&'...' are "
            "not supported; use a bound parameter or an ordinary quoted string."
        )
    return "'" + value.replace("'", "''") + "'"


def _plain_type(type_: TypeName) -> str:
    if type_.built_in and type_.name not in _KEYWORD_TYPES:
        # SQLGlot does not read the precision of an interval, nor the fields in `interval day[]`.
        modifiers = type_.modifiers
        if type_.name == "interval":
            modifiers = "" if type_.dimensions else modifiers.split("(")[0]
        name = type_.unmodified()
    else:  # with its schema, as SQLGlot has types of other databases: `variant`, `object`
        modifiers, name = type_.modifiers, ".".join(quoted(part) for part in type_.identity)
    # PostgreSQL does not tell int[] from int[][] or int[3].
    return name + modifiers + ("[]" if type_.dimensions else "")


def _reason(error: SqlglotError) -> str:
    """Where SQLGlot stopped. Its own message names its classes and tokens, and PostgreSQL's
    grammar has read the text, so it is a form that SQLGlot does not have."""
    first = (getattr(error, "errors", None) or [{}])[0]
    near = (first.get("start_context") or "")[-30:] + (first.get("highlight") or "")
    line = first.get("line", 1)
    return f"this form is not supported near '{' '.join(near.split())}' (line {line})."


def _check_size(tree: exp.Expression) -> None:
    pending = [(tree, 1)]
    count = 0
    while pending:
        node, depth = pending.pop()
        count += 1
        if depth > MAX_AST_DEPTH or count > MAX_AST_NODES:
            raise SqlComplexityError
        pending.extend((child, depth + 1) for child in node.iter_expressions())
