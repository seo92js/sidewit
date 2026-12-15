"""Policy checks that query shapes used to bypass: value rules, relative time, registered
constants and catalog lookups. Structural PostgreSQL parity for the same shapes is in
test_postgres_parity.py."""

import pytest

from sidewit.domain.context import ContextDefinition
from sidewit.validation.sql_validator import (
    DEFAULT_POLICY,
    GENERATE_POLICY,
    analyze_sql_operation,
    validate_sql_operation,
)

CONTEXT = ContextDefinition.model_validate(
    {
        "resources": [
            {
                "name": "orders",
                "fields": [
                    {"name": "id", "type": "bigint"},
                    {"name": "status", "type": "text", "allowed_values": ["ACTIVE", "CANCELLED"]},
                    {"name": "region", "type": "text", "known_values": ["Seoul", "Busan"]},
                    {"name": "created_at", "type": "timestamptz"},
                ],
            },
            {"name": "customers", "fields": [{"name": "id", "type": "bigint"}]},
            {
                "name": "rentals",
                "fields": [{"name": "id", "type": "bigint"}, {"name": "state", "type": "text"}],
            },
        ],
        "rules": [
            {
                "id": "settled",
                "text": "Only settled rentals count.",
                "condition": {"field": "rentals.state", "op": "=", "value": "SETTLED"},
            }
        ],
    }
)


def codes(sql, policy=DEFAULT_POLICY, types=None, values=None):
    result = validate_sql_operation(sql, "postgresql", CONTEXT, types or {}, values, policy)
    return [e.code for e in result.errors]


def allowed(sql, types):
    return analyze_sql_operation(sql, "postgresql", CONTEXT, types).parameter_allowed


# catalog lookups ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'pg_authid'::regclass::oid",
        "SELECT CAST('postgres' AS regrole)",
        "SELECT 'x'::pg_catalog.regclass",
        "SELECT regclass 'x'",
        "SELECT 'x'::\"regtype\"",
        "SELECT id FROM orders WHERE id = 'secret'::regclass::oid::bigint",
    ],
)
@pytest.mark.parametrize("policy", [DEFAULT_POLICY, GENERATE_POLICY])
def test_catalog_lookup_casts_are_rejected(sql, policy):
    assert codes(sql, policy) == ["function_not_allowed"]


def test_oid_itself_is_a_number():
    assert codes("SELECT id::oid FROM orders") == []


# value lineage through renamed, parenthesized and merged columns -----------------------------

CTE = "WITH t AS (SELECT status, region FROM orders) "


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        # x(region, status) swaps the names: x.region is orders.status
        (
            CTE + "SELECT 1 FROM t AS x(region, status) WHERE x.region = 'NOPE'",
            ["value_not_allowed"],
        ),
        (CTE + "SELECT 1 FROM t AS x(region, status) WHERE x.status = 'Seoul'", []),
        (CTE + "SELECT 1 FROM t AS x(region, status) WHERE region = 'NOPE'", ["value_not_allowed"]),
        (
            "WITH t(s, r) AS (SELECT status, region FROM orders) "
            "SELECT 1 FROM t AS x(region) WHERE x.region = 'NOPE'",
            ["value_not_allowed"],
        ),
        # the CTE itself keeps its names for other references
        (CTE + "SELECT 1 FROM t AS x(a), t AS y WHERE y.status = 'NOPE'", ["value_not_allowed"]),
        (
            "SELECT 1 FROM ((orders JOIN customers USING (id))) WHERE status = 'NOPE'",
            ["value_not_allowed"],
        ),
        (
            "SELECT 1 FROM (((orders o JOIN customers c ON true))) WHERE o.status = 'NOPE'",
            ["value_not_allowed"],
        ),
        # JOIN USING / NATURAL compare the merged columns
        (
            "SELECT 1 FROM orders JOIN (SELECT 'NOPE' AS status) q USING (status)",
            ["value_not_allowed"],
        ),
        ("SELECT 1 FROM orders NATURAL JOIN (SELECT 'NOPE' AS status) q", ["value_not_allowed"]),
        (
            "SELECT 1 FROM orders JOIN (SELECT 'ACTIVE' AS status) q USING (status) "
            "WHERE status = 'NOPE'",
            ["value_not_allowed"],
        ),
        ("SELECT 1 FROM orders o JOIN orders p USING (status) WHERE status = 'ACTIVE'", []),
        # through value-preserving wrappers
        (
            "SELECT 1 FROM orders a JOIN (SELECT 'ACTIVE' AS status) b USING (status) "
            "WHERE status::text = 'NOPE'",
            ["value_not_allowed"],
        ),
        (
            "SELECT 1 FROM orders a JOIN (SELECT 'ACTIVE' AS status) b USING (status) "
            "WHERE (status) COLLATE \"C\" = 'NOPE'",
            ["value_not_allowed"],
        ),
        # a merged column of the outer query, read where a and b name other tables
        (
            "SELECT 1 FROM orders a JOIN orders b USING (status) "
            "WHERE EXISTS (SELECT 1 FROM customers a, customers b WHERE status = 'NOPE')",
            ["value_not_allowed"],
        ),
        # three arms: the middle one is region, so the column has no single domain
        (
            "SELECT 1 FROM (SELECT status AS v FROM orders UNION ALL SELECT region FROM orders "
            "UNION ALL SELECT status FROM orders) u WHERE v = 'Seoul'",
            [],
        ),
        (
            "SELECT 1 FROM (SELECT status AS v FROM orders UNION ALL SELECT status FROM orders "
            "UNION ALL SELECT status FROM orders) u WHERE v = 'NOPE'",
            ["value_not_allowed"],
        ),
        # ROW(...) compares element by element like (...)
        ("SELECT 1 FROM orders WHERE ROW(id, status) = ROW(1, 'NOPE')", ["value_not_allowed"]),
    ],
)
def test_value_rules_follow_the_column_postgresql_reads(sql, expected):
    assert codes(sql) == expected


def test_parameter_domains_follow_renames_and_set_operations():
    renamed = CTE + "SELECT 1 FROM t AS x(region, status) WHERE x.region = :r"
    assert allowed(renamed, {"r": "string"}) == {"r": ["ACTIVE", "CANCELLED"]}
    mixed = (
        "SELECT 1 FROM (SELECT status AS v FROM orders UNION ALL SELECT region FROM orders "
        "UNION ALL SELECT status FROM orders) u WHERE v = :p"
    )
    assert allowed(mixed, {"p": "string"}) == {}
    using = "SELECT 1 FROM orders JOIN (SELECT CAST(:s AS text) AS status) q USING (status)"
    assert allowed(using, {"s": "string"}) == {"s": ["ACTIVE", "CANCELLED"]}


def test_a_registered_constant_cannot_be_bound_through_using():
    for sql in [
        "SELECT id FROM rentals JOIN (SELECT CAST(:st AS text) AS state) q USING (state)",
        "SELECT id FROM rentals WHERE state = :st",
    ]:
        assert codes(sql, GENERATE_POLICY, {"st": "string"}, {"st": "SETTLED"}) == [
            "constant_as_parameter"
        ]


# relative time --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM generate_series('yesterday', 'today', interval '1 hour')",
        "SELECT greatest(created_at, 'today') FROM orders",
        "SELECT least(created_at, 'tomorrow') FROM orders",
        "SELECT coalesce(created_at, 'today') FROM orders",
        "SELECT CASE WHEN id > 1 THEN created_at ELSE 'today' END FROM orders",
        "SELECT created_at FROM orders UNION ALL SELECT 'today'",
        "SELECT ARRAY[created_at, 'today'] FROM orders",
        "SELECT 1 FROM orders WHERE (created_at, created_at) OVERLAPS ('today', 'tomorrow')",
        "SELECT 1 FROM orders WHERE created_at - 'today' > interval '0'",
        "SELECT 1 FROM ((orders o CROSS JOIN customers c)) WHERE created_at > 'today'",
        # 'to'<newline>'day' is the constant 'today'
        "SELECT greatest(created_at, 'to'\n'day') FROM orders",
        "SELECT 1 FROM orders WHERE created_at > 'to'\n'day'",
        # aggregates, windows and date arithmetic still carry a date
        "SELECT coalesce(max(created_at), 'today') FROM orders",
        "SELECT coalesce(lag(created_at) OVER (ORDER BY id), 'yesterday') FROM orders",
        "SELECT max(created_at) FROM orders UNION ALL SELECT 'today'",
        "SELECT 1 FROM orders WHERE created_at::date + 1 > 'today'",
        "SELECT * FROM (VALUES ('2024-01-01'::timestamptz), ('today')) v(x)",
        "SELECT 1 FROM orders a JOIN orders b USING (created_at) "
        "WHERE EXISTS (SELECT 1 FROM customers a, customers b WHERE created_at > 'today')",
    ],
)
def test_literals_postgresql_reads_as_dates_follow_the_clock_policy(sql):
    assert codes(sql, GENERATE_POLICY) == ["relative_time_function"]
    assert codes(sql) == []


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT greatest(created_at, '2026-01-01') FROM orders",
        "SELECT created_at + interval '1 day' FROM orders",
        "SELECT created_at - id * interval '1 day' FROM orders",
        "SELECT CASE WHEN id > 1 THEN 'today' ELSE 'later' END AS label FROM orders",
        "SELECT coalesce(region, 'today') FROM orders",
        "SELECT region FROM orders UNION ALL SELECT 'today'",
        "SELECT 1 FROM orders WHERE region LIKE '%today%'",
        "SELECT * FROM generate_series('2026-01-01'::timestamptz, '2026-01-02', interval '1 hour')",
        "SELECT created_at - '1 day'::interval FROM orders",
        "SELECT date_trunc('month', created_at) - CAST('1 month' AS interval) FROM orders",
        "SELECT 1 FROM orders WHERE (created_at, '1 day'::interval) "
        "OVERLAPS ('2026-01-01'::timestamptz, '2026-01-02'::timestamptz)",
        "SELECT max(region) FROM orders UNION ALL SELECT 'today'",
        "SELECT * FROM (VALUES ('today'), ('later')) v(x)",
        "SELECT created_at::date + 1 FROM orders",
    ],
)
def test_text_and_absolute_dates_are_unaffected(sql):
    assert codes(sql, GENERATE_POLICY) == []


def test_parameters_resolved_as_dates_are_checked():
    sql = "SELECT greatest(created_at, :d) FROM orders"
    assert codes(sql, GENERATE_POLICY, {"d": "string"}, {"d": "today"}) == [
        "relative_time_function"
    ]
    assert codes(sql, GENERATE_POLICY, {"d": "date-time"}, {"d": "2026-01-01T00:00:00Z"}) == []
    shifted = "SELECT created_at - :w::interval FROM orders"
    assert codes(shifted, GENERATE_POLICY, {"w": "string"}, {"w": "7 days"}) == []


# literals and calls -------------------------------------------------------------------------


def test_placeholders_inside_national_strings_are_reported():
    assert codes("SELECT N':x' FROM orders", GENERATE_POLICY) == ["placeholder_in_literal"]


def test_only_the_unquoted_row_constructor_is_allowed():
    assert codes("SELECT 1 FROM orders WHERE ROW(id, status) = ROW(1, 'ACTIVE')") == []
    assert codes('SELECT 1 FROM orders WHERE "row"(id) = 1') == ["function_not_allowed"]


def test_unaliased_rows_from_asks_for_an_alias():
    result = validate_sql_operation(
        "SELECT * FROM ROWS FROM (generate_series(1, 2))", "postgresql", CONTEXT, {}
    )
    assert result.errors[0].message == (  # PostgreSQL accepts it; Sidewit needs a name
        "Give ROWS FROM (...) an alias, e.g. ROWS FROM (...) AS t(x)."
    )
