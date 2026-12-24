"""The generate policy keeps PostgreSQL's clock out of a query, also where it hides in text:
'today' is a date wherever PostgreSQL reads a date. test_relative_time_postgres.py compares the
same rules with PostgreSQL."""

import pytest

from sidewit.domain.context import ContextDefinition
from sidewit.sql import parse_query
from sidewit.validation.sql_analysis import SqlAnalysis
from sidewit.validation.sql_kinds import KindAnalysis
from sidewit.validation.sql_validator import GENERATE_POLICY, validate_sql_operation

FIELDS = {
    "id": "bigint",
    "code": "text",
    "y": "integer",
    "created_at": "timestamptz",
    "paid_at": "timestamptz",
    "day": "date",
    "open_time": "time",
    "days": "date[]",
    "span": "tstzrange",
    "data": "jsonb",
    "mood": "mood",
}
CONTEXT = ContextDefinition.model_validate(
    {
        "resources": [
            {
                "name": "orders",
                "fields": [
                    *({"name": name, "type": type_} for name, type_ in FIELDS.items()),
                    {"name": "due", "type": "due_kind", "allowed_values": ["today", "later"]},
                ],
            }
        ]
    }
)


def codes(sql, values=None, **parameters):
    result = validate_sql_operation(sql, "postgresql", CONTEXT, parameters, values, GENERATE_POLICY)
    return {e.code for e in result.errors}


@pytest.mark.parametrize(
    "value",
    [
        "greatest(created_at, paid_at) > 'today'",
        "open_time > 'now'",
        "days[1] = 'today'",
        "lower(span) > 'today'",
        "make_date(y, 1, 1) > 'today'",
        "to_timestamp(y) > 'today'",
        "date(created_at) = 'today'",
        "(created_at + (paid_at - created_at)) > 'today'",
        "(SELECT max(created_at) FROM orders) > 'today'",
        "percentile_disc(0.5) WITHIN GROUP (ORDER BY created_at) > 'today'",
        "rank('today') WITHIN GROUP (ORDER BY created_at)",
        "lag(created_at, 1, 'today') OVER (ORDER BY id)",
        "coalesce(created_at, 'today')",
        "ARRAY[created_at, 'today']",
        "ARRAY[(SELECT created_at), 'today']",
        # Every value of an IN list has one type, also if the left side is a constant.
        "'2001-01-01' IN (date '2001-01-01', 'today')",
        "'today' AT TIME ZONE 'UTC'",
        "date_trunc('day', 'today', 'UTC')",
        "age('today', '2001-01-01')",
        "day - 'today'",
        # The text of arrays and ranges.
        "created_at = ANY ('{2001-01-01,today}')",
        "days || '{today}'",
        "days && '{\"to\\day\"}'",
        "array_position(days, 'today')",
        "span && '[yesterday,2001-01-01)'",
        "ARRAY[span] || '{\"[today,)\"}'",
        "'{}'::tstzrange[] || '{\"[today,)\"}'",
        "lower(('{\"[2001-01-01,)\"}'::tstzrange[])[1]) > 'today'",
        "nullif('2001-01-01', created_at) > 'today'",
        "'[yesterday,today)'::tstzrange",
        "'{today}'::date[]",
        "(ARRAY['2001-01-01', 'today'])[1]::date",
        "unnest(ARRAY['2001-01-01', 'today'])::date",
        "'todayish'::varchar(5)::date",
        "('today', 1) IN (SELECT created_at, y FROM orders)",
        "('today', 1) < (SELECT created_at, y FROM orders LIMIT 1)",
    ],
)
def test_word_read_as_a_date(value):
    assert codes(f"SELECT {value} FROM orders") == {"relative_time_function"}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT u FROM orders, unnest(days) AS u WHERE u = 'today'",
        "SELECT q.m FROM (SELECT max(created_at) AS m FROM orders) q WHERE q.m > 'today'",
        "SELECT g FROM generate_series('today', '2001-01-01', interval '1 day') AS g",
        "SELECT created_at FROM orders UNION ALL SELECT 'today'",
        "SELECT * FROM unnest('{2001-01-01}'::date[]) UNION SELECT day FROM orders "
        "UNION SELECT 'today'",
        "SELECT v FROM (VALUES (date '2001-01-01'), ('today')) q(v)",
        "SELECT u::date FROM unnest(ARRAY['2001-01-01', 'today']) AS u",
        "SELECT 1 FROM orders o, LATERAL (SELECT o.day AS d UNION ALL SELECT NULL) l "
        "WHERE l.d = 'today'",
    ],
)
def test_word_read_as_a_date_in_another_query(sql):
    assert codes(sql) == {"relative_time_function"}


@pytest.mark.parametrize(
    "value",
    [
        # Text stays text next to a date.
        "'now: ' || created_at",
        "concat(created_at, ' now')",
        "to_char(created_at, '\"today\" HH24')",
        "jsonb_build_object('today', created_at)",
        "created_at::text = 'today'",
        "data->>'today' = 'today'",
        "span = '[2001-01-01,2001-02-01)' AND code = 'today'",
        "CASE WHEN code = 'today' THEN created_at END",
        # Dates in the text of the database, or put together from parts without such a word.
        "(data->>'ordered_at')::date",
        "json_extract_path_text(data::json, 'today')::date",
        "left(code, 8)::date",
        "split_part(code, 'T', 1)::date",
        "replace(code, 'T', ' ')::timestamp",
        "regexp_replace(code, '[^0-9-]', '', 'g')::date",
        "(y || '-01-01')::date",
        "concat_ws('-', y, id, '01')::date",
        "to_char(created_at, 'YYYY-MM-01')::date",
        "to_char(created_at, 'YYYY-MM-DD\"T\"HH24:MI')::timestamp",
        "(code || '-' || code || '-' || code)::date",
        "nullif(code, '')::date",
        "max(code)::date",
        "'{2001-01-01}'::date[]",
        # Dates, and what is made of them.
        "paid_at <= created_at + 7 * interval '1 day'",
        "(paid_at - created_at)::time",
        "(created_at + interval '1 day')::date",
        "created_at = ANY ('{2001-01-01}')",
        "date_trunc('week', created_at)::date",
    ],
)
def test_harmless_dates_and_text(value):
    assert codes(f"SELECT {value} FROM orders") == set()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT d::date FROM generate_series('2001-01-01'::date, '2001-02-01', '1 day') AS d",
        "SELECT d.day::date, count(o.id) FROM generate_series('2001-01-01'::date, "
        "'2001-01-31'::date, interval '1 day') AS d(day) "
        "LEFT JOIN orders o ON o.created_at::date = d.day::date GROUP BY 1",
        "SELECT (item->>'on')::date FROM orders, jsonb_array_elements(data) AS item",
        "WITH RECURSIVE d(day) AS (SELECT date '2001-01-01' UNION ALL "
        "SELECT day + 1 FROM d WHERE day < '2001-01-31') SELECT day::timestamptz FROM d",
        "SELECT u || ' today' FROM orders, unnest(days) AS u",
    ],
)
def test_calendars_and_lists(sql):
    assert codes(sql) == set()


@pytest.mark.parametrize(
    "text",
    [
        "'to' || 'day'",
        "lower('TODAY')",
        "reverse('yadot')",
        "translate('12345', '12345', 'today')",
        "replace('2001-01-01', '2001-01-01', 'now')",
        "to_char(created_at, '\"toDAY\"')",
        "string_agg(code, 'today')",
        # In several steps, with text of the database that may be empty between them.
        "('to' || code) || 'day'",
        "concat(left('to', 2), code, '') || right('day', 3)",
        "(SELECT v || 'day' FROM (SELECT code || 'to' AS v FROM orders) q)",
        "coalesce('to' || code, 'x') || 'day'",
        "(CASE WHEN id = 1 THEN code || 'x' ELSE 'to' || code END) || 'day'",
        "(WITH RECURSIVE t(v) AS (SELECT 'to' UNION SELECT v || 'day' FROM t) SELECT v FROM t)",
        "to_char(created_at, '\"to\"') || 'day'",
        # Letters that are written as numbers.
        "'{\"d\": \"\\u0074oday\"}'::json->>'d'",
        "json_extract_path_text('{\"d\": \"\\u0074oday\"}', 'd')",
        "encode('\\x746f646179', 'escape')",
        "encode(decode('796573746572646179' || code, 'hex'), 'escape')",
    ],
)
def test_text_that_could_spell_a_word_is_unverifiable(text):
    assert codes(f"SELECT ({text})::date FROM orders") == {"relative_time_unverifiable"}


def test_words_are_followed_through_every_round_of_a_recursive_query():
    sql = (
        "WITH RECURSIVE t(a, b, c) AS (SELECT {}, '2001-01-02', {} UNION ALL "
        "SELECT b, c, a FROM t WHERE a <> 'x') SELECT a::date FROM t"
    )
    assert codes(sql.format("'2001-01-01'", "'2001-01-03'")) == set()
    assert codes(sql.format("'2001-01-01'", "'today'")) == {"relative_time_function"}
    assert codes(sql.format("'2001-01-01'", "'to' || 'day'")) == {"relative_time_unverifiable"}
    # What was found for one column on the way to another is not all of its values.
    result = validate_sql_operation(
        sql.format("'2001-01-01'", "'today'").replace("a::date", "b::date, a::date, c::date"),
        "postgresql",
        CONTEXT,
        {},
        None,
        GENERATE_POLICY,
    )
    assert {e.ref for e in result.errors} == {f"CAST({c} AS DATE)" for c in "abc"}


@pytest.mark.parametrize(
    ("type_", "kind"),
    [
        *(("date", "date"), ("date-time", "date"), ("date[]", "dates"), ("integer", "other")),
        *(("string", "untyped"), ("string[]", "untyped"), ("number[]", "other")),
    ],
)
def test_parameters_have_a_type_unless_they_are_text(type_, kind):
    tree = parse_query("SELECT :p", "postgresql").tree
    analysis = SqlAnalysis(tree, {}, set())
    kinds = KindAnalysis(analysis, {}, (), {"p": type_})
    assert kinds.of(analysis.scopes[0], tree.selects[0]) == kind


def test_parameter_values_are_checked_one_by_one():
    sql = "SELECT id FROM orders WHERE created_at = ANY (:dates)"
    assert codes(sql, dates="string[]") == set()  # nothing to check yet
    assert codes(sql, {"dates": ["2001-01-01"]}, dates="string[]") == set()
    assert codes(sql, {"dates": ["2001-01-01", "today"]}, dates="string[]") == {
        "relative_time_function"
    }
    computed = "SELECT (:part || 'day')::date"
    assert codes(computed, {"part": "2001-01-"}, part="string") == set()
    assert codes(computed, {"part": "to"}, part="string") == {"relative_time_unverifiable"}


def test_word_next_to_an_unknown_type():
    # `mood` may be an enum or a domain over a date; `due` lists its values.
    result = validate_sql_operation(
        "SELECT id FROM orders WHERE mood = 'today'",
        "postgresql",
        CONTEXT,
        {},
        None,
        GENERATE_POLICY,
    )
    assert [(e.code, e.ref) for e in result.errors] == [
        ("relative_time_unverifiable", "mood = 'today'")
    ]
    assert "allowed_values" in result.errors[0].message
    assert codes("SELECT 'today'::mood") == {"relative_time_unverifiable"}
    assert codes("SELECT ROW('today', id)::order_item FROM orders") == {
        "relative_time_unverifiable"
    }
    assert codes("SELECT * FROM unnest('{}'::mood[]) UNION SELECT 'today'") == {
        "relative_time_unverifiable"
    }
    assert codes("SELECT id FROM orders WHERE mood LIKE '%today%'") == set()
    assert codes("SELECT id FROM orders WHERE mood = 'glad' AND mood <> code::mood") == set()
    assert codes("SELECT id FROM orders WHERE due = 'today' OR due = 'today'::due_kind") == set()


@pytest.mark.parametrize(
    ("expression", "code", "ref"),
    [
        ("current_time", "relative_time_function", "CURRENT_TIME"),
        ("max('today'::date) - 1", "relative_time_function", "CAST('today' AS DATE)"),
        (
            "('today' || string_agg(DISTINCT code, :p))::date",
            "relative_time_unverifiable",
            "CAST(('today' || STRING_AGG(DISTINCT code, :p)) AS DATE)",
        ),
    ],
)
def test_an_error_names_the_expression(expression, code, ref):
    result = validate_sql_operation(
        f"SELECT {expression} FROM orders",
        "postgresql",
        CONTEXT,
        {"p": "string"} if ":p" in expression else {},
        None,
        GENERATE_POLICY,
    )
    assert [(e.code, e.ref) for e in result.errors] == [(code, ref)]


def test_every_use_of_the_clock_is_reported_at_once():
    result = validate_sql_operation(
        "SELECT now()::date, timeofday()::date FROM orders WHERE created_at > 'today'",
        "postgresql",
        CONTEXT,
        {},
        None,
        GENERATE_POLICY,
    )
    assert [e.code for e in result.errors] == ["relative_time_function"] * 3
