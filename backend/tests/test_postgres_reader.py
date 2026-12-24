"""Differential tests: Sidewit must read a query as PostgreSQL does. PostgreSQL shows its own
reading as the text of a view, which has every parenthesis and the stored name of every type.

The random queries have fixed seeds; change them to look for more.
"""

import re
from random import Random

import asyncpg
import pytest

from sidewit.postgres import keywords
from sidewit.postgres.errors import SqlError, SqlSyntaxError
from sidewit.postgres.functions import ARGUMENTS, OPERATORS, POSTGRES_FUNCTIONS
from sidewit.postgres.types import BUILT_IN_TYPES, parse_type
from sidewit.sql import parse_query, render_sql
from sidewit.validation.sql_analysis import OUTPUT_PARAMETERS
from tests.random_sql import (
    BINARY_OPERATORS,
    PREFIX_OPERATORS,
    TABLES,
    damaged,
    operation,
    parenthesised,
    statement,
)
from tests.test_postgres_grammar import ACCEPTED, ACCEPTED_SINCE, REFUSED


async def _postgres_reads_the_same(
    connection: asyncpg.Connection, pairs: list[tuple[str, str]]
) -> None:
    async def reading(*queries: str) -> str:
        sources = ", ".join(f"({query}) AS q{i}" for i, query in enumerate(queries))
        await connection.execute(f"CREATE OR REPLACE TEMP VIEW probe AS SELECT 1 FROM {sources}")
        return await connection.fetchval("SELECT pg_get_viewdef('probe'::regclass)")

    for start in range(0, len(pairs), 50):
        first, second = zip(*pairs[start : start + 50], strict=True)
        if await reading(*first) != await reading(*second):
            for one, other in zip(first, second, strict=True):
                assert await reading(one) == await reading(other), one


async def _syntax_error(connection: asyncpg.Connection, sql: str) -> str | None:
    """What PostgreSQL's parser says, before it looks up tables, functions and types."""
    try:
        async with connection.transaction():
            await connection.prepare(sql)
    except (
        asyncpg.PostgresSyntaxError,
        asyncpg.WindowingError,
        asyncpg.InvalidParameterValueError,
    ) as error:
        return str(error) if _FROM_THE_PARSER.search(str(error)) else None
    except (asyncpg.PostgresError, ValueError):
        pass
    return None


# The analysis after it uses the same error code.
_FROM_THE_PARSER = re.compile(
    r"syntax error|unterminated|zero-length|multiple .* clauses not allowed|must have an alias|"
    r"conflicting|trailing junk|WITH TIES|frame|cannot use|syntax is not supported|"
    r"wrong number of parameters|must be simple constants|precision for type float"
)

# Booleans that take every operator and give a boolean: only the grouping is left to differ.
_EVERY_OPERATOR = """
CREATE SCHEMA grouping;
SET LOCAL search_path = grouping, pg_catalog;
CREATE FUNCTION two(boolean, boolean) RETURNS boolean LANGUAGE sql IMMUTABLE AS 'SELECT $1';
CREATE FUNCTION one(boolean) RETURNS boolean LANGUAGE sql IMMUTABLE AS 'SELECT $1';
CREATE FUNCTION pg_catalog.timezone(boolean, boolean) RETURNS boolean
    LANGUAGE sql IMMUTABLE AS 'SELECT $1';
CREATE FUNCTION pg_catalog.similar_to_escape(boolean) RETURNS boolean
    LANGUAGE sql IMMUTABLE AS 'SELECT $1';
CREATE TABLE t (a boolean, b boolean, c boolean, d boolean, e boolean);
"""


async def test_operators_are_grouped_as_in_postgres(connection):
    await connection.execute(_EVERY_OPERATOR)
    for name in BINARY_OPERATORS:
        if name not in {"=", "<>", "!=", "<", ">", "<=", ">="}:
            await connection.execute(
                f"CREATE OPERATOR grouping.{name} "
                "(LEFTARG = boolean, RIGHTARG = boolean, FUNCTION = two)"
            )
    for name in PREFIX_OPERATORS:
        await connection.execute(
            f"CREATE OPERATOR grouping.{name} (RIGHTARG = boolean, FUNCTION = one)"
        )
    rng = Random(20261223)
    pairs = []
    for _ in range(3000):
        sql = f"SELECT {operation(rng, rng.choice([1, 2, 3, 4]))} AS x FROM t"
        try:
            pairs.append((sql, parenthesised(sql)))
        except SqlError:  # `a = b = c`
            assert await _syntax_error(connection, sql), sql
    assert len(pairs) > 2000
    await _postgres_reads_the_same(connection, pairs)


async def test_the_tree_keeps_the_meaning_of_a_statement(connection):
    """What Sidewit writes from its tree is the same query to PostgreSQL."""
    await connection.execute(f"CREATE SCHEMA shop; SET LOCAL search_path = shop; {TABLES}")
    rng = Random(20261224)
    pairs = []
    while len(pairs) < 1000:
        sql = statement(rng)
        try:
            async with connection.transaction():
                await connection.prepare(sql)
        except asyncpg.PostgresError:
            continue  # a type or a column does not fit
        pairs.append((sql, render_sql(parse_query(sql, "postgresql").tree, "postgresql")))
    await _postgres_reads_the_same(connection, pairs)


# What PostgreSQL's parser takes and Sidewit refuses on purpose: an operator's keyword as a label
# without AS (`SELECT id in FROM t`), `?` in the place of a value, which other tools use as a
# placeholder, a field of EXTRACT that PostgreSQL would look up in vain, and TABLE.
_REFUSED_ON_PURPOSE = re.compile(
    r"(?i)\b(and|or|not|is|in|at|like|ilike|between|similar|collate|operator)\s*(,|\)|$|"
    r"(from|where|group|having|window|order|limit|offset|fetch|union|intersect|except)\b)|"
    r"\?|extract|^TABLE\b"
)
# Required until version 16.
_OLDER_POSTGRES = "subquery in FROM must have an alias"


async def test_only_what_postgres_can_parse_is_sql(connection):
    rng = Random(20261225)
    accepted = 0
    for _ in range(6000):
        sql = damaged(rng, statement(rng))
        theirs = await _syntax_error(connection, sql)
        try:
            query = parse_query(sql, "postgresql")
        except SqlSyntaxError as error:
            modifiers = "parentheses after a type" in str(error)  # PostgreSQL says so later
            assert theirs or modifiers or _REFUSED_ON_PURPOSE.search(sql), f"{error} {sql}"
        except SqlError:
            pass  # one of the few forms SQLGlot does not read
        else:
            accepted += 1
            assert theirs is None or _OLDER_POSTGRES in theirs or "?" in query.placeholders, sql
    assert accepted > 300


async def test_the_examples_of_the_grammar_are_right(connection):
    major = connection.get_server_version().major
    for sql in [*ACCEPTED, *(sql for sql, since in ACCEPTED_SINCE.items() if major >= since)]:
        assert await _syntax_error(connection, sql) is None, sql
    for sql, _ in REFUSED:
        assert await _syntax_error(connection, sql) or _REFUSED_ON_PURPOSE.search(sql), sql


async def test_keywords_are_those_of_postgres(connection):
    rows = await connection.fetch(
        "SELECT upper(word), catcode::text, barelabel FROM pg_get_keywords()"
    )
    # The lists have the keywords of newer versions too. JSON is an ordinary name up to 16.
    known = {word for word, code, _ in rows if (word, code) != ("JSON", "U")}
    assert keywords.RESERVED & known == {word for word, code, _ in rows if code == "R"}
    assert keywords.FUNCTION_OR_TYPE & known == {word for word, code, _ in rows if code == "T"}
    assert keywords.COLUMN_NAME & known == {word for word, code, _ in rows if code == "C"}
    assert keywords.NEEDS_AS & known == {word for word, _, bare in rows if not bare}


async def test_operators_and_types_are_those_of_postgres(connection):
    operators = await connection.fetch(
        "SELECT oprname FROM pg_operator WHERE oprnamespace = 'pg_catalog'::regnamespace"
    )
    assert OPERATORS - {"!="} <= {name for (name,) in operators}
    rows = await connection.fetch(
        "SELECT typname FROM pg_type WHERE typnamespace = 'pg_catalog'::regnamespace "
        "AND typtype IN ('b', 'r', 'm') AND typname !~ '^(_|pg_[^ls])'"
    )
    types = {name for (name,) in rows}
    internal = {"aclitem", "gtsvector", "int2vector", "oidvector"}
    serial = {"smallserial", "serial", "bigserial", "serial2", "serial4", "serial8"}
    assert types - internal == BUILT_IN_TYPES - serial


async def test_the_columns_of_functions_are_those_of_postgres(connection):
    rows = await connection.fetch(
        """
        SELECT DISTINCT proname, ARRAY(
            SELECT proargnames[i] FROM generate_subscripts(proargmodes, 1) AS i
            WHERE proargmodes[i] IN ('o', 'b', 't') ORDER BY i)
        FROM pg_proc WHERE pronamespace = 'pg_catalog'::regnamespace AND proname = ANY ($1)
        """,
        sorted(POSTGRES_FUNCTIONS),
    )
    named = {name: columns for name, columns in rows if columns}
    del named["unnest"]  # what it returns depends on its argument
    assert named == OUTPUT_PARAMETERS


# In a version after 14 these take more arguments.
_SINCE = {"regexp_replace": 15, "regexp_like": 15, "generate_series": 16, "random": 17}


async def test_functions_take_as_many_arguments_as_in_postgres(connection):
    rows = await connection.fetch(
        """
        SELECT proname, min(CASE WHEN aggkind IN ('o', 'h') THEN aggnumdirectargs
                            ELSE pronargs - pronargdefaults END) AS least,
               max(CASE WHEN provariadic <> 0 THEN 100
                        WHEN aggkind IN ('o', 'h') THEN aggnumdirectargs
                        ELSE pronargs END) AS most,
               bool_or(pronargs = 0 AND prokind = 'a') AS star
        FROM pg_proc LEFT JOIN pg_aggregate ON aggfnoid = pg_proc.oid
        WHERE pronamespace = 'pg_catalog'::regnamespace AND proname = ANY ($1)
        GROUP BY proname
        """,
        sorted(POSTGRES_FUNCTIONS),
    )
    version = connection.get_server_version().major
    found = {
        name: (1 if star else least, None if most == 100 else most)  # count(*), not count()
        for name, least, most, star in rows
        if version >= _SINCE.get(name, 0)
    }
    found["unnest"] = (1, None)  # in FROM it takes several arrays
    assert found == {name: ARGUMENTS[name] for name in found}
    # The rest have rules of their own in the grammar, or are the names of types.
    of_the_grammar = "coalesce greatest json_array least nullif trim uuid".split()
    assert set(ARGUMENTS) - {name for name, *_ in rows} - set(_SINCE) == set(of_the_grammar)


@pytest.mark.parametrize("array", ["", "[]", "[3]", "[][]", " ARRAY", " ARRAY[3]"])
async def test_types_are_read_as_in_postgres(connection, array):
    """The columns PostgreSQL makes of these spellings are those it makes of Sidewit's."""
    spelled = [spelling + array for spelling in TYPES]

    async def columns(table: str, types: list[str]) -> list[str]:
        definitions = ", ".join(f"c{i} {type_}" for i, type_ in enumerate(types))
        await connection.execute(f"CREATE TEMP TABLE {table} ({definitions})")
        rows = await connection.fetch(
            "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
            f"WHERE attrelid = '{table}'::regclass AND attnum > 0 ORDER BY attnum"
        )
        return [name for (name,) in rows]

    await connection.execute('CREATE SCHEMA "My"; CREATE TYPE "My"."Mood" AS ENUM (\'a\')')
    await connection.execute("CREATE TYPE variant AS ENUM ('a')")
    expected = await columns("as_written", spelled)
    assert await columns("as_read", [str(parse_type(text)) for text in spelled]) == expected
    # And of the type of a cast in a query, which SQLGlot writes.
    casts = parse_query(
        f"SELECT {', '.join(f'CAST(NULL AS {text})' for text in spelled)}", "postgresql"
    ).tree.expressions
    assert len(casts) == len(spelled)
    in_query = [cast.to.sql(dialect="postgres") for cast in casts]
    # SQLGlot has neither the precision of an interval nor arrays of one with fields.
    kept = r"interval(\(\d\)|.*(?=\[))"
    expected = [re.sub(kept, "interval", name.replace("second(3)", "second")) for name in expected]
    assert await columns("as_cast", in_query) == expected


TYPES = (
    """
int;integer;int4;smallint;int2;bigint;int8;real;float4;float;float(1);float(24);float(25);float8
double precision;dec;dec(5);dec(5, 2);decimal(10,2);numeric;numeric(10, 2);boolean;bool
bit;bit(3);bit varying;bit varying(3);varbit(4);character;character(3);char;char(3);bpchar;nchar
nchar(3);national character(3);national char;national char varying(3);nchar varying(3)
character varying;character varying(3);char varying(3);varchar;varchar (3);text;TEXT;name;uuid
date;time;time(3);time with time zone;time(3) with time zone;time without time zone;timetz(3)
timestamp;timestamp(3);timestamp with time zone;timestamp(3) with time zone;timestamptz(3)
timestamp without time zone;interval;interval(3);interval year;interval year to month
interval day to second(3);interval second(3);json;jsonb;xml;money;inet;cidr;macaddr;bytea;point
path;tsvector;tsquery;int4range;"char";pg_catalog.int4;pg_catalog."char";pg_catalog.varchar(3)
"int4";"varchar"(3);"timestamptz"(3);"My"."Mood";variant;Variant;public.variant
""".strip()
    .replace("\n", ";")
    .split(";")
)
