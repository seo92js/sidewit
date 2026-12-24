"""Values of a field compared with an array: an ARRAY constructor and an array parameter are
checked by element, array text ('{A,B}') is not decoded and stays unverifiable."""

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


def check(sql, definition=DEFINITION, policy=None, params=None, values=None):
    context = ContextDefinition.model_validate(definition)
    kwargs = {"policy": policy} if policy is not None else {}
    return validate_sql_operation(sql, "postgresql", context, params or {}, values, **kwargs)


def codes(result):
    return {e.code for e in result.errors}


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
        # The same through the names of a query, and through one element of an array.
        ("ANY(ARRAY(SELECT x FROM (SELECT 'ACTIVE' AS x) q))", set()),
        ("ANY(ARRAY(SELECT x FROM (VALUES ('ACTIVE'), ('NOPE')) v(x)))", {"value_not_allowed"}),
        ("ANY(ARRAY(SELECT unnest(ARRAY['NOPE'])))", {"value_not_allowed"}),
        ("(ARRAY['ACTIVE'])[1]", set()),
        ("(ARRAY['NOPE'])[1]", {"value_not_allowed"}),
        ("ANY(ARRAY(SELECT x FROM (SELECT '{ACTIVE}'::text[] AS x) q))", {"value_unverifiable"}),
        ("ANY((SELECT '{ACTIVE}')::text[])", {"value_unverifiable"}),
        ("('{ACTIVE}'::text[])[1]", {"value_unverifiable"}),
    ],
)
def test_array_constructors_and_subqueries_are_still_checked(operand, expected):
    assert codes(check(f"SELECT id FROM orders WHERE status = {operand}")) == expected


def test_one_constant_may_be_read_as_a_value_and_as_an_array():
    sql = (
        "WITH a AS (SELECT 'ACTIVE' AS v) SELECT 1 FROM orders, a "
        "WHERE status = a.v AND status = ANY(a.v::text[])"
    )
    assert codes(check(sql)) == {"value_unverifiable"}


def test_the_elements_of_a_constant_in_from_are_unknown():
    for array in ("'{ACTIVE}'", "'{ACTIVE}'::text[]"):
        sql = f"SELECT id FROM orders WHERE status IN (SELECT x FROM unnest({array}) AS u(x))"
        assert codes(check(sql)) == {"value_unverifiable"}, array


def test_array_parameter_is_still_checked_element_by_element():
    sql = "SELECT id FROM orders WHERE status = ANY(:s)"
    assert codes(check(sql, params={"s": "string[]"}, values={"s": ["ACTIVE"]})) == set()
    assert codes(check(sql, params={"s": "string[]"}, values={"s": ["NOPE"]})) == {
        "value_not_allowed"
    }


@pytest.mark.parametrize(
    "operand, expected",
    [("ANY('{2024-01-01}')", set()), ("ANY('{yesterday}')", {"relative_time_function"})],
)
def test_date_words_are_found_in_array_text(operand, expected):
    result = check(
        f"SELECT id FROM orders WHERE paid_at = {operand}",
        definition={"resources": PLAIN["resources"]},
        policy=GENERATE_POLICY,
    )
    assert codes(result) == expected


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


def test_array_looking_text_as_an_element_may_be_array_text():
    # With another element of type text[], PostgreSQL decodes '{ACTIVE,NOPE}' to two values.
    sql = "SELECT id FROM orders WHERE status = ANY(ARRAY['{ACTIVE,NOPE}', 'ACTIVE'])"
    assert codes(check(sql, NUMBERED)) == {"value_unverifiable"}
    # A row of VALUES has the type text, so there it is one value.
    rows = "SELECT id FROM orders WHERE status = ANY(ARRAY(VALUES ('[1:1]={NOPE}')))"
    assert codes(check(rows, NUMBERED)) == {"value_not_allowed"}
