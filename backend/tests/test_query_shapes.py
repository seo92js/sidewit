"""What a query may consist of: subqueries at every place, names that take a second meaning
(output columns, tables, keywords), and forms that are refused because they cannot be checked."""

import pytest

from sidewit.domain.context import ContextDefinition
from sidewit.validation.input_schema import input_schema_for
from sidewit.validation.sql_validator import (
    GENERATE_POLICY,
    validate_sql_operation,
)
from tests.test_validation_boundaries import create_context

DEFINITION = {
    "resources": [
        {
            "name": "orders",
            "fields": [
                {"name": "id", "type": "integer"},
                {"name": "status", "type": "text", "allowed_values": ["ACTIVE", "CANCELLED"]},
                {"name": "region", "type": "text", "known_values": ["Seoul", "Busan"]},
                {"name": "paid_at", "type": "timestamptz"},
            ],
        },
        {
            "name": "customers",
            "fields": [{"name": "id", "type": "integer"}, {"name": "name", "type": "text"}],
        },
    ],
}
# The same tables without value policies: only name checks apply.
PLAIN = {
    "resources": [
        {"name": r["name"], "fields": [{"name": f["name"], "type": f["type"]} for f in r["fields"]]}
        for r in DEFINITION["resources"]
    ]
}
KEYED = {
    "resources": [
        {
            "name": "orders",
            "fields": [
                {"name": "id", "type": "integer", "primary_key": True, "nullable": False},
                {"name": "status", "type": "text"},
            ],
        }
    ]
}


def check(sql, definition=DEFINITION, policy=None, params=None, values=None):
    context = ContextDefinition.model_validate(definition)
    kwargs = {"policy": policy} if policy is not None else {}
    return validate_sql_operation(sql, "postgresql", context, params or {}, values, **kwargs)


def codes(result):
    return {e.code for e in result.errors}


# subqueries ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 FROM orders UNION SELECT 1 FROM orders LIMIT (SELECT max(bogus) FROM customers)",
        "SELECT 1 FROM orders UNION SELECT 1 FROM orders OFFSET (SELECT max(id) FROM customers)",
        "SELECT 1 FROM orders UNION SELECT 1 FROM orders ORDER BY (SELECT 1)",
        "SELECT 1 FROM orders WHERE id IN "
        "(SELECT 1 FROM orders UNION SELECT 1 FROM orders LIMIT (SELECT max(id) FROM customers))",
    ],
)
def test_unscoped_subqueries_fail_closed_without_value_policies(sql):
    result = check(sql, definition=PLAIN)
    assert "sql_analysis_error" in codes(result)
    assert any("cannot check a subquery" in e.message for e in result.errors)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM (SELECT 1 AS n FROM orders UNION SELECT 1 FROM orders) u "
        "LIMIT (SELECT max(id) FROM customers)",
        "SELECT * FROM orders o JOIN customers c ON c.id IN (SELECT id FROM customers)",
        "SELECT * FROM generate_series(1, (SELECT max(id) FROM customers)) g",
        "SELECT * FROM (VALUES ((SELECT max(id) FROM customers))) v(x)",
        "SELECT 1 FROM orders o JOIN LATERAL (VALUES ((SELECT max(id) FROM customers))) v(x) "
        "ON true",
        "SELECT * FROM (orders o JOIN customers c ON c.id IN (SELECT id FROM customers)) j",
    ],
)
def test_subqueries_in_other_positions_are_checked(sql):
    assert check(sql, definition=PLAIN).valid
    assert codes(
        check(sql.replace("(id)", "(bogus)").replace("SELECT id", "SELECT bogus"), definition=PLAIN)
    ) == {"unknown_field"}


UNSCOPED = "SELECT id FROM orders UNION SELECT id FROM orders LIMIT (SELECT max(id) FROM orders)"


def test_unscoped_subquery_fails_closed():
    # Its names cannot be resolved, so it is rejected even without value policies.
    plain = {"resources": [{"name": "orders", "fields": [{"name": "id", "type": "integer"}]}]}
    assert codes(check(UNSCOPED, definition=plain)) == {"sql_analysis_error"}
    assert codes(check(UNSCOPED)) == {"sql_analysis_error", "value_unverifiable"}
    dated = (
        "SELECT id FROM orders UNION SELECT id FROM orders "
        "LIMIT (SELECT count(*) FROM orders WHERE paid_at >= '00:00 yesterday')"
    )
    plain = {"resources": DEFINITION["resources"]}
    assert not check(dated, policy=GENERATE_POLICY, definition=plain).valid


def test_failed_analysis_still_runs_the_other_checks_without_crashing():
    # Duplicate aliases fail SqlAnalysis; value and relative-time checks must not read it.
    result = check(
        "SELECT 1 FROM orders a, customers a WHERE a.paid_at > 'yesterday'",
        policy=GENERATE_POLICY,
    )
    assert "sql_analysis_error" in codes(result)
    assert "value_unverifiable" in codes(result)
    assert all("could not analyze this SQL" not in e.message for e in result.errors)


# output columns -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT DISTINCT ON (s) status AS s, id FROM orders ORDER BY s, id",
        "SELECT DISTINCT ON ((s)) status AS s FROM orders",
        "SELECT DISTINCT ON (c) count(*) AS c FROM orders GROUP BY status",
        "SELECT DISTINCT ON (2) id, status FROM orders ORDER BY 2",
    ],
)
def test_distinct_on_takes_output_names_and_positions(sql):
    assert check(sql, definition=PLAIN).valid, check(sql, definition=PLAIN).errors


@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("SELECT DISTINCT ON (s + 1) id AS s FROM orders", "unknown_field"),
        ("SELECT DISTINCT ON (x) id AS x, region AS x FROM orders", "ambiguous_field"),
        ("SELECT DISTINCT ON (3) id, status FROM orders", "sql_analysis_error"),
    ],
)
def test_distinct_on_rejects_what_postgres_rejects(sql, code):
    assert codes(check(sql, definition=PLAIN)) == {code}


@pytest.mark.parametrize(
    "group_by",
    ["GROUPING SETS ((s, r), ())", "ROLLUP ((s, r))", "CUBE ((s, r))", "(s, r)"],
)
def test_output_names_inside_grouping_tuples_still_resolve(group_by):
    sql = f"SELECT status AS s, region AS r, count(*) FROM orders GROUP BY {group_by}"
    assert check(sql, PLAIN).errors == []


async def test_primary_key_group_by(client):
    ctx = await create_context(client, KEYED)
    r = await client.post(
        "/api/v1/validate",
        json={
            "context_id": ctx["id"],
            "operation": {"type": "sql", "statement": "SELECT id,status FROM orders GROUP BY id"},
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["valid"], r.text


# tables and keywords ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT o FROM orders o",
        "SELECT orders FROM orders",
        "SELECT (o).status FROM orders o",
        "SELECT 1 FROM orders o WHERE o = o",
        "SELECT q FROM (SELECT status FROM orders) q",
        "SELECT 1 FROM customers c WHERE EXISTS (SELECT 1 FROM orders WHERE c IS NOT NULL)",
    ],
)
def test_whole_row_references_are_rejected_with_a_clear_message(sql):
    # A row value carries every column, which value policies cannot follow.
    result = check(sql)
    assert codes(result) == {"unknown_field"}
    assert "whole-row references are not supported" in result.errors[0].message


def test_a_column_named_like_its_table_is_a_column():
    definition = {"resources": [{"name": "tags", "fields": [{"name": "tags", "type": "text"}]}]}
    assert check("SELECT tags FROM tags", definition=definition).valid


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM ghosts JOIN phantoms USING (id)",
        "SELECT id FROM (ghosts JOIN phantoms USING (id)) JOIN orders o ON true",
    ],
)
def test_using_join_of_unknown_tables_reports_them_instead_of_crashing(sql):
    definition = ContextDefinition.model_validate(
        {"resources": [{"name": "orders", "fields": [{"name": "id", "type": "bigint"}]}]}
    )
    result = validate_sql_operation(sql, "postgresql", definition, {})
    assert "unknown_resource" in [e.code for e in result.errors]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM (TABLE secret) s",
        "SELECT (TABLE secret) FROM orders",
        "WITH s AS (TABLE secret) SELECT * FROM s",
    ],
)
def test_table_command_is_not_read_as_a_column(sql):
    with_table_resource = {
        **DEFINITION,
        "resources": [
            *DEFINITION["resources"],
            {"name": "table", "fields": [{"name": "x", "type": "text"}]},
        ],
    }
    for definition in (DEFINITION, with_table_resource):
        result = check(sql, definition=definition)
        assert not result.valid
        assert "sql_parse_error" in codes(result), result.errors


def test_reserved_words_after_a_dot_are_names():
    definition = {
        "resources": [
            {
                "name": "orders",
                "fields": [{"name": "order", "type": "integer"}, {"name": "user", "type": "text"}],
            }
        ]
    }
    result = check("SELECT o.order, o.user FROM orders o", definition=definition)
    assert result.valid, result.errors


def test_reserved_words_remain_usable_as_output_labels_and_quoted_names():
    result = check('SELECT id AS "table", region AS "select" FROM orders AS "where"')
    assert result.valid, result.errors


async def test_catalog_not_context_resource(client):
    ctx = await create_context(client, KEYED)
    r = await client.post(
        "/api/v1/tools",
        json={
            "context_id": ctx["id"],
            "name": "catalog_tool",
            "description": "probe",
            "operation": {"type": "sql", "statement": "SELECT rolname FROM pg_roles"},
            "input_schema": input_schema_for({}),
        },
    )
    assert r.status_code == 422, r.text
