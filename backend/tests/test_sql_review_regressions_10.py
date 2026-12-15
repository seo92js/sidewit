"""Validator gaps from the tenth review: array text under ANY/ALL, unscoped subqueries,
DISTINCT ON output names and whole-row references."""

import pytest

from sidewit.domain.context import ContextDefinition
from sidewit.validation.sql_validator import (
    GENERATE_POLICY,
    validate_sql_operation,
)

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


def check(sql, definition=DEFINITION, policy=None, params=None, values=None):
    context = ContextDefinition.model_validate(definition)
    kwargs = {"policy": policy} if policy is not None else {}
    return validate_sql_operation(sql, "postgresql", context, params or {}, values, **kwargs)


def codes(result):
    return {e.code for e in result.errors}


# array text under ANY / SOME / ALL


@pytest.mark.parametrize(
    "operand",
    [
        "ANY('{ACTIVE}')",
        "ANY('{NOPE}')",
        "ANY('{ACTIVE,NOPE}')",
        "SOME('{ACTIVE}')",
        "ANY('{ACTIVE}'::text[])",
        "ANY(CAST('{ACTIVE}' AS text[]))",
        "ANY('{ACTIVE}'::text::text[])",
    ],
)
def test_array_text_is_not_read_as_one_value(operand):
    # Sidewit does not decode PostgreSQL array text, so neither accept nor reject an element.
    result = check(f"SELECT id FROM orders WHERE status = {operand}")
    assert codes(result) == {"value_unverifiable"}
    assert "Array text" in result.errors[0].message
    assert "ARRAY[" in result.errors[0].message


def test_array_text_under_all_and_through_a_cte_is_unverifiable():
    assert codes(check("SELECT id FROM orders WHERE status <> ALL('{ACTIVE}')")) == {
        "value_unverifiable"
    }
    for cte in ("SELECT '{ACTIVE}' AS v", "SELECT '{ACTIVE}'::text[] AS v"):
        sql = f"WITH a AS ({cte}) SELECT 1 FROM orders, a WHERE status = ANY(a.v::text[])"
        assert codes(check(sql)) == {"value_unverifiable"}, cte


@pytest.mark.parametrize(
    ("operand", "expected"),
    [
        ("ANY(ARRAY['ACTIVE'])", set()),
        ("ANY(ARRAY['NOPE'])", {"value_not_allowed"}),
        ("ANY(ARRAY['ACTIVE']::text[])", set()),
        ("ANY(ARRAY[['ACTIVE']])", set()),
        ("ANY(ARRAY(SELECT 'NOPE'))", {"value_not_allowed"}),
        ("ANY(ARRAY(SELECT 'ACTIVE' UNION SELECT 'CANCELLED'))", set()),
        # A parenthesized query is a subquery: '{ACTIVE}' is one row value.
        ("ANY((SELECT '{ACTIVE}'))", {"value_not_allowed"}),
        ("ANY(SELECT 'ACTIVE')", set()),
    ],
)
def test_array_constructors_and_subqueries_are_still_checked(operand, expected):
    assert codes(check(f"SELECT id FROM orders WHERE status = {operand}")) == expected


def test_array_parameter_is_still_checked_element_by_element():
    sql = "SELECT id FROM orders WHERE status = ANY(:s)"
    assert codes(check(sql, params={"s": "string[]"}, values={"s": ["ACTIVE"]})) == set()
    assert codes(check(sql, params={"s": "string[]"}, values={"s": ["NOPE"]})) == {
        "value_not_allowed"
    }


def test_array_text_of_dates_is_unverifiable_under_generate():
    plain_dates = {"resources": PLAIN["resources"]}
    for operand in ("ANY('{2024-01-01}')", "ANY('{yesterday}')"):
        result = check(
            f"SELECT id FROM orders WHERE paid_at = {operand}",
            definition=plain_dates,
            policy=GENERATE_POLICY,
        )
        assert "relative_time_unverifiable" in codes(result), operand


def test_array_text_on_a_registered_constant_field_fails_closed_under_generate():
    definition = {
        **DEFINITION,
        "rules": [
            {
                "id": "active",
                "text": "Active only",
                "condition": {"field": "orders.status", "op": "=", "value": "ACTIVE"},
            }
        ],
    }
    result = check(
        "SELECT id FROM orders WHERE status = ANY('{ACTIVE}')",
        definition=definition,
        policy=GENERATE_POLICY,
    )
    assert codes(result) == {"value_unverifiable"}


# subqueries sqlglot builds no scope for


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 FROM orders UNION SELECT 1 FROM orders LIMIT (SELECT max(bogus) FROM customers)",
        "SELECT 1 FROM orders UNION SELECT 1 FROM orders OFFSET (SELECT max(id) FROM customers)",
        "SELECT 1 FROM orders UNION SELECT 1 FROM orders ORDER BY (SELECT 1)",
        "SELECT * FROM (orders o JOIN customers c ON c.id IN (SELECT bogus FROM customers)) j",
        "SELECT 1 FROM orders o JOIN LATERAL (VALUES ((SELECT max(id) FROM customers))) v(x) "
        "ON true",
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
    ],
)
def test_scoped_rewrites_of_those_positions_are_accepted(sql):
    assert check(sql, definition=PLAIN).valid


# DISTINCT ON output names, whole-row references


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
        ("SELECT DISTINCT ON (x) id AS x, region AS x FROM orders", "unknown_field"),
        ("SELECT DISTINCT ON (3) id, status FROM orders", "sql_analysis_error"),
    ],
)
def test_distinct_on_rejects_what_postgres_rejects(sql, code):
    assert codes(check(sql, definition=PLAIN)) == {code}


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


# analysis state


def test_failed_analysis_still_runs_the_other_checks_without_crashing():
    # Duplicate aliases fail SqlAnalysis; value and relative-time checks must not read it.
    result = check(
        "SELECT 1 FROM orders a, customers a WHERE a.paid_at > 'yesterday'",
        policy=GENERATE_POLICY,
    )
    assert "sql_analysis_error" in codes(result)
    assert "value_unverifiable" in codes(result)
    assert all("could not analyze this SQL" not in e.message for e in result.errors)


@pytest.mark.parametrize(
    "group_by",
    ["GROUPING SETS ((s, r), ())", "ROLLUP ((s, r))", "CUBE ((s, r))", "(s, r)"],
)
def test_output_names_inside_grouping_tuples_still_resolve(group_by):
    sql = f"SELECT status AS s, region AS r, count(*) FROM orders GROUP BY {group_by}"
    assert check(sql, PLAIN).errors == []


NUMBERED = {
    "resources": [
        {
            "name": "orders",
            "fields": [
                {"name": "id", "type": "integer"},
                {"name": "n", "type": "integer", "allowed_values": [1, 2]},
                {"name": "status", "type": "text", "allowed_values": ["ACTIVE", "CANCELLED"]},
            ],
        }
    ]
}


def test_messages_show_numbers_as_written_and_constructed_elements_as_values():
    [error] = check("SELECT id FROM orders WHERE n = 3", NUMBERED).errors
    assert error.message.startswith("3 is not an allowed value of orders.n.")
    # ARRAY(VALUES ...) builds an array from rows: each row is one value, checked as such.
    sql = "SELECT id FROM orders WHERE status = ANY(ARRAY(VALUES ('{v}')))"
    assert check(sql.format(v="ACTIVE"), NUMBERED).errors == []
    assert codes(check(sql.format(v="NOPE"), NUMBERED)) == {"value_not_allowed"}
    # An element that is itself cast to an array is array text again (a 2-D array).
    nested = check("SELECT id FROM orders WHERE status = ANY(ARRAY['{ACTIVE}'::text[]])", NUMBERED)
    assert codes(nested) == {"value_unverifiable"}


def test_array_looking_text_inside_a_constructor_is_array_text():
    # With another element of type text[], PostgreSQL decodes '{ACTIVE,NOPE}' to two values.
    sql = "SELECT id FROM orders WHERE status = ANY(ARRAY['{ACTIVE,NOPE}', 'ACTIVE'])"
    assert codes(check(sql, NUMBERED)) == {"value_unverifiable"}
    rows = "SELECT id FROM orders WHERE status = ANY(ARRAY(VALUES ('[1:1]={NOPE}')))"
    assert codes(check(rows, NUMBERED)) == {"value_unverifiable"}
