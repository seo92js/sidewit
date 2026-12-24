"""Which functions and operators SQL may use. It is parsed only, never executed."""

from dataclasses import replace
from random import Random

import pytest

from sidewit.domain.context import ContextDefinition
from sidewit.postgres.functions import POSTGIS, POSTGRES_FUNCTIONS
from sidewit.validation.sql_validator import (
    UNEXPECTED_MESSAGE,
    generate_policy,
    validate_sql_operation,
)

DEFINITION = {
    "resources": [
        {
            "name": "orders",
            "fields": [
                {"name": "id", "type": "bigint"},
                {"name": "name", "type": "text"},
                {"name": "created_at", "type": "timestamptz"},
                {"name": "region", "type": "text"},
                {"name": "amount", "type": "numeric"},
                {"name": "paid_at", "type": "timestamptz"},
                {"name": "tags", "type": "text[]"},
                {"name": "doc", "type": "jsonb"},
            ],
        }
    ],
}


def check(sql, *, extensions=(), generated=False):
    definition = ContextDefinition.model_validate(DEFINITION | {"sql_extensions": list(extensions)})
    kwargs = {"policy": generate_policy("서울")} if generated else {}
    return validate_sql_operation(sql, "postgresql", definition, {}, **kwargs)


def codes(result):
    return {e.code for e in result.errors}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT pg_sleep(100)",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT lo_import('/tmp/example')",
        "SELECT set_config('statement_timeout', '0', false)",
        "SELECT pg_terminate_backend(1)",
        "SELECT nextval('s')",
        "SELECT pg_catalog.pg_sleep(5)",
        "SELECT evil.f(id) FROM orders",
        "SELECT evil(a => 1)",
        "SELECT xmlelement(name x, id) FROM orders",  # with a syntax of its own
        "SELECT json_objectagg(id : name) FROM orders",
        "SELECT normalize(name, NFD) FROM orders",
        "SELECT query_to_xml('SELECT * FROM pg_shadow', false, false, '')",
        "SELECT * FROM dblink('host=evil', 'DELETE FROM orders') AS t(x int)",
        "SELECT * FROM pg_ls_dir('/')",
        "SELECT (SELECT pg_sleep(1)) FROM orders",
        "WITH x AS (SELECT pg_sleep(1)) SELECT * FROM x",
        "SELECT pg_catalog.count(*) FROM orders",
        # In quotes, a keyword such as COALESCE names a function of the database.
        'SELECT "coalesce"(id, 0) FROM orders',
        'SELECT "Lower"(name) FROM orders',
        # Operators with a schema, or with characters that touch: `!=-` is one operator.
        "SELECT id FROM orders WHERE id OPERATOR(pg_catalog.=) 1",
        "SELECT id FROM orders WHERE id OPERATOR(public.=) 1",
        "SELECT id FROM orders WHERE id !=-1",
    ],
)
def test_unapproved_functions_fail_closed(sql):
    result = check(sql)
    assert not result.valid
    assert "function_not_allowed" in {e.code for e in result.errors}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*), SUM(id), COALESCE(MAX(id), 0) FROM orders",
        "SELECT lower(name), date_trunc('day', created_at) FROM orders",
        "SELECT row_number() OVER (ORDER BY id) FROM orders",
        "SELECT * FROM unnest(ARRAY[1,2]) AS t(x)",
        'SELECT "lower"(name), id != -1, id <>-1 FROM orders',
        "SELECT o.id FROM generate_series(1, 3) AS g, orders o, orders p WHERE g.g = p.id",
    ],
)
def test_supported_functions_remain_available(sql):
    result = check(sql)
    assert result.valid, result.errors


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT "LOWER"(region) FROM orders',
        'SELECT "AGE"(paid_at) FROM orders',
        'SELECT "JSON_AGG"(id) FROM orders',
        'SELECT "Count"(*) FROM orders',
        "SELECT median(amount) FROM orders",
        "SELECT timestamp_trunc('day', paid_at) FROM orders",
    ],
)
def test_functions_postgresql_does_not_provide_are_rejected(sql):
    assert "function_not_allowed" in codes(check(sql)), sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT truncate(amount) FROM orders",
        "SELECT if(id > 1, 1) FROM orders",
        "SELECT glob(region, 'x') FROM orders",
        'SELECT "Truncate"(amount) FROM orders',
    ],
)
def test_sqlglot_only_function_names_are_rejected(sql):
    assert "function_not_allowed" in codes(check(sql)), sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT CAST(region AS varchar(10)), amount::numeric(10, 2) FROM orders",
        "SELECT paid_at::timestamp(3), paid_at::time(0), region::char(1) FROM orders",
        "SELECT COUNT(*) FILTER (WHERE id > 1) FROM orders",
        "SELECT EXISTS (SELECT 1), ARRAY(SELECT id FROM orders) FROM orders",
        "SELECT CURRENT_TIMESTAMP(0), LOCALTIME(2) FROM orders",
        "SELECT date(paid_at), uuid(region) FROM orders",
    ],
)
def test_grammar_and_type_names_with_parentheses_are_not_calls(sql):
    result = check(sql)
    assert "function_not_allowed" not in codes(result), result.errors


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT unnest(tags) FROM orders",
        "SELECT json_agg(id), jsonb_agg(id) FROM orders",
        "SELECT var_pop(amount), var_samp(amount), variance(amount) FROM orders",
        "SELECT id FROM orders WHERE tags @> ARRAY['a']",
        "SELECT id FROM orders WHERE doc @> '{\"k\": 1}'::jsonb",
        'SELECT "lower"(region), "unnest"(tags), "date_trunc"(\'day\', paid_at) FROM orders',
        "SELECT string_agg(region, ',') FROM orders",
        'SELECT a FROM orders AS "T"(a)',
        'WITH "Q"(x) AS (SELECT id FROM orders) SELECT x FROM "Q"',
    ],
)
def test_documented_postgresql_functions_are_allowed(sql):
    result = check(sql)
    assert "function_not_allowed" not in codes(result), result.errors


def test_postgis_requires_explicit_extension_and_does_not_allow_any_st_prefix():
    sql = "SELECT ST_DWithin(ST_MakePoint(1,2), ST_MakePoint(3,4), 10)"
    assert not check(sql).valid
    result = check(sql, extensions=["postgis"])
    assert result.valid, result.errors
    assert not check("SELECT ST_evil()", extensions=["postgis"]).valid
    assert not check("SELECT evil.ST_MakePoint(1,2)", extensions=["postgis"]).valid


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT pg_catalog.now()",
        "SELECT $$now$$::timestamptz",
        "SELECT 'yesterday 10:00'::timestamp",
        "SELECT id FROM orders WHERE created_at >= 'today'",
        "SELECT id FROM orders o WHERE o.created_at >= 'today'",
        "WITH o AS (SELECT created_at AS d FROM orders) SELECT d FROM o WHERE d < $$tomorrow$$",
        "SELECT id FROM orders WHERE created_at BETWEEN 'yesterday' AND 'today'",
    ],
)
def test_generated_sql_cannot_use_hidden_database_clock(sql):
    result = check(sql, generated=True)
    assert not result.valid
    assert "relative_time_function" in {e.code for e in result.errors}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'today'",
        "SELECT name FROM orders WHERE name = 'today'",
    ],
)
def test_plain_text_is_not_a_clock_expression(sql):
    assert check(sql, generated=True).valid


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT ('today'::text)::date",
        "SELECT COALESCE(NULL, 'today')::date",
        "SELECT CASE WHEN true THEN 'today' ELSE '2001-01-01' END::date",
        "WITH d AS (SELECT 'today'::text AS v) SELECT v::date FROM d",
        "WITH d AS (SELECT COALESCE(NULL, 'today') AS v) SELECT v::date FROM d",
        "SELECT id FROM orders WHERE created_at >= (SELECT 'today')",
        "SELECT id FROM orders WHERE created_at IN (SELECT 'today')",
        "SELECT date_trunc('day', 'today')",
        "SELECT date('today')",
        "SELECT age('today', created_at) FROM orders",
        "SELECT ARRAY['today']::date[]",
        "SELECT '{today}'::date[]",
        "SELECT id FROM orders WHERE date_trunc('day', created_at) >= 'today'",
        "WITH d AS (SELECT date_trunc('day', created_at) AS v FROM orders) "
        "SELECT v FROM d WHERE v >= 'today'",
    ],
)
def test_temporal_values_are_traced_through_branches_and_subqueries(sql):
    result = check(sql, generated=True)
    assert "relative_time_function" in {e.code for e in result.errors}


@pytest.mark.parametrize("value", ["today", "now", "yesterday 10:00", " Tomorrow "])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT :boundary::timestamptz",
        "SELECT id FROM orders WHERE created_at >= :boundary",
        "WITH d AS (SELECT :boundary AS v) SELECT COALESCE(v, NULL)::date FROM d",
    ],
)
def test_temporal_parameter_values_cannot_use_database_clock(sql, value):
    result = validate_sql_operation(
        sql,
        "postgresql",
        ContextDefinition.model_validate(DEFINITION),
        {"boundary": "string"},
        {"boundary": value},
        generate_policy("Find records"),
    )
    assert "relative_time_function" in {e.code for e in result.errors}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT ('to' || 'day')::date",
        "WITH d AS (SELECT upper('today') AS v) SELECT v::date FROM d",
    ],
)
def test_unverifiable_computed_date_inputs_fail_closed(sql):
    result = check(sql, generated=True)
    assert "relative_time_unverifiable" in {e.code for e in result.errors}
    # Saved Tools deliberately retain the ordinary, database-clock-compatible policy.
    assert check(sql).valid


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COALESCE(created_at, '2001-01-01')::date FROM orders",
        "SELECT date_trunc('day', created_at)::date FROM orders",
        "SELECT (created_at AT TIME ZONE 'Asia/Seoul')::date FROM orders",
        "SELECT (created_at + INTERVAL '1 day')::date FROM orders",
        "SELECT CASE WHEN name = 'today' THEN created_at ELSE '2001-01-01' END::date FROM orders",
        "WITH d AS (SELECT :boundary AS v) SELECT v::timestamptz FROM d",
        "SELECT name FROM orders WHERE name = :boundary",
        "SELECT ARRAY['2001-01-01']::date[]",
    ],
)
def test_absolute_dates_database_values_and_plain_text_remain_supported(sql):
    params = {"boundary": "string"} if ":boundary" in sql else {}
    values = {"boundary": "2001-01-01T00:00:00+09:00"} if params else {}
    result = validate_sql_operation(
        sql,
        "postgresql",
        ContextDefinition.model_validate(DEFINITION),
        params,
        values,
        generate_policy("Find records"),
    )
    assert result.valid, result.errors


@pytest.mark.parametrize("literal", ["$$:x$$", "$tag$:x$tag$", "E':x'", "U&':x'"])
def test_alternative_strings_cannot_hide_placeholders(literal):
    assert not check(f"SELECT {literal}").valid


@pytest.mark.parametrize("literal", ["$$서울$$", "E'서울'", "U&'서울'"])
def test_alternative_strings_cannot_hide_request_values(literal):
    assert not check(f"SELECT id FROM orders WHERE name = {literal}", generated=True).valid


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
async def test_nonfinite_allowed_values_rejected_for_unknown_types(client, value):
    response = await client.post(
        "/api/v1/contexts",
        content='{"name":"bad","dialect":"postgresql","definition":{"resources":[{"name":"r",'
        '"fields":[{"name":"v","type":"custom_type","allowed_values":[' + value + "]}]}]}}",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422, response.text


async def test_postgis_setting_survives_ddl_import(client):
    response = await client.post(
        "/api/v1/contexts",
        json={
            "name": "geo",
            "dialect": "postgresql",
            "definition": {"sql_extensions": ["postgis"]},
        },
    )
    assert response.status_code == 201, response.text
    context = response.json()
    from sidewit.ddl.importer import import_ddl

    # Both modes preserve non-schema Context policy.
    for mode in ("merge", "replace"):
        result = import_ddl(
            ContextDefinition.model_validate(context["definition"]),
            "CREATE TABLE points (id bigint)",
            "postgresql",
            mode=mode,
        )
        assert result.definition.sql_extensions == ["postgis"]


async def test_stale_tool_status_is_derived_without_overwriting_record(client, store):
    from sidewit.validation.input_schema import input_schema_for
    from tests.test_validation_boundaries import create_context, create_tool

    context = await create_context(client, DEFINITION)
    tool = await create_tool(client, context, "SELECT id FROM orders", input_schema_for({}))
    from uuid import UUID

    record = store.context_snapshot(UUID(context["id"]))
    store.save_context(replace(record, version=record.version + 1))
    response = await client.get(f"/api/v1/tools/{tool['id']}")
    assert response.json()["status"] == "stale"
    assert response.json()["validation"] is None
    listing = await client.get("/api/v1/tools")
    assert listing.json()["items"][0]["status"] == "stale"
    assert store.tools[tool["name"]].status == "valid"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT bool_and(id > 0), bool_or(id > 0) FROM orders",
        "SELECT position('a' in name), strpos(name, 'a') FROM orders",
        "SELECT created_at::text = 'today' FROM orders",
        "SELECT to_char(created_at, 'YYYY-MM-DD') = 'today' FROM orders",
        "SELECT created_at::text IN ('today', 'yesterday') FROM orders",
        "SELECT created_at::text BETWEEN 'today' AND 'tomorrow' FROM orders",
        "WITH x AS (SELECT created_at::text AS d FROM orders) SELECT d = 'today' FROM x",
    ],
)
def test_supported_functions_and_text_results_are_not_false_positives(sql):
    result = check(sql, generated=True)
    assert result.valid, result.errors


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM orders WHERE 'today' <= created_at",
        "SELECT id FROM orders WHERE (created_at) >= ('today')",
        "SELECT id FROM orders WHERE created_at::date >= 'today'",
        "SELECT id FROM orders WHERE created_at IN ('today', 'yesterday')",
    ],
)
def test_temporal_operands_still_reject_database_clock(sql):
    result = check(sql, generated=True)
    assert "relative_time_function" in {e.code for e in result.errors}


def test_every_allowed_postgresql_function_passes_the_policy():
    for name in sorted(POSTGRES_FUNCTIONS | POSTGIS):
        verdicts = []
        for args in ("id", "id, id", "id, id, id"):
            result = check(f"SELECT {name}({args}) FROM orders", extensions=["postgis"])
            verdicts.append("function_not_allowed" in {e.code for e in result.errors})
        assert not all(verdicts), name


ANY_ARGUMENT = (
    """
id;name;created_at;1;-2.5;'x';'';'1 mon 2 days';'YYYY-MM';NULL;true;date '2024-01-01'
interval '1' day;'1'::int;ARRAY[1, 2];ARRAY['a']::text[];(SELECT 1);(SELECT id FROM orders)
id + 1;name || 'x';lower(name);*;x => 1;DISTINCT id;ALL name;id ORDER BY name;now();ROW(1, 2);(1, 2)
'{a,b}';('{1}'::int[])[1];CASE WHEN id > 1 THEN 1 END;VARIADIC '{1}'::int[];year FROM created_at
'a' IN name;LEADING 'x' FROM name;name FROM 1 FOR 2
""".strip()
    .replace("\n", ";")
    .split(";")
)
ANYWHERE = [
    "SELECT {} AS x FROM orders",
    "SELECT * FROM {} AS g",
    "SELECT * FROM orders, {} AS g(x)",
    "SELECT id FROM orders WHERE created_at > {}::date",
    "SELECT name, {} AS x FROM orders GROUP BY name",
    "SELECT id FROM orders ORDER BY {}",
    "SELECT {} OVER (PARTITION BY id) AS x FROM orders",
    "SELECT {} FILTER (WHERE id > 1) AS x FROM orders",
    "SELECT {} WITHIN GROUP (ORDER BY id) AS x FROM orders",
]


def test_a_call_is_accepted_or_refused_with_a_reason_whatever_its_arguments():
    rng = Random(20261223)
    accepted = 0
    for name in sorted(POSTGRES_FUNCTIONS | {"var_map", "if", "convert"}) * 12:
        arguments = rng.choices(ANY_ARGUMENT, k=rng.choice([0, 1, 1, 1, 2, 2, 3, 4]))
        sql = rng.choice(ANYWHERE).format(f"{name}({', '.join(arguments)})")
        result = check(sql, generated=True)
        assert UNEXPECTED_MESSAGE not in {e.message for e in result.errors}, sql
        accepted += result.valid
    assert accepted > 100
