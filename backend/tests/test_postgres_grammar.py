"""How Sidewit reads the text of a query: PostgreSQL's words and grammar, then a plain form that
SQLGlot cannot take for something else. test_postgres_reader.py compares it with PostgreSQL."""

import re
from random import Random

import pytest
import sqlglot
from sqlglot import exp
from sqlglot.dialects.postgres import Postgres

from sidewit.postgres.errors import SqlError, SqlSyntaxError
from sidewit.postgres.functions import ARGUMENTS
from sidewit.postgres.grammar import _UNREAD, MAX_NESTING, read_query
from sidewit.postgres.keywords import COLUMN_NAME, FUNCTION_OR_TYPE, NEEDS_AS, RESERVED
from sidewit.postgres.tokens import Lexer, folded
from sidewit.postgres.types import parse_type
from sidewit.sql import (
    MultipleStatementsError,
    StatementNotAllowedError,
    parse_query,
    render_sql,
)
from tests.random_sql import operation, parenthesised, statement

# Words --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("a/*x /* y */ z*/b--c\n+d", ["a", "b", "+", "d"]),
        ("a*-1", ["a", "*", "-", "1"]),
        ("a!=-1", ["a", "!=-", "1"]),
        ("a<>-1", ["a", "<>", "-", "1"]),
        ("a=?", ["a", "=", "?"]),
        ("a>=%s", ["a", ">=", "%", "s"]),
        ("a=%(b)s", ["a", "=", "%", "(", "b", ")", "s"]),
        ("a ?| b", ["a", "?|", "b"]),
        ("a::int", ["a", "::", "int"]),
        ("a = :b", ["a", "=", ":b"]),
        ("$1", ["$1"]),
        ("1.5e-3 .5 1.", ["1.5e-3", ".5", "1."]),
        ("SELECT\u3000id", ["SELECT\u3000id"]),  # a wide space is a letter to PostgreSQL
        ("$x$it's $$ $x$", ["$x$it's $$ $x$"]),
        ("N'a'", ["nchar", "'a'"]),
        ("'a'\n  'b' 'c'", ["'a'\n  'b'", "'c'"]),
        ("E'it\\'s' 'x'", ["E'it\\'s'", "'x'"]),
    ],
)
def test_words_are_those_of_postgres(text, words):
    assert [token.text for token in Lexer(text)] == words


def test_a_string_stands_for_its_value():
    values = {token.string_value() for token in Lexer("'it''s' $$it's$$ 'it'\n'''s'")}
    assert values == {"it's"}
    assert [token.string_value() for token in Lexer("E'a' U&'a' B'1' X'1F'")] == [None] * 4


def test_only_ascii_letters_are_folded():
    assert folded("Order_É") == "order_É"
    assert [token.stored_name() for token in Lexer('Ab "Ab" "a""b"')] == ["ab", "Ab", 'a"b']


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("a\n'b", "Line 2: the text opened by ' is not closed."),
        ('a "b', 'Line 1: the text opened by " is not closed.'),
        ("a\n\n/* b /* c */", "Line 3: the text opened by /* is not closed."),
        ("$x$ a $$", "Line 1: the text opened by $x$ is not closed."),
        ('""', "Line 1: a name in double quotes must not be empty."),
        ('U&"a"', 'Line 1: Unicode names (U&"...") are not supported.'),
    ],
)
def test_text_that_cannot_be_split_says_where(text, message):
    with pytest.raises(SqlSyntaxError) as raised:
        list(Lexer(text))
    assert str(raised.value) == message


# Grammar ------------------------------------------------------------------------------------


# test_postgres_reader.py has PostgreSQL's parser read both lists.
ACCEPTED = [
    "SELECT",  # no columns
    "SELECT FROM t",
    "((SELECT 1))",
    "(SELECT 1 LIMIT 1) UNION (SELECT 2 ORDER BY 1) ORDER BY 1",
    "WITH recursive AS (SELECT 1) SELECT 1 FROM recursive",
    "WITH RECURSIVE a(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM a WHERE n < 9) "
    "SEARCH DEPTH FIRST BY n SET o CYCLE n SET c USING p SELECT 1 FROM a",
    "SELECT values, time, interval, national FROM t",
    "SELECT a value, a IS NULL IS TRUE FROM t",
    "SELECT a AS select, t.from, t.* FROM t AS t(a, b)",
    "SELECT 1 FROM generate_series(1, 3) AS g, orders, customers",
    "SELECT 1 FROM ROWS FROM (generate_series(1, 2), f() AS (a int)) WITH ORDINALITY",
    'SELECT 1 FROM f() AS g(a int, b text COLLATE "C")',
    "SELECT 1 FROM (a JOIN b USING (x)) JOIN (c CROSS JOIN d) j ON true",
    "SELECT 1 FROM a LEFT JOIN b JOIN c ON b.x = c.x ON a.x = b.x",
    "SELECT 1 FROM t TABLESAMPLE bernoulli (10) REPEATABLE (1)",
    "SELECT count(*) FILTER (WHERE a) OVER (w ROWS 1 PRECEDING EXCLUDE TIES) FROM t "
    "WINDOW w AS (PARTITION BY a ORDER BY b DESC NULLS LAST)",
    "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY a) FROM t",
    "SELECT a FROM t GROUP BY DISTINCT ROLLUP (a, (b, c)), GROUPING SETS ((), CUBE (a = b))",
    "SELECT a FROM t ORDER BY a OFFSET 5 ROWS FETCH FIRST (2 + 3) ROWS WITH TIES",
    "SELECT a FROM t LIMIT ALL",
    "SELECT a[1], a[1:2], a[:], (a).b, (a).*, (SELECT a)[1] FROM t",
    "SELECT substring(a, 1, 2), substring(a FROM 1 FOR 2), substring(a FOR 2), "
    "trim(BOTH 'x' FROM a), trim(a), overlay(a PLACING 'b' FROM 1), position('a' IN b)",
    "SELECT make_date(year => 2026, month => 1, day => 1), f(VARIADIC a), array_agg(a, b)",
    "SELECT date '2026-01-01', timestamp(3) with time zone '2026-01-01', interval '1' day, "
    "interval(3) '1 day', \"My\".mood 'a', numeric(3, 1) '1.5'",
    "SELECT a::int[][], a::double precision, CAST(a AS interval day to second(3))",
    "SELECT a IS NOT DISTINCT FROM b, a NOT BETWEEN SYMMETRIC 1 AND 2, a LIKE b ESCAPE 'c'",
    "SELECT (a, b) OVERLAPS (c, d), ROW(1, 2) = ROW(a, b), a = ANY (ARRAY[1, 2])",
    "SELECT a OPERATOR(pg_catalog.+) b, a AT TIME ZONE 'UTC', a COLLATE pg_catalog.\"C\"",
    "SELECT CASE a WHEN 1 THEN 2 END, CASE WHEN a THEN 1 ELSE 2 END, ARRAY(SELECT 1)",
    "SELECT a FROM t WHERE a == 1",  # an operator, which the policy refuses
    "WITH a AS NOT MATERIALIZED (SELECT 1), b AS MATERIALIZED (SELECT 2) SELECT 1 FROM a, b",
    "WITH RECURSIVE a(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM a) "
    "CYCLE n SET c TO 'Y' DEFAULT 'N' USING p SELECT 1 FROM a",
    "SELECT a FROM t ORDER BY a USING <, b USING OPERATOR(pg_catalog.>) NULLS FIRST",
    "SELECT a FROM t FETCH FIRST ROW ONLY",
    "SELECT a FROM t OFFSET 1 ROW FETCH NEXT +1 ROWS ONLY",
    "SELECT sum(a) OVER (ORDER BY a ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING), "
    "sum(a) OVER (GROUPS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW EXCLUDE CURRENT ROW), "
    "sum(a) OVER w FROM t WINDOW w AS (ORDER BY a RANGE CURRENT ROW EXCLUDE NO OTHERS)",
    "SELECT 1 FROM t JOIN s USING (a, b) AS j",
    "SELECT 1 FROM t * NATURAL FULL OUTER JOIN s, ONLY (t) t2, ONLY s s2",
    "SELECT 1 FROM t, LATERAL (SELECT t.a) x, f() AS (a int)",
    "SELECT substring(a SIMILAR 'x' ESCAPE '#'), overlay(a PLACING 'b' FROM 1 FOR 2)",
    "SELECT a LIKE ANY (b), a NOT ILIKE ALL (SELECT 'x'), a OPERATOR(pg_catalog.=) ANY (b)",
    "SELECT a IS NORMALIZED, a IS NOT NFKC NORMALIZED, normalize(a), normalize(a, NFD)",
    "SELECT a IS DOCUMENT, a IS NOT UNKNOWN, a ISNULL, a NOT SIMILAR TO 'b' ESCAPE 'c'",
    "SELECT COLLATION FOR (a), CURRENT_SCHEMA, xmlelement(name x, a), xmlparse(DOCUMENT a)",
    "SELECT f(a => 1, b := 2), f(a, VARIADIC ARRAY[1]), ARRAY[[1, 2], [3, 4]], ARRAY[]::int[]",
]
# Syntax of later versions than PostgreSQL 14.
ACCEPTED_SINCE = {
    "SELECT a IS JSON, a IS NOT JSON OBJECT WITH UNIQUE KEYS, a IS JSON ARRAY": 16,
    "SELECT 1 FROM (SELECT 1)": 16,
}
REFUSED = [
    ("SELECT a, FROM t", "'FROM' is not expected here (a reserved keyword needs double"),
    ("SELECT a FROM t WHERE", "the statement is not complete."),
    ("SELECT a FROM t t2 t3", "'t3' is not expected here."),
    ("SELECT a FROM t\nWHERE a = = 1", "Line 2: '=' is not expected here."),
    ("SELECT a = b = c", "a comparison of a comparison needs parentheses."),
    ("SELECT a LIKE b LIKE c", "a comparison of a comparison needs parentheses."),
    ("SELECT 'a' 'b'", "must be on separate lines; use || to concatenate."),
    ("SELECT (a", "'(' is not closed."),
    ("SELECT a)", "')' closes nothing."),
    ("SELECT a[1)", "')' closes nothing."),
    ("SELECT a FROM t LIMIT 5, 10", "use LIMIT y OFFSET x."),
    ("SELECT a FROM t LIMIT 5 LIMIT 6", "more than one LIMIT clause."),
    ("(SELECT 1 LIMIT 1) LIMIT 2", "more than one LIMIT clause."),
    ("SELECT 1 ORDER BY 1 UNION SELECT 2", "needs parentheses before UNION."),
    ("SELECT 1 FROM a JOIN b", "JOIN needs an ON or USING clause"),
    ("SELECT 1 FROM (a)", "may only enclose a JOIN or a subquery."),
    ("SELECT 1 FROM t GROUP BY", "the statement is not complete."),
    ("TABLE t", "TABLE is not supported here; write SELECT * FROM."),
    ("SELECT a QUALIFY row_number() OVER () = 1", "'row_number' is not expected here."),
    ("SELECT TOP 5 a FROM t", "'5' is not expected here."),
    ("SELECT * EXCEPT (a) FROM t", "'a' is not expected here."),
    ("SELECT `a` FROM t", "'FROM' is not expected here"),
    ("SELECT a FROM t WHERE a = region = : b", "a comparison of a comparison"),
    ("SELECT a FROM t WHERE a = : b", "':' is not expected here."),
    ("SELECT time(a) FROM t", "expected a whole number, found 'a'."),
    ("SELECT a::numeric(b + 1)", "the parentheses after a type hold only constants"),
    ("SELECT a::float(54)", "the precision of FLOAT must be from 1 to 53."),
    ("SELECT extract(dayofweek FROM a)", "'dayofweek' is not a field that EXTRACT can read."),
    ("SELECT sum(a) OVER (ROWS BETWEEN CURRENT ROW AND 1 PRECEDING)", "ends before it starts"),
    ("SELECT trim(a, b FROM c)", "'FROM' is not expected here"),
    ("SELECT a LIKE TO 'b'", "'TO' is not expected here"),
    ("SELECT f(a ORDER BY b) WITHIN GROUP (ORDER BY b)", "ORDER BY cannot have WITHIN GROUP."),
    ("SELECT f(DISTINCT a) WITHIN GROUP (ORDER BY b)", "DISTINCT cannot have WITHIN GROUP."),
    ("SELECT f(VARIADIC a) WITHIN GROUP (ORDER BY b)", "VARIADIC cannot have WITHIN GROUP."),
    ("SELECT 1 FROM ROWS FROM (t)", "'t' is not expected here."),
    ("SELECT a OPERATOR(x) b", "')' is not expected here."),
    ("SELECT a OPERATOR(x.y) b", "')' is not expected here."),
    ("SELECT 1 FROM a, LATERAL b c", "'b' is not expected here."),
    ("SELECT f(select => 1)", "'select' is not expected here (a reserved keyword needs double"),
    ("SELECT a FROM t FETCH FIRST 1 + 1 ROWS ONLY", "'+' is not expected here."),
    ("SELECT a FROM t FETCH FIRST +a ROWS ONLY", "'a' is not expected here."),
    ("SELECT a FROM t FETCH FIRST ROW WITH TIES", "WITH TIES needs an ORDER BY."),
    ("SELECT (a, b) OVERLAPS (c)", "OVERLAPS takes two values on each side."),
    ("SELECT (a, b, c) OVERLAPS (c, d)", "OVERLAPS takes two values on each side."),
    ("SELECT ROW(a) OVERLAPS (c, d)", "OVERLAPS takes two values on each side."),
    ("SELECT normalize(a, b)", "'b' is not expected here."),
    ("SELECT a IS NFC", "the statement is not complete."),
    ("SELECT 1.5.2", "'1.5.2' is not expected here."),
    ("SELECT a::interval day to x", "expected HOUR or MINUTE or SECOND, found 'x'."),
    ("SELECT a::x.", "expected a name, found the end."),
    ("SELECT f(*, 1)", "'*' is not expected here."),
]


@pytest.mark.parametrize("sql", [*ACCEPTED, *ACCEPTED_SINCE])
def test_postgres_syntax_is_accepted(sql):
    read_query(list(Lexer(sql)))


@pytest.mark.parametrize(("sql", "message"), REFUSED)
def test_other_text_is_refused_with_a_reason(sql, message):
    with pytest.raises(SqlSyntaxError, match=re.escape(message)):
        read_query(list(Lexer(sql)))


def test_nesting_is_bounded():
    def nested(depth: int) -> str:
        return "SELECT " + "(" * depth + "1" + ")" * depth

    read_query(list(Lexer(nested(MAX_NESTING))))
    with pytest.raises(SqlError, match="nesting or complexity limit"):
        read_query(list(Lexer(nested(MAX_NESTING + 1))))


def test_a_query_reports_the_names_it_uses():
    query = parse_query(
        'SELECT Lower(a), "Lower"(a), pg_catalog.lower(a), COALESCE(a, b), current_date, '
        "extract(year FROM c), a || b, a !~~ b, a OPERATOR(pg_catalog.=) b, a = ANY (d), "
        "a::Mood, DATE '2026-01-01', a::text[] FROM t WHERE a = :x AND b = $1",
        "postgresql",
    )
    assert query.functions == {
        *("lower", '"Lower"', "pg_catalog.lower", "coalesce", "current_date", "extract"),
    }
    assert query.operators == {"||", "!~~", "OPERATOR(pg_catalog.=)", "="}
    assert query.placeholders == {":x", "$1"}
    assert {str(type_) for type_ in query.types} == {"mood", "date", "text[]"}


@pytest.mark.parametrize(
    ("sql", "error", "message"),
    [
        ("", SqlError, "SQL statement is empty."),
        ("-- nothing\n;", SqlError, "SQL statement is empty."),
        (
            "SELECT 1; SELECT 2;",
            MultipleStatementsError,
            "Exactly one statement is allowed; found 2.",
        ),
        ("DELETE FROM t", StatementNotAllowedError, "Only SELECT queries are allowed; got DELETE."),
        (
            "EXPLAIN SELECT 1",
            StatementNotAllowedError,
            "Only SELECT queries are allowed; got EXPLAIN.",
        ),
        (
            "WITH a AS (SELECT 1) UPDATE t SET b = 2",
            StatementNotAllowedError,
            "Only SELECT queries are allowed; got UPDATE.",
        ),
        (
            "WITH a AS (DELETE FROM t RETURNING b) SELECT b FROM a",
            StatementNotAllowedError,
            "DELETE is not allowed inside a query.",
        ),
        ("SELECT a INTO b FROM t", StatementNotAllowedError, "SELECT INTO is not allowed."),
        (
            "SELECT a FROM t WHERE a IN (SELECT b FROM t LIMIT 1 FOR UPDATE)",
            StatementNotAllowedError,
            "Locking clauses (FOR UPDATE/SHARE) are not allowed.",
        ),
        ("DELETE_ALL", SqlSyntaxError, "Line 1: 'DELETE_ALL' is not expected here."),
    ],
)
def test_a_text_that_is_not_one_query_is_refused(sql, error, message):
    with pytest.raises(error) as raised:
        parse_query(sql, "postgresql")
    assert str(raised.value) == message


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SELECT a !! b", """this form is not supported near 'select "a" !' (line 1)."""),
    ],
)
def test_what_sqlglot_cannot_read_is_explained_without_its_internals(sql, reason):
    with pytest.raises(SqlError) as raised:
        parse_query(sql, "postgresql")
    assert str(raised.value) == "Sidewit cannot read this SQL: " + reason


@pytest.mark.parametrize(
    ("call", "message"),
    [
        ("upper()", "function 'upper' takes 1 argument, not 0."),
        ("upper(a, b)", "function 'upper' takes 1 argument, not 2."),
        ("count(DISTINCT a, b)", "function 'count' takes 1 argument, not 2."),
        ("count()", "function 'count' takes 1 argument, not 0."),
        ("max(*)", "function 'max' takes 1 argument, not *."),
        ("now(3)", "function 'now' takes 0 arguments, not 1."),
        ("string_agg(a ORDER BY b, c)", "function 'string_agg' takes 2 arguments, not 1."),
        ("trim(a FROM b, c)", "function 'trim' takes 1 to 2 arguments, not 3."),
        ("substring(a)", "function 'substring' takes 2 to 3 arguments, not 1."),
        ("concat()", "function 'concat' takes at least 1 argument, not 0."),
        ("concat_ws(a)", "function 'concat_ws' takes at least 2 arguments, not 1."),
    ],
)
def test_a_known_function_takes_so_many_arguments(call, message):
    with pytest.raises(SqlError) as raised:
        parse_query(f"SELECT 1,\n{call} FROM t", "postgresql")
    assert str(raised.value) == f"Line 2: {message}"


@pytest.mark.parametrize(
    "call",
    [
        *("count(*)", "count(DISTINCT a)", "rank(1, 2)", "random()", "concat(VARIADIC a)"),
        *("trim(LEADING FROM a)", "trim(a, b)", "substring(a FOR 2)", "substring(a FROM b)"),
        *("string_agg(a, b ORDER BY c, d)", "s.upper()", '"Upper"(a, b)', "st_area(a, b, c)"),
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY a)",
    ],
)
def test_calls_with_as_many_arguments_as_the_function_takes(call):
    parse_query(f"SELECT {call} FROM t", "postgresql")


# SQLGlot's tree -----------------------------------------------------------------------------


def _without_parentheses(tree: exp.Expression) -> exp.Expression:
    for node in list(tree.find_all(exp.Paren)):
        node.replace(node.this)
    return tree


def test_operators_bind_in_the_tree_as_in_the_grammar():
    rng = Random(20261226)
    compared = 0
    for _ in range(3000):
        sql = f"SELECT {operation(rng, rng.choice([1, 2, 3, 4]))} AS x FROM t"
        try:
            query = parse_query(sql, "postgresql")
        except SqlSyntaxError:  # `a = b = c`
            continue
        explicit = sqlglot.parse_one(parenthesised(sql), read="postgres")
        _written_as_read(query.tree)
        assert _without_parentheses(query.tree) == _without_parentheses(explicit), sql
        compared += 1
    assert compared > 2000


def _written_as_read(tree: exp.Expression) -> None:
    written = render_sql(tree, "postgresql")
    again = parse_query(written, "postgresql").tree
    assert _without_parentheses(again) == _without_parentheses(tree.copy()), written


def test_what_is_written_is_read_as_the_same_query():
    rng = Random(20261227)
    for _ in range(1000):
        _written_as_read(parse_query(statement(rng), "postgresql").tree)


@pytest.mark.parametrize(
    ("expression", "written"),
    [
        ("a = :a and b < :b_2", "a = :a AND b < :b_2"),
        ("string_agg(distinct a, :p)", "STRING_AGG(DISTINCT a, :p)"),
        ("stddev_samp(a)", "STDDEV_SAMP(a)"),
        *((same, same) for same in ("a ^ 2", "|/ a", "||/ a", "~ ~ a", "a IS NOT NULL")),
        *((same, same) for same in ("ARRAY(SELECT 1)", "ARRAY[(SELECT 1), 2]", "ARRAY[1]")),
        *((same, same) for same in ("CURRENT_TIME", "CURRENT_TIME(3)", "LOCALTIME")),
        # `NOT` and `LIKE` bind looser than the operators they stand for.
        ("a !~ b = c", "(NOT a ~ b) = c"),
        ("a NOT IN (1) = b", "(NOT a IN (1)) = b"),
        ("a ~~ b ~ c", "(a LIKE b) ~ c"),
        ("a NOTNULL IS TRUE", "(a IS NOT NULL) IS TRUE"),
        ("a NOT IN (1) AND a !~ b OR NOT a ~~ b", "NOT a IN (1) AND NOT a ~ b OR NOT a LIKE b"),
    ],
)
def test_how_an_expression_is_written(expression, written):
    tree = parse_query(f"SELECT {expression} FROM t", "postgresql").tree
    assert render_sql(tree.selects[0], "postgresql") == written


SQLGLOT_KEYWORDS = sorted(
    word.lower()
    for word in {
        *(word for word in Postgres.Tokenizer.KEYWORDS if re.fullmatch("[A-Z_]+", word)),
        *Postgres.Parser.FUNCTIONS,
        *Postgres.Parser.FUNCTION_PARSERS,
        *Postgres.Parser.NO_PAREN_FUNCTION_PARSERS,
    }
    - RESERVED
    - FUNCTION_OR_TYPE
)


@pytest.mark.parametrize(
    "form",
    [
        "SELECT {0}, t.{0}, {0}.{0}, {0} + 1, {0} IS NULL, count({0}) AS {0} FROM t WHERE {0} > 2",
        "SELECT a FROM {0} JOIN s AS {0} USING ({0}) WHERE 1 = {0} AND {0} IN (1) ORDER BY {0}",
        "WITH {0} AS (SELECT 1 AS {0}) SELECT {0}::text FROM (SELECT 1) AS q({0}) GROUP BY {0}",
        "SELECT CASE WHEN {0} THEN {0} END, a {0} FROM t {0}, lateral (SELECT {0}) x",
    ],
)
def test_a_name_is_never_a_keyword_of_sqlglot(form):
    """SQLGlot knows the keywords of many databases: `interval > 2`, `if IS NULL`, `alter`."""
    compared = 0
    for word in SQLGLOT_KEYWORDS:
        if "a {0}" in form and word.upper() in NEEDS_AS | {"BETWEEN"}:
            continue
        tree = parse_query(form.format(word), "postgresql").tree
        assert tree == parse_query(form.format(f'"{word}"'), "postgresql").tree, word
        # The same tree as for a name that means nothing to anyone.
        neutral = parse_query(form.format("neutral"), "postgresql").tree
        for name in neutral.find_all(exp.Identifier):
            if name.this == "neutral":
                name.set("this", word)
        assert tree == neutral, word
        compared += 1
    assert compared > 500


def test_the_tree_does_not_depend_on_the_spelling():
    rng = Random(20261227)
    for _ in range(300):
        sql = statement(rng)
        plain = parse_query(sql, "postgresql").tree
        spaced = " /* x */\n-- y\n".join(token.text for token in Lexer(sql))
        assert parse_query(spaced, "postgresql").tree == plain, sql


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ('SELECT ID, "id" FROM Orders', "select id, id from orders"),
        ("SELECT 'a'\n'b'", "SELECT 'ab'"),
        ("SELECT $$it's$$", "SELECT 'it''s'"),
        ("SELECT a::CHARACTER VARYING (3)", "SELECT a::varchar(3)"),
        ("SELECT a::int[3][3], a::int ARRAY", "SELECT a::int4[], a::integer[]"),
        ("SELECT a::pg_catalog.int4", "SELECT CAST(a AS int)"),
        ("SELECT mood 'a', public.\"mood\" 'a'", "SELECT 'a'::mood, 'a'::public.mood"),
        ("SELECT interval(3) '1 day', '1'::interval(3)", "SELECT interval '1 day', '1'::interval"),
        ("SELECT a::variant", "SELECT a::public.variant"),
        ("SELECT a::oid[], oid '1'", "SELECT CAST(a AS pg_catalog.oid[]), '1'::oid"),
        # parentheses and words that change nothing
        ("(((SELECT a FROM t)))", "SELECT a FROM t"),
        (
            "((SELECT a FROM t LIMIT 1) ORDER BY a) OFFSET 2",
            "SELECT a FROM t ORDER BY a LIMIT 1 OFFSET 2",
        ),
        ("SELECT 1 FROM ((SELECT 1)) a", "SELECT 1 FROM (SELECT 1) a"),
        ("SELECT 1 FROM (((a JOIN b ON true)))", "SELECT 1 FROM (a JOIN b ON true)"),
        ("SELECT 1 FROM a, LATERAL f(a.b) c", "SELECT 1 FROM a, f(a.b) c"),
        ("SELECT t.* AS x, t.* y FROM t", "SELECT t.*, t.* FROM t"),
        # names PostgreSQL gives
        ('SELECT 1 FROM f(1), "G"(2) x', 'SELECT 1 FROM f(1) f, "G"(2) x'),
        (
            "SELECT 1 FROM s.f(1), current_date",
            'SELECT 1 FROM s.f(1) f, current_date "current_date"',
        ),
        ("SELECT 1 FROM trim(leading a)", "SELECT 1 FROM trim(leading a) ltrim"),
        (
            "SELECT 1 FROM ROWS FROM (f(1), g(2)) WITH ORDINALITY",
            "SELECT 1 FROM ROWS FROM (f(1), g(2)) WITH ORDINALITY AS f",
        ),
        # a join with a name of its own is a query
        (
            "SELECT 1 FROM ((a JOIN b ON true) JOIN c USING (d)) AS j(x)",
            "SELECT 1 FROM (SELECT * FROM (a JOIN b ON true) JOIN c USING (d)) AS j(x)",
        ),
        ("SELECT a = SOME (b), a = SOME (SELECT 1)", "SELECT a = ANY (b), a = ANY (SELECT 1)"),
        ("SELECT ROW(a, b) = ROW(c, d)", "SELECT (a, b) = (c, d)"),
        ("SELECT interval '1' day", "SELECT '1'::interval day"),
    ],
)
def test_spellings_of_the_same_thing_have_the_same_tree(one, other):
    assert parse_query(one, "postgresql").tree == parse_query(other, "postgresql").tree


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("SELECT interval '1' day", "SELECT interval '1' hour"),
        ("SELECT interval '1' day", "SELECT interval '1'"),
        ("SELECT a::interval year to month", "SELECT a::interval year"),
        # Names that SQLGlot has one node for, and a format that it would translate.
        ("SELECT log(a)", "SELECT log10(a)"),
        ("SELECT now()", "SELECT current_timestamp"),
        ("SELECT json_extract_path(a, 'b')", "SELECT a -> 'b'"),
        ("SELECT to_char(a, '%Y')", "SELECT to_char(a, 'YYYY')"),
    ],
)
def test_different_things_have_different_trees(one, other):
    assert parse_query(one, "postgresql").tree != parse_query(other, "postgresql").tree


def test_a_function_of_another_database_is_a_name_with_arguments():
    known = {*Postgres.Parser.FUNCTIONS, *Postgres.Parser.FUNCTION_PARSERS}
    names = sorted(
        name.lower()
        for name in known - RESERVED - COLUMN_NAME - set(_UNREAD)  # words of the grammar
        if name.lower() not in ARGUMENTS
    )
    assert len(names) > 500
    for arguments in ("", "a", "'1 day', a + 1, 2"):
        written = parse_query(f"SELECT f({arguments}) FROM t", "postgresql").tree.selects[0]
        for name in names:
            call = parse_query(f"SELECT {name}({arguments}) FROM t", "postgresql").tree.selects[0]
            assert (type(call), call.name) == (exp.Anonymous, name)
            assert call.expressions == written.expressions, name


def test_a_list_of_values_is_a_query():
    tree = parse_query("VALUES (1, 2) UNION (VALUES (3, 4) LIMIT 1)", "postgresql").tree
    assert tree.sql(dialect="postgres") == (
        'SELECT * FROM (VALUES (1, 2)) AS "*VALUES*" UNION '
        '(SELECT * FROM (VALUES (3, 4)) AS "*VALUES*" LIMIT 1)'
    )


@pytest.mark.parametrize("quantifier", ["ANY", "SOME", "ALL"])
def test_the_array_or_query_of_a_quantifier_has_one_shape(quantifier):
    node = exp.All if quantifier == "ALL" else exp.Any
    forms = {
        **dict.fromkeys(("a", "ARRAY[1]", "'{1}'", ":a", "a || b", "f(a)", "a[1:2]"), exp.Paren),
        **dict.fromkeys(("SELECT 1", "(SELECT 1)", "VALUES (1)"), exp.Subquery),
        "SELECT 1 UNION SELECT 2": exp.Subquery,
    }
    for operand, shape in forms.items():
        for operator in ("=", "<>", "~~"):
            sql = f"SELECT x {operator} {quantifier} ({operand})"
            comparison = parse_query(sql, "postgresql").tree.expressions[0]
            assert type(comparison.expression) is node, sql
            assert type(comparison.expression.this) is shape, sql


# Types --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("CHARACTER VARYING (20)", "varchar(20)"),
        ("national character varying(5)", "varchar(5)"),
        ("text ARRAY", "text[]"),
        ("numeric(10,2)[3][]", "decimal(10, 2)[][]"),
        ("timestamp(3) with time zone", "timestamptz(3)"),
        ("char", "char(1)"),
        ('"char"', '"char"'),
        ("pg_catalog.int4", "int"),
        ("Interval Day To Second(3)", "interval day to second(3)"),
        ("Shop.Mood", "shop.mood"),
        ('"My"."Mood"[]', '"My"."Mood"[]'),
        ("geometry(Point, 4326)", "geometry(Point, 4326)"),
        ('"time"', "time"),
        ("double", "double"),  # without PRECISION some other type
        ("float", "double precision"),
        ("float(24)", "real"),
        ('"row"', '"row"'),  # a keyword that cannot be a type name without the quotes
        ('"My row"."a""b"(3)', '"My row"."a""b"(3)'),
    ],
)
def test_a_type_has_one_spelling(text, name):
    assert str(parse_type(text)) == name
    assert parse_type(name) == parse_type(text)


@pytest.mark.parametrize("text", ["", "text foo", "int,", "int)", "varchar(max)", "int[", "select"])
def test_text_around_a_type_is_not_ignored(text):
    with pytest.raises(SqlSyntaxError):
        parse_type(text)
