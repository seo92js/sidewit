"""Differential tests: which values are dates, and which text PostgreSQL reads as one.

A view shows what PostgreSQL has made of a query: the type of its column, and a constant that was
read as a date is that date there. Text that is cast to a date is read when the query runs, so the
random queries do run; all of their dates are of 2001, so one near today is of the clock.
"""

import itertools
import re
from datetime import date, timedelta
from random import Random

import pytest

from sidewit.domain.context import ContextDefinition
from sidewit.domain.dialect import parsed_type
from sidewit.postgres.functions import OPERATORS, POSTGRES_FUNCTIONS
from sidewit.postgres.types import TypeName
from sidewit.sql import parse_query
from sidewit.validation import sql_kinds
from sidewit.validation.sql_analysis import SqlAnalysis
from sidewit.validation.sql_kinds import KindAnalysis, type_kind
from sidewit.validation.sql_validator import GENERATE_POLICY, validate_sql_operation

FIELDS = {
    "id": "bigint",
    "code": "text",
    "y": "integer",
    "created_at": "timestamptz",
    "day": "date",
    "days": "date[]",
    "codes": "text[]",
    "span": "daterange",
    "data": "jsonb",
    "blank": "text",
}
CONTEXT = ContextDefinition.model_validate(
    {
        "resources": [
            {
                "name": "orders",
                "fields": [{"name": name, "type": type_} for name, type_ in FIELDS.items()],
            }
        ]
    }
)
SETUP = f"""
CREATE TEMP TABLE orders ({", ".join(f"{name} {type_}" for name, type_ in FIELDS.items())});
INSERT INTO orders VALUES
    (1, '2001-02-03', 2001, '2001-02-03', '2001-02-03', '{{2001-02-03,2001-02-04}}',
     '{{2001-02-03}}', '[2001-02-03,2001-02-05)', '{{"d": "2001-02-03"}}', '');
INSERT INTO orders (id) VALUES (2);
CREATE FUNCTION pg_temp.read(statements text[])
RETURNS TABLE (definition text, type text, result text) LANGUAGE plpgsql AS $$
DECLARE statement text;
BEGIN
    FOREACH statement IN ARRAY statements LOOP
        definition := NULL;
        type := NULL;
        result := NULL;
        BEGIN
            EXECUTE 'CREATE TEMP VIEW probe AS ' || statement;
            SELECT pg_get_viewdef(attrelid), format_type(atttypid, NULL) INTO definition, type
            FROM pg_attribute WHERE attrelid = to_regclass('pg_temp.probe') AND attnum = 1;
            EXECUTE 'SELECT string_agg(value::text, '' '') FROM probe' INTO result;
            DROP VIEW probe;
        EXCEPTION WHEN OTHERS THEN
        END;
        RETURN NEXT;
    END LOOP;
END $$;
"""


@pytest.fixture
async def read(connection):
    await connection.execute(SETUP)

    async def read(statements: list[str]):
        """(statement, definition of the view, type, result) of those which are valid."""
        found = await connection.fetch("SELECT * FROM pg_temp.read($1)", statements)
        return [(s, *row) for s, row in zip(statements, found, strict=True) if row[0] is not None]

    return read


def kind_of(statement):
    tree = parse_query(statement, "postgresql").tree
    analysis = SqlAnalysis(tree, {}, set())
    return KindAnalysis(analysis, {}, (), {}).of(analysis.scopes[-1], tree.expressions[0])


def reads_clock(statement):
    result = validate_sql_operation(statement, "postgresql", CONTEXT, {}, None, GENERATE_POLICY)
    return any(e.code.startswith("relative_time") for e in result.errors)


async def test_types(connection, read):
    rows = await connection.fetch(
        "SELECT typname, typcategory::text AS category, "
        "coalesce(r.rngsubtype, m.rngsubtype)::regtype::text AS subtype "
        "FROM pg_type t LEFT JOIN pg_range r ON r.rngtypid = t.oid "
        "LEFT JOIN pg_range m ON m.rngmultitypid = t.oid "
        "WHERE typnamespace = 'pg_catalog'::regnamespace AND typtype IN ('b', 'r', 'm') "
        "AND typcategory <> 'A'"
    )
    dates = {row["typname"] for row in rows if row["category"] == "D"}
    names = {row["typname"]: row["subtype"] for row in rows}
    assert {name for name in names if type_kind(TypeName(name)) == "date"} == dates
    ranges = {n for n, subtype in names.items() if subtype and parsed_type(subtype).name in dates}
    assert {name for name in names if type_kind(TypeName(name)) == "range"} == ranges
    # Of the types that hold no text, none has a value that is spelled like one of the words.
    words = ("now", "today", "tomorrow", "yesterday")
    for _, _, type_, text in await read(
        [
            f"SELECT '{word}'::pg_catalog.{name} AS value"
            for name in sorted(sql_kinds._NEITHER & names.keys())
            for word in words
        ]
    ):
        assert text not in words, type_


# A type for each kind of polymorphic argument.
POLYMORPHIC = {
    "timestamptz": ("timestamptz", "tstzrange", "tstzmultirange"),
    "text": ("text", "daterange", "datemultirange"),
    "integer": ("integer", "int4range", "int4multirange"),
}


def concrete(argument, element, range_, multirange):
    return {
        "anyarray": f"{element}[]",
        "anycompatiblearray": f"{element}[]",
        "anyrange": range_,
        "anycompatiblerange": range_,
        "anymultirange": multirange,
        "anycompatiblemultirange": multirange,
    }.get(argument, element if argument.strip('"').startswith("any") else argument)


def word(type_):
    if type_.endswith("[]"):
        return "'{now}'"
    if type_.endswith("multirange"):
        return "'{[now,)}'"
    return "'[now,)'" if type_.endswith("range") else "'now'"


async def assert_same_reading(read, statements):
    """The kind of the value, and whether a constant is a date."""
    found = await read(statements)
    for statement, definition, type_, _ in found:
        wanted = type_kind(parsed_type(type_)) if parsed_type(type_) else "text"
        kind = kind_of(statement)
        # "unknown" is for the difference of two dates: a number, an interval or a date.
        assert kind == wanted or (kind == "unknown" and " - " in statement), (statement, type_)
        constants = len(re.findall(r"\bnow\b", statement))
        seen = len(re.findall(r"\bnow\b", definition))
        assert reads_clock(statement) == (seen < constants), (statement, definition)
    return len(found)


async def test_functions(connection, read):
    rows = await connection.fetch(
        "SELECT proname AS name, prokind::text AS kind, "
        "proargtypes::regtype[]::text[] AS arguments, "
        "coalesce(aggkind::text, 'n') AS aggregate, aggnumdirectargs AS direct "
        "FROM pg_proc LEFT JOIN pg_aggregate ON aggfnoid = pg_proc.oid "
        "WHERE pronamespace = 'pg_catalog'::regnamespace AND proname = ANY ($1) AND pronargs > 0",
        sorted(POSTGRES_FUNCTIONS),
    )
    statements = []
    for row in rows:
        for types in POLYMORPHIC.values():
            arguments = [concrete(argument, *types) for argument in row["arguments"]]
            # 'now' as bytes is not seen in a view either, age(xid) is not about time, and a part
            # of bits counts as text, which only means more care. So does percentile_disc of
            # several fractions, an array, as one date.
            if not {"bytea", "xid", "bit", "double precision[]"}.isdisjoint(arguments):
                continue
            if (row["name"], len(arguments)) == ("age", 1):
                continue  # reads the clock itself
            for typed in itertools.product([True, False], repeat=len(arguments)):
                values = [
                    f"NULL::{argument}" if known else word(argument)
                    for argument, known in zip(arguments, typed, strict=True)
                ]
                call = f"{row['name']}({', '.join(values)})"
                if row["aggregate"] != "n":
                    direct = row["direct"]
                    ordered = values[direct:] or ["NULL::timestamptz"]
                    call = f"{row['name']}({', '.join(values[:direct])}) "
                    call += f"WITHIN GROUP (ORDER BY {', '.join(ordered)})"
                elif row["kind"] == "w":
                    call += " OVER ()"
                statements.append(f"SELECT {call} AS value")
    assert await assert_same_reading(read, list(dict.fromkeys(statements))) > 500


OPERAND_TYPES = (
    "timestamptz date time interval text integer jsonb timestamptz[] text[] tstzrange".split()
)


async def test_operators(read):
    statements = []
    for operator in sorted(OPERATORS):
        for left, right in itertools.product(OPERAND_TYPES, repeat=2):
            statements.append(f"SELECT NULL::{left} {operator} NULL::{right} AS value")
        for type_ in OPERAND_TYPES:
            statements.append(f"SELECT NULL::{type_} {operator} {word(type_)} AS value")
            statements.append(f"SELECT {word(type_)} {operator} NULL::{type_} AS value")
    assert await assert_same_reading(read, statements) > 300


# <name> stands for any of the lines under that name.
GRAMMAR = {
    "constant": """
'2001-02-03'
'2001-02-03'
'today'
' Tomorrow '
'now'
NULL
""",
    "piece": """
blank
'to'
'day'
'-01'
'T'
' '
'2001-02-03'
'yadot'
""",
    "plain text": """
<constant>
<constant>
code
blank
codes[1]
data->>'d'
""",
    "text": r"""
(<text> || <piece>)
(<text> || <text>)
concat(<piece>, <text>)
left(<text>, 10)
substring(<text> from 1 for 10)
replace(<text>, <piece>, <piece>)
regexp_replace(<text>, <piece>, <piece>)
split_part(<text>, <piece>, 1)
reverse(<text>)
initcap(<text>)
translate(<text>, 'abc', 'toy')
coalesce(<text>, <text>)
nullif(<text>, <text>)
greatest(<text>, <text>)
CASE WHEN id = 1 THEN <text> ELSE <text> END
<text>::text
<text>::varchar(5)
(<date>)::text
(SELECT <text>)
(SELECT v FROM (SELECT <text> AS v UNION ALL SELECT <text>) q LIMIT 1)
(SELECT max(v) FROM (VALUES (<text>), (<text>)) q(v))
(SELECT u FROM unnest(ARRAY[<text>, <text>]) AS u LIMIT 1)
(ARRAY[<text>, <text>])[1]
(ARRAY(VALUES (<text>), (<text>)))[1]
(WITH w AS (SELECT <text> AS v) SELECT v FROM w)
(SELECT z FROM (SELECT <text> AS v) q, LATERAL (SELECT q.v AS z) l)
array_to_string(ARRAY[<piece>, <piece>], '')
(SELECT string_agg(v, '') FROM (VALUES (<piece>), (<piece>)) q(v))
(json_build_object('today', <text>)->>'today')
('{"d": "\u0074oday"}'::json->>'d')
encode('\x746f646179'::bytea, 'escape')
to_char(<date>, 'YYYY-MM-01')
to_char(<date>, '"today"')
to_char(<date>, '"toDAY"')
(y || '-02-03')
lag(<text>, 1, <text>) OVER (ORDER BY id)
""",
    "plain date": """
created_at
day
days[1]
lower(span)
<constant>::date
<constant>::timestamptz
date '2001-02-03'
""",
    "date": """
(<text>)::date
(<text>)::date
(<text>)::timestamptz
date(<text>)
CAST(<text> AS timestamp)
coalesce(<date>, <constant>)
greatest(<constant>, <date>)
CASE WHEN id = 1 THEN <date> ELSE <constant> END
nullif(<date>, <constant>)
nullif(<constant>, <date>)
(<date> + interval '1 day')
(<date> AT TIME ZONE 'UTC')
(<constant> AT TIME ZONE 'UTC')
date_trunc('day', <date>)
date_trunc('day', <constant>, 'UTC')
(ARRAY[<date>, <constant>])[2]
('{2001-02-03,today}'::date[])[2]
(days || '{today}')[3]
upper('[2001-02-03,today)'::daterange)
upper((ARRAY[span, '[2001-02-03,today)'])[2])
upper((ARRAY[span] || '{"[2001-02-03,today)"}')[2])
(SELECT max(v) FROM (VALUES (<date>), (<constant>)) q(v))
(SELECT v FROM (SELECT <date> AS v UNION ALL SELECT <constant>) q ORDER BY v DESC LIMIT 1)
(SELECT <date>)
(SELECT u FROM unnest(ARRAY[<date>, <constant>]) AS u ORDER BY 1 DESC LIMIT 1)
(SELECT max(g) FROM generate_series(<constant>, <date>, interval '1000 day') AS g)
max(<date>) OVER ()
lead(<date>, 5, <constant>) OVER (ORDER BY id)
((ARRAY[<text>, <text>])::date[])[1]
to_timestamp(<text>, 'YYYY-MM-DD')
make_date(y, 2, 3)
""",
    "comparison": "\n=\n<>\n<\n>=\nIS DISTINCT FROM\n",
    "condition": """
<date> <comparison> <constant>
<constant> <comparison> <date>
<text> <comparison> <constant>
<date> BETWEEN <constant> AND <constant>
<date> IN (<constant>, <constant>)
<constant> IN (<date>, <constant>)
(<date>, <text>) < (<constant>, <constant>)
(<date>, <text>) IN ((<constant>, <constant>), (<constant>, <text>))
<date> = ANY ('{today}')
<text> = ANY ('{today}')
<constant> = ANY (days || '{2001-02-03}')
<constant> <> ALL (codes)
days && '{today}'
codes && '{today}'
span && '[2001-02-03,today)'
'[yesterday,today]' << span
array_position(days, <constant>) = 1
CASE <date> WHEN <constant> THEN true ELSE false END
(<date>, <date>) OVERLAPS (<constant>, <date>)
rank(<constant>) WITHIN GROUP (ORDER BY <date>) = 1
percentile_disc(0.5) WITHIN GROUP (ORDER BY <date>) > <constant>
age(<date>, <constant>) > '1 day'
<date> < (SELECT <date> UNION SELECT <constant> LIMIT 1)
(SELECT v FROM (SELECT <date> AS v UNION SELECT <constant>) q LIMIT 1) = <constant>
<date>::text = <constant>
concat(<date>, <constant>) = <constant>
data ? <constant>
data->>'today' = <constant>
date_trunc('day', <date>) = <constant>
NOT (<condition>)
""",
}
CHOICES = {name: lines.strip().splitlines() for name, lines in GRAMMAR.items()}


def written(rng, name, depth):
    name = f"plain {name}" if depth <= 0 and f"plain {name}" in CHOICES else name
    form = rng.choice(CHOICES[name])
    return re.sub(r"<([a-z]+)>", lambda part: written(rng, part[1], depth - 1), form)


@pytest.mark.parametrize("seed", range(4))
async def test_random_queries(read, seed):
    rng = Random(seed)
    statements = [
        f"SELECT {written(rng, rng.choice(['date', 'condition']), rng.choice([1, 1, 2, 3]))} "
        "AS value FROM orders"
        for _ in range(600)
    ]
    today = date.today()
    near = re.compile("|".join(str(today + timedelta(days)) for days in (-2, -1, 0, 1, 2)))
    checked = 0
    for statement, definition, _, result in await read(statements):
        seen = near.search(f"{definition} {result}") is not None
        refused = reads_clock(statement)
        if re.search(r"\bdate\b|timestamp|range|(?:'|NULL) IN \(", statement):
            # Text may be read without a trace in the result. In a list after a constant,
            # PostgreSQL compares columns apart from the other values.
            assert refused or not seen, statement
        else:
            assert refused == seen, statement
            checked += 1
    assert checked > 50
