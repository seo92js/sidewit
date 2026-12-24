"""When a condition in SQL meets a `constraints` expectation: only if the rows of the answer had
to meet it, however it is written. test_eval_constraints_postgres.py compares the same rule with
the rows PostgreSQL returns."""

import time
from zoneinfo import ZoneInfo

import pytest

from sidewit.domain.context import ContextDefinition
from sidewit.domain.operation import SqlOperation
from sidewit.eval.analysis import AnalysisError, analyze
from sidewit.eval.cases import ConstraintExpectation, OperationExpectations
from sidewit.eval.scoring import _constraint_failures, score_operation

CONTEXT = ContextDefinition.model_validate(
    {
        "resources": [
            {
                "name": table,
                "fields": [
                    {"name": name, "type": type_, "primary_key": name == "id"}
                    for name, type_ in fields.items()
                ],
            }
            for table, fields in {
                "orders": {
                    "id": "bigint",
                    "customer_id": "bigint",
                    "status": "text",
                    "amount": "numeric",
                    "ordered_at": "timestamptz",
                },
                "customers": {"id": "bigint", "region": "text", "active": "boolean"},
                "items": {"id": "bigint", "order_id": "bigint", "quantity": "integer"},
            }.items()
        ]
    }
)
VALUES = {"region": "Busan", "other": "Seoul", "none": None, "regions": ["Busan", "Seoul"]}


def failures(expected, statement):
    expected = expected if isinstance(expected, list) else [expected]
    constraints = [ConstraintExpectation(**e) for e in expected]
    nulls = frozenset(name for name, value in VALUES.items() if value is None)
    facts = analyze(statement, "postgresql", CONTEXT, nulls)
    return list(_constraint_failures(constraints, facts, VALUES, ZoneInfo("UTC")))


COMPLETED = {"field": "orders.status", "op": "=", "value": "COMPLETED"}
BUSAN = {"field": "customers.region", "op": "=", "parameter_value": "Busan"}
NOT_CANCELLED = {"field": "orders.status", "op": ["!=", "not in"], "value": "CANCELLED"}


@pytest.mark.parametrize(
    "source",
    [
        "orders o WHERE o.status = 'COMPLETED'",
        "orders o WHERE 'COMPLETED' = o.status",
        "orders o WHERE o.status IN ('COMPLETED')",
        "orders o WHERE o.status = ANY (ARRAY['COMPLETED'])",
        "orders o WHERE o.status = ALL (ARRAY['COMPLETED'])",
        "orders o WHERE NOT o.status <> 'COMPLETED'",
        "orders o WHERE NOT (o.status <> 'COMPLETED' OR o.amount < 0)",
        "orders o WHERE (o.status = 'COMPLETED' AND o.amount > 1) OR o.status IN ('COMPLETED')",
        "orders o WHERE o.status = 'COMPLETED' OR FALSE",
        "orders o, generate_series(1, 3) AS g(n) WHERE o.status = 'COMPLETED' AND o.amount > g.n",
        "(SELECT * FROM orders WHERE status = 'COMPLETED') o",
        "(SELECT id, amount, status AS s FROM orders) o WHERE o.s = 'COMPLETED'",
        "(SELECT amount, status FROM orders UNION ALL SELECT amount, status FROM orders) o "
        "WHERE o.status = 'COMPLETED'",
        "(orders o JOIN customers c ON c.id = o.customer_id AND o.status = 'COMPLETED') "
        "JOIN items i ON i.order_id = o.id",
        "customers c, LATERAL (SELECT x.amount FROM orders x WHERE x.customer_id = c.id "
        "AND x.status = 'COMPLETED') o",
        # The same primary key: the same row.
        "orders o JOIN orders x ON x.id = o.id AND x.status = 'COMPLETED'",
        "orders o WHERE o.id IN (SELECT id FROM orders WHERE status = 'COMPLETED')",
        "orders o WHERE o.id = ANY (SELECT id FROM orders WHERE status = 'COMPLETED')",
        "orders o WHERE EXISTS (SELECT 1 FROM orders x WHERE x.id = o.id "
        "AND x.status = 'COMPLETED')",
        "(SELECT id, amount FROM orders INTERSECT SELECT id, amount FROM orders "
        "WHERE status = 'COMPLETED') o",
        "(SELECT amount FROM orders WHERE status = 'COMPLETED' INTERSECT "
        "SELECT amount FROM orders) o",
        # Another row, but with the same status.
        "orders o WHERE o.status IN (SELECT status FROM orders WHERE status = 'COMPLETED')",
        "orders o WHERE EXISTS (SELECT 1 FROM items i WHERE i.order_id = o.id "
        "AND o.status = 'COMPLETED' UNION ALL SELECT 1 FROM customers c "
        "WHERE c.id = o.customer_id AND o.status = 'COMPLETED')",
    ],
)
def test_a_condition_that_every_row_meets_counts(source):
    assert failures(COMPLETED, f"SELECT SUM(o.amount) FROM {source}") == []


@pytest.mark.parametrize(
    "source",
    [
        "orders o",
        "orders o WHERE o.status <> 'COMPLETED'",
        "orders o WHERE o.status IN ('COMPLETED', 'PENDING')",
        "orders o WHERE o.status <> ANY (ARRAY['COMPLETED', 'PENDING'])",
        "orders o WHERE o.status = 'COMPLETED' OR o.amount > 0",
        "orders o WHERE o.status = 'COMPLETED' OR TRUE",
        "orders o WHERE o.status = 'COMPLETED' OR o.status IS NULL",
        "orders o WHERE NOT (o.status = 'COMPLETED')",
        # Not of the field itself.
        "orders o WHERE lower(o.status) = 'COMPLETED'",
        "orders o WHERE lower(o.status) IS NULL",
        "orders o WHERE lower(o.status) IN (SELECT c.region FROM customers c)",
        "orders o WHERE o.status > ANY (SELECT c.region FROM customers c)",
        "orders o WHERE (o.status = 'COMPLETED') IS UNKNOWN",
        "orders o WHERE EXISTS (SELECT 1 FROM items i WHERE i.order_id = o.id "
        "AND o.status = 'COMPLETED' UNION ALL SELECT 1 FROM customers c "
        "WHERE c.id = o.customer_id)",
        # The complement: rows without a partner that meets the condition.
        "orders o WHERE o.id NOT IN (SELECT id FROM orders WHERE status = 'COMPLETED')",
        "orders o WHERE NOT o.id = ANY (SELECT id FROM orders WHERE status = 'COMPLETED')",
        "orders o WHERE o.id <> ALL (SELECT id FROM orders WHERE status = 'COMPLETED')",
        "orders o WHERE NOT EXISTS (SELECT 1 FROM orders x WHERE x.id = o.id "
        "AND x.status = 'COMPLETED')",
        "orders o LEFT JOIN orders x ON x.id = o.id AND x.status = 'COMPLETED' WHERE x.id IS NULL",
        "(SELECT * FROM orders EXCEPT SELECT * FROM orders WHERE status = 'COMPLETED') o",
        # A partner that is the same for every row, or another order of the same customer.
        "orders o WHERE EXISTS (SELECT 1 FROM orders WHERE status = 'COMPLETED')",
        "orders o WHERE o.customer_id IN (SELECT customer_id FROM orders "
        "WHERE status = 'COMPLETED')",
        "orders o JOIN (SELECT customer_id FROM orders WHERE status = 'COMPLETED') x "
        "ON x.customer_id = o.customer_id",
        # A value, not a condition.
        "orders o WHERE (SELECT COUNT(*) FROM orders WHERE status = 'COMPLETED') > 0",
        "orders o WHERE (SELECT COUNT(*) FROM items i WHERE i.order_id = o.id "
        "AND o.status = 'COMPLETED') = 0",
        "(SELECT amount, status = 'COMPLETED' AS done FROM orders) o",
        # The fourth column of the table is not its status.
        "orders AS o(id, customer_id, amount, status) WHERE o.status = 'COMPLETED'",
    ],
)
def test_a_condition_that_some_rows_do_not_meet_does_not_count(source):
    assert len(failures(COMPLETED, f"SELECT SUM(o.amount) FROM {source}")) == 1


@pytest.mark.parametrize(
    ("statement", "passes"),
    [
        ("SELECT SUM(amount) FROM {done} UNION ALL SELECT SUM(amount) FROM {done}", True),
        ("SELECT SUM(amount) FROM {done} UNION ALL SELECT SUM(amount) FROM orders", False),
        ("SELECT (SELECT SUM(amount) FROM {done}), (SELECT COUNT(*) FROM {done})", True),
        ("SELECT (SELECT SUM(amount) FROM {done}), (SELECT COUNT(*) FROM orders)", False),
        ("SELECT SUM(amount), (SELECT COUNT(*) FROM {done}) FROM orders", False),
        ("SELECT a.n, b.n FROM (SELECT COUNT(*) AS n FROM {done}) a, "
         "(SELECT COUNT(*) AS n FROM orders) b", False),
        ("WITH m AS (SELECT ordered_at, SUM(amount) AS t FROM {done} GROUP BY 1) "
         "SELECT x.t - y.t FROM m x JOIN m y ON y.ordered_at < x.ordered_at", True),
        ("WITH o AS (SELECT * FROM orders) SELECT (SELECT SUM(amount) FROM o "
         "WHERE status = 'COMPLETED'), (SELECT COUNT(*) FROM o)", False),
        # A value that the outer query does not use is no part of the answer.
        ("SELECT SUM(t.amount) FROM (SELECT amount, (SELECT COUNT(*) FROM orders) AS n "
         "FROM {done}) t", True),
        # Another table answers another part of the question.
        ("SELECT (SELECT SUM(amount) FROM {done}), (SELECT COUNT(*) FROM customers)", True),
        ("SELECT 'a', SUM(amount) FROM {done} UNION ALL SELECT 'b', COUNT(*) FROM customers", True),
        ("SELECT 'a', COUNT(*) FROM items UNION ALL SELECT 'b', SUM(amount) FROM {done} "
         "UNION ALL SELECT 'c', SUM(quantity) FROM items", True),
        # What only decides which rows count does not need the condition, unless it is all there is.
        ("SELECT SUM(amount) FROM {done} WHERE customer_id IN (SELECT customer_id FROM orders "
         "WHERE amount > 5)", True),
        ("SELECT id FROM customers c WHERE EXISTS (SELECT 1 FROM {done} "
         "WHERE customer_id = c.id)", True),
        ("SELECT id FROM customers c WHERE (SELECT COUNT(*) FROM {done} "
         "WHERE customer_id = c.id) > 3", True),
        ("SELECT id FROM customers WHERE id IN (SELECT i.order_id FROM items i "
         "WHERE i.order_id IN (SELECT id FROM {done}))", True),
        ("SELECT id FROM customers c WHERE EXISTS (SELECT 1 FROM {done} WHERE customer_id = c.id) "
         "AND EXISTS (SELECT 1 FROM orders WHERE customer_id = c.id AND amount > 5)", False),
        ("SELECT COUNT(*), (SELECT COUNT(*) FROM {done}) FROM customers c "
         "WHERE EXISTS (SELECT 1 FROM orders WHERE customer_id = c.id)", False),
        ("SELECT (SELECT COUNT(*) FROM customers c WHERE EXISTS (SELECT 1 FROM orders "
         "WHERE customer_id = c.id)) / (SELECT COUNT(*) FROM {done})", False),
    ],
)  # fmt: skip
def test_every_part_of_the_answer_needs_the_condition(statement, passes):
    done = "(SELECT * FROM orders WHERE status = 'COMPLETED') done"
    assert (failures(COMPLETED, statement.format(done=done)) == []) is passes


@pytest.mark.parametrize(
    ("source", "passes"),
    [
        ("orders o JOIN customers c ON c.id = o.customer_id WHERE c.region = :region", True),
        ("orders o JOIN customers c ON c.id = o.customer_id AND c.region = :region", True),
        ("orders o WHERE o.customer_id IN (SELECT id FROM customers WHERE region = :region)", True),
        ("orders o WHERE o.customer_id NOT IN (SELECT id FROM customers WHERE region = :region)",
         False),
        ("orders o WHERE EXISTS (SELECT 1 FROM customers WHERE region = :region)", False),
        ("orders o JOIN customers c ON c.id = o.customer_id "
         "WHERE o.customer_id IN (SELECT id FROM customers WHERE region = :region)", True),
        ("orders o WHERE o.customer_id IN (SELECT id FROM customers WHERE region = :other)", False),
        # Both parts of a UNION say it of the order around them, or only one.
        ("orders o WHERE EXISTS (SELECT 1 FROM customers c WHERE c.id = o.customer_id "
         "AND c.region = :region UNION ALL SELECT 1 FROM customers c WHERE c.id = o.customer_id "
         "AND c.region = :region)", True),
        ("orders o WHERE EXISTS (SELECT 1 FROM customers c WHERE c.id = o.customer_id "
         "AND c.region = :region UNION ALL SELECT 1 FROM items i WHERE i.order_id = o.id)", False),
        ("orders o WHERE o.customer_id IN (SELECT id FROM customers WHERE region = :region "
         "UNION SELECT order_id FROM items)", False),
        ("orders o JOIN (SELECT id FROM customers WHERE region = :region "
         "UNION SELECT order_id FROM items) t ON t.id = o.customer_id", False),
        ("(SELECT amount FROM orders EXCEPT SELECT o.amount FROM orders o JOIN customers c "
         "ON c.id = o.customer_id WHERE c.region = :region) o", False),
        # A part of a UNION that leaves the table out has no condition on it.
        ("(SELECT amount FROM orders UNION ALL SELECT o.amount FROM orders o JOIN customers c "
         "ON c.id = o.customer_id WHERE c.region = :region) o", False),
        ("(SELECT o.amount FROM orders o JOIN customers c ON c.id = o.customer_id "
         "WHERE c.region = :region UNION ALL SELECT amount FROM orders) o", False),
        ("(SELECT o.amount FROM orders o JOIN customers c ON c.id = o.customer_id "
         "WHERE c.region = :region UNION ALL SELECT amount FROM orders "
         "WHERE customer_id IN (SELECT id FROM customers)) o", False),
    ],
)  # fmt: skip
def test_conditions_on_a_table_that_is_joined(source, passes):
    assert (failures(BUSAN, f"SELECT SUM(o.amount) FROM {source}") == []) is passes


@pytest.mark.parametrize(
    ("expected", "statement", "passes"),
    [
        # The condition decides which orders are summed, or nothing at all.
        (COMPLETED, "SELECT c.region, SUM(o.amount) FROM customers c LEFT JOIN orders o "
         "ON o.customer_id = c.id AND o.status = 'COMPLETED' GROUP BY 1", True),
        (COMPLETED, "SELECT c.region, SUM(o.amount) FROM orders o RIGHT JOIN customers c "
         "ON o.customer_id = c.id AND o.status = 'COMPLETED' GROUP BY 1", True),
        (COMPLETED, "SELECT c.region, SUM(o.amount) FROM orders o FULL JOIN customers c "
         "ON o.customer_id = c.id AND o.status = 'COMPLETED' GROUP BY 1", False),
        (COMPLETED, "SELECT COUNT(*) FROM customers c LEFT JOIN orders o "
         "ON o.customer_id = c.id AND o.status = 'COMPLETED'", False),
        # Through the next join: only items of these orders are summed.
        (COMPLETED, "SELECT c.region, SUM(i.quantity) FROM customers c LEFT JOIN orders o "
         "ON o.customer_id = c.id AND o.status = 'COMPLETED' LEFT JOIN items i "
         "ON i.order_id = o.id GROUP BY 1", True),
        (BUSAN, "SELECT SUM(o.amount) FROM orders o LEFT JOIN customers c "
         "ON c.id = o.customer_id AND c.region = :region", False),
        (BUSAN, "SELECT SUM(o.amount) FROM orders o LEFT JOIN customers c "
         "ON c.id = o.customer_id AND c.region = :region WHERE c.id IS NOT NULL", True),
        (BUSAN, "SELECT SUM(o.amount) FROM orders o LEFT JOIN customers c "
         "ON c.id = o.customer_id AND c.region = :region WHERE c.active", True),
        (BUSAN, "SELECT SUM(o.amount) FROM orders o LEFT JOIN customers c "
         "ON c.id = o.customer_id AND c.region = :region "
         "WHERE c.active IS DISTINCT FROM TRUE", False),
        # What the condition says of the side that keeps its rows holds only with a partner.
        (BUSAN, "SELECT c.region, SUM(o.amount) FROM customers c LEFT JOIN orders o "
         "ON o.customer_id = c.id AND c.region = :region GROUP BY 1", False),
        (BUSAN, "SELECT c.region, SUM(o.amount) FROM customers c LEFT JOIN orders o "
         "ON o.customer_id = c.id AND c.region = :region WHERE o.amount > 0 GROUP BY 1", True),
        # The customer needs an order, which must be a completed one.
        (COMPLETED, "SELECT SUM(i.quantity) FROM items i LEFT JOIN orders o ON o.id = i.order_id "
         "AND o.status = 'COMPLETED' LEFT JOIN customers c ON c.id = o.customer_id "
         "WHERE c.region = :region", True),
        (BUSAN, "SELECT SUM(i.quantity) FROM items i JOIN (orders o LEFT JOIN customers c "
         "ON c.id = o.customer_id AND c.region = :region) ON i.order_id = o.id", False),
        # The inner query reads the region, but nothing reads that column.
        (BUSAN, "SELECT SUM(t.amount) FROM (SELECT x.amount, x.region FROM (SELECT o.amount, "
         "c.region FROM orders o LEFT JOIN customers c ON c.id = o.customer_id "
         "AND c.region = :region) x) t", False),
    ],
)  # fmt: skip
def test_conditions_of_an_outer_join(expected, statement, passes):
    assert (failures(expected, statement) == []) is passes


@pytest.mark.parametrize(
    ("condition", "passes"),
    [
        ("status <> 'CANCELLED'", True),
        ("status <> ALL (ARRAY['CANCELLED'])", True),
        ("NOT (status = ANY (ARRAY['CANCELLED']))", True),
        ("status IS DISTINCT FROM 'CANCELLED'", True),
        ("status <> 'CANCELLED' OR status IS NULL", True),
        ("status IS NULL OR NOT status IN ('CANCELLED')", True),
        ("status <> 'CANCELLED' AND status IS NOT NULL", True),
        ("status <> 'CANCELLED' AND amount > 5", True),
        ("status <> 'CANCELLED' AND status IS NULL", False),
        ("status <> 'CANCELLED' AND status = ANY (ARRAY['COMPLETED'])", False),
        ("status <> 'CANCELLED' AND status LIKE 'COMP%'", False),
        ("status <> 'CANCELLED' AND status ~ 'COMP'", False),
        ("status <> 'CANCELLED' AND upper(status) = 'COMPLETED'", False),
        ("status <> 'CANCELLED' AND status > 'B'", False),
        ("status <> 'CANCELLED' AND (status = 'COMPLETED' OR status = 'PENDING')", False),
        ("status <> 'CANCELLED' AND CASE WHEN status = 'PENDING' THEN false ELSE true END", False),
        ("status <> 'CANCELLED' AND id IN (SELECT id FROM orders WHERE status = 'PENDING')", False),
        ("status <> 'CANCELLED' AND id NOT IN (SELECT id FROM orders WHERE status <> 'CANCELLED')",
         False),
        ("status <> 'CANCELLED' AND NOT EXISTS (SELECT 1 FROM orders x WHERE x.id = orders.id "
         "AND x.status IS NOT NULL)", False),
        ("status <> 'CANCELLED' GROUP BY customer_id HAVING COUNT(status) > 1", True),
        ("status <> 'CANCELLED' GROUP BY customer_id HAVING MAX(status) = 'PENDING'", False),
        ("status <> 'CANCELLED' GROUP BY customer_id "
         "HAVING COUNT(*) FILTER (WHERE status = 'PENDING') > 1", False),
        ("status <> 'CANCELLED' GROUP BY customer_id "
         "HAVING SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END) > 1", False),
        ("status <> 'CANCELLED' EXCEPT SELECT COUNT(*) FROM orders WHERE status <> 'CANCELLED'",
         False),
    ],
)  # fmt: skip
def test_leaving_out_a_value_keeps_all_others(condition, passes):
    sql = f"SELECT COUNT(*) FROM orders WHERE {condition}"
    assert (failures(NOT_CANCELLED, sql) == []) is passes


def test_leaving_out_two_values_in_either_form():
    refunded = {**NOT_CANCELLED, "value": "REFUNDED"}
    for condition in (
        "status NOT IN ('CANCELLED', 'REFUNDED')",
        "status <> 'CANCELLED' AND status <> 'REFUNDED'",
        "NOT (status = 'CANCELLED' OR status = 'REFUNDED')",
        "status <> ALL (ARRAY['CANCELLED', 'REFUNDED'])",
    ):
        sql = f"SELECT COUNT(*) FROM orders WHERE {condition}"
        assert failures([NOT_CANCELLED, refunded], sql) == []
        assert len(failures(NOT_CANCELLED, sql)) == 1
    either = "SELECT 1 FROM orders WHERE status <> ANY (ARRAY['CANCELLED', 'REFUNDED'])"
    assert len(failures([NOT_CANCELLED, refunded], either)) == 2


def test_leaving_out_the_value_of_a_parameter_keeps_all_others():
    expected = {"field": "customers.region", "op": "!=", "parameter_value": "Busan"}
    sql = "SELECT COUNT(*) FROM customers WHERE region <> :region"
    assert failures(expected, sql) == []
    assert len(failures(expected, f"{sql} AND region <> :other")) == 1


@pytest.mark.parametrize(
    ("condition", "active"),
    [
        ("active", True),
        ("active = TRUE", True),
        ("active IS TRUE", True),
        ("active <> FALSE", True),
        ("NOT active", False),
        ("active = FALSE", False),
        ("active IS FALSE", False),
        ("NOT active = TRUE", False),
        ("active IS NOT TRUE", None),  # keeps customers without a value
        ("active IS DISTINCT FROM TRUE", None),
        ("active IS NOT NULL", None),
    ],
)
def test_booleans_are_read_in_every_form(condition, active):
    sql = f"SELECT COUNT(*) FROM customers WHERE {condition}"
    for value in (True, False):
        expected = {"field": "customers.active", "op": "=", "value": value}
        assert (failures(expected, sql) == []) is (active is value)
    without = {"field": "customers.active", "op": "!=", "value": True}
    keeps_null = condition in {"active IS NOT TRUE", "active IS DISTINCT FROM TRUE"}
    assert (failures(without, sql) == []) is (active is False or keeps_null)


@pytest.mark.parametrize(
    ("condition", "passes"),
    [
        (":region IS NULL OR region = :region", True),
        ("CAST(:region AS text) IS NULL OR region = :region", True),
        ("NOT (:region IS NOT NULL AND region <> :region)", True),
        ("(:none IS NULL OR region = :none) AND region = :region", True),
        ("(:none IS NOT NULL AND active) OR region = :region", True),
        (":none IS NULL OR region = :region", False),
        ("active OR region = :region", False),
    ],
)
def test_a_null_guard_is_open_or_closed(condition, passes):
    assert (failures(BUSAN, f"SELECT id FROM customers WHERE {condition}") == []) is passes


def test_an_open_null_guard_is_no_other_test_of_the_field():
    sql = "SELECT COUNT(*) FROM orders WHERE status <> 'CANCELLED' AND ({} IS NULL OR status = {})"
    assert failures(NOT_CANCELLED, sql.format(":none", ":none")) == []
    assert len(failures(NOT_CANCELLED, sql.format(":other", ":other"))) == 1


def test_columns_that_a_join_makes_equal_meet_the_same_conditions():
    sql = "SELECT SUM(o.amount) FROM orders o {} customers c ON c.id = o.customer_id"
    for field in ("orders.customer_id", "customers.id"):
        expected = {"field": field, "op": "=", "parameter_value": "Busan"}
        for column in ("o.customer_id", "c.id"):
            assert failures(expected, f"{sql.format('JOIN')} WHERE {column} = :region") == []
    left = f"{sql.format('LEFT JOIN')} AND c.id = :region"
    assert len(failures({**expected, "field": "orders.customer_id"}, left)) == 1
    without = {"field": "orders.customer_id", "op": "!=", "parameter_value": "Busan"}
    excluded = f"{sql.format('JOIN')} WHERE c.id <> :region"
    assert failures(without, excluded) == []
    assert len(failures(without, f"{excluded} AND (c.id = 1 OR c.id = 2)")) == 1


def test_a_recursive_query_starts_where_its_condition_is():
    expected = {"field": "customers.id", "op": "=", "parameter_value": "Busan"}
    sql = (
        "WITH RECURSIVE t(id) AS (SELECT id FROM customers{} UNION ALL "
        "SELECT c.id FROM customers c JOIN t ON c.id > t.id) SELECT id FROM t"
    )
    assert failures(expected, sql.format(" WHERE id = :region")) == []
    assert len(failures(expected, sql.format(""))) == 1
    assert analyze(sql.format(""), "postgresql", CONTEXT).resources == {"customers"}


@pytest.mark.parametrize(
    ("expected", "condition", "passes"),
    [
        ({"op": "in", "parameter_value": ["Seoul", "Busan"]}, "= ANY (:regions)", True),
        ({"op": "in", "parameter_value": ["Seoul"]}, "= ANY (:regions)", False),
        ({"op": "=", "parameter_value": "Busan"}, "= ANY (:regions)", False),
        ({"op": "in", "parameter_value": "Busan"}, "= :region", True),
        ({"op": "=", "parameter_value": "Busan"}, "IN (:region)", True),
        ({"op": "=", "parameter_value": "Busan"}, "IN (:region, :other)", False),
        ({"op": "in", "parameter_value": "Busan"}, "IN (:region, :other)", False),
        ({"op": ["=", "in"], "value": "Busan"}, "IN ('Busan', 'Busan')", True),
        ({"op": ["=", "in"], "value": "Busan"}, "IN ('Busan', 'Seoul')", False),
        ({"op": ["=", "in"], "value": "Busan"}, "IN ('Busan', :other)", False),
        ({"op": "=", "parameter": True}, "= :other", True),
        ({"op": "=", "parameter": True}, "= 'Busan'", False),
        # Without a target, any other side will do.
        ({"op": ">="}, ">= upper(:region)", True),
        ({"op": ">="}, "BETWEEN :region AND :other", True),
        ({"op": ">="}, "BETWEEN SYMMETRIC :region AND :other", False),
        ({"op": ">="}, "< :region", False),
        ({"op": "<"}, "NOT BETWEEN :region AND :other", False),
        # A number out of the range of Decimal is compared as it is written.
        ({"op": "=", "value": "Busan"}, "= 1e999999999999999999999", False),
    ],
)
def test_the_other_side_of_a_comparison(expected, condition, passes):
    sql = f"SELECT id FROM customers WHERE region {condition}"
    assert (failures({"field": "customers.region", **expected}, sql) == []) is passes


def test_a_conversion_to_a_date_is_a_test_of_the_field():
    day = {"field": "orders.ordered_at", "op": "=", "value": "2026-10-01"}
    for condition in ("date(ordered_at)", "ordered_at::date", "CAST(ordered_at AS date)"):
        assert failures(day, f"SELECT id FROM orders WHERE {condition} = '2026-10-01'") == []


@pytest.mark.parametrize(
    "condition",
    [
        "o.customer_id IN (SELECT id FROM customers)",
        "o.customer_id NOT IN (SELECT id FROM customers)",
        "o.customer_id = ANY (SELECT c.id FROM customers c)",
        "EXISTS (SELECT 1 FROM customers c WHERE c.id = o.customer_id)",
        "NOT EXISTS (SELECT 1 FROM customers c WHERE o.customer_id = c.id)",
    ],
)
def test_a_semijoin_joins_two_fields(condition):
    facts = analyze(f"SELECT 1 FROM orders o WHERE {condition}", "postgresql", CONTEXT)
    assert facts.joins == {frozenset({"orders.customer_id", "customers.id"})}


def test_the_values_of_a_step_decide_its_null_guards():
    any_region = OperationExpectations(constraints=[{**BUSAN, "parameter_value": None}])
    for expected, value, passes in (
        (OperationExpectations(constraints=[BUSAN]), "Busan", True),
        (OperationExpectations(constraints=[BUSAN]), "Seoul", False),
        (any_region, "Seoul", True),
        (any_region, None, False),
    ):
        operation = SqlOperation(
            dialect="postgresql",
            statement="SELECT id FROM customers WHERE :r IS NULL OR region = :r",
            parameters={"r": value},
            parameter_types={"r": "string"},
        )
        found = score_operation(expected, operation, CONTEXT, "UTC", source="tool", tool="t")
        assert (found == []) is passes


def test_a_failure_says_what_is_missing():
    assert failures(COMPLETED, "SELECT SUM(amount) FROM orders") == [
        "no condition orders.status = 'COMPLETED'"
    ]
    both = "SELECT (SELECT SUM(amount) FROM orders WHERE status = 'COMPLETED'), {} FROM orders"
    assert failures(COMPLETED, both.format("SUM(amount)")) == [
        "not every part of the answer has the condition orders.status = 'COMPLETED'"
    ]
    more = "SELECT 1 FROM orders WHERE status <> 'CANCELLED' AND status {}"
    without = "orders.status != or not in 'CANCELLED' is not the only test: "
    for test, shown in {
        "= 'PENDING'": "orders.status = 'PENDING'",
        "IN ('PENDING', :region)": "orders.status in 'PENDING', :region",
        "> 5": "orders.status > 5",
        "= lower(:region)": "orders.status = an expression",
        "IS NULL": "orders.status is null",
        "LIKE 'P%'": "orders.status is used in another condition",
    }.items():
        assert failures(NOT_CANCELLED, more.format(test)) == [without + shown]


REUSED = ", ".join(
    ["q0 AS (SELECT * FROM orders)"]
    + [f"q{n} AS (SELECT a.* FROM q{n - 1} a JOIN q{n - 1} b USING (id))" for n in range(1, 30)]
)
TWO_PARTS = "(SELECT id FROM orders UNION ALL SELECT id FROM orders)"


@pytest.mark.parametrize(
    "statement",
    [
        f"WITH {REUSED} SELECT id FROM q29",  # each step reads the one before twice
        f"SELECT 1 FROM {', '.join(f'{TWO_PARTS} t{n}' for n in range(12))}",  # 4,096 parts
    ],
)
def test_a_statement_that_asks_for_too_much_is_refused_quickly(statement):
    start = time.perf_counter()
    with pytest.raises(AnalysisError, match="complexity"):
        analyze(statement, "postgresql", CONTEXT)
    assert time.perf_counter() - start < 5
