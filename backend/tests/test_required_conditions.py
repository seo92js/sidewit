"""Rule conditions that always apply (SPEC §7.3): every SELECT that reads the resource has them."""

import copy
import json
from datetime import datetime

import pytest
from pydantic import ValidationError

from sidewit.domain.context import ContextDefinition, definition_issues, registered_constants
from sidewit.domain.metric import MetricBinding
from sidewit.generation.metric_plan import metric_prompt
from sidewit.generation.prompt import render_context, render_metrics
from sidewit.validation.metric_contract import binding_issues, metric_template
from sidewit.validation.sql_validator import (
    CONTRACT_POLICY,
    validate_sql_operation,
)
from tests.test_generate_api import REFERENCE_TIME, ok
from tests.test_generate_api import fake as fake
from tests.tool_urls import tool_path

RESOURCES = [
    {
        "name": "orders",
        "fields": [
            {"name": "id", "type": "bigint", "primary_key": True},
            {"name": "customer_id", "type": "bigint"},
            {"name": "status", "type": "text"},
            {"name": "code", "type": "char(4)"},
            {"name": "ref", "type": "uuid"},
            {"name": "amount", "type": "numeric"},
            {"name": "is_test", "type": "boolean"},
            {"name": "is_gift", "type": "boolean"},
            {"name": "paid_at", "type": "timestamptz"},
            {"name": "deleted_at", "type": "timestamptz"},
        ],
    },
    {
        "name": "customers",
        "fields": [
            {"name": "id", "type": "bigint", "primary_key": True},
            {"name": "status", "type": "text"},
        ],
    },
]
NOT_CANCELLED = ("orders.status", "!=", "CANCELLED")
UUID = "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"


def definition(*conditions, always=True, metrics=()):
    rules = [
        {
            "id": f"r{i}",
            "text": "업무 규칙",
            "condition": {"field": field, "op": op, "value": value},
            "always": always,
        }
        for i, (field, op, value) in enumerate(conditions)
    ]
    return {
        "resources": RESOURCES,
        "relations": [{"from": "orders.customer_id", "to": "customers.id"}],
        "rules": rules,
        "metrics": list(metrics),
    }


def found(sql, *conditions, parameters=None, values=None):
    """What each error says of its condition: "missing" or "conflict"."""
    context = ContextDefinition.model_validate(definition(*(conditions or [NOT_CANCELLED])))
    assert definition_issues(context) == []
    types = parameters or {}
    # The other policies add checks of their own; this one is part of them all.
    result = validate_sql_operation(sql, "postgresql", context, types, values, CONTRACT_POLICY)
    assert "required_conditions" in result.checks
    assert all(e.code.startswith("required_condition_") for e in result.errors), result.errors
    return [e.code.removeprefix("required_condition_") for e in result.errors]


def where(condition):
    return f"SELECT COUNT(*) FROM orders o WHERE {condition}"


# what proves the condition ----------------------------------------------------------------


@pytest.mark.parametrize(
    "condition",
    [
        "o.status <> 'CANCELLED'",
        "status != 'CANCELLED' AND o.amount > 1",
        "'CANCELLED' <> o.status",
        "o.status::text <> 'CANCELLED'",
        "o.status IS DISTINCT FROM 'CANCELLED'",
        "(o.status <> 'CANCELLED' OR o.status IS NULL)",
        "NOT o.status = 'CANCELLED'",
        "NOT (o.status = 'CANCELLED' OR o.amount > 5)",
        "o.status NOT IN ('CANCELLED', 'REFUNDED')",
        "o.status <> ALL(ARRAY['REFUNDED', 'CANCELLED'])",
        # As pg_dump writes NOT IN on a varchar column.
        "((o.status)::text <> ALL ((ARRAY['CANCELLED'::character varying])::text[]))",
        "NOT (o.status = ANY(ARRAY['CANCELLED', 'REFUNDED']))",
        # Other values leave the excluded one out too.
        "o.status = 'PAID'",
        "o.status IN ('PAID', 'DONE')",
        "o.status = ANY(ARRAY['PAID', 'DONE'])",
        "(o.status = 'PAID' OR o.status = 'DONE')",
        "o.status = (SELECT 'PAID')",
    ],
)
def test_the_condition_in_any_form_is_enough(condition):
    assert found(where(condition)) == []


@pytest.mark.parametrize(
    "condition",
    [
        "o.amount > 1",
        "o.status <> 'cancelled'",
        "o.status IS NOT NULL",
        "o.status LIKE 'P%'",
        "o.status > 'CANCELLED'",
        "lower(o.status) <> 'cancelled'",
        "(o.status <> 'CANCELLED' OR o.amount > 5)",
        "NOT (o.status = 'CANCELLED' AND o.amount > 5)",
        "o.status IN ('PAID', 'CANCELLED')",
        "o.status = ANY(ARRAY['PAID', 'CANCELLED'])",
        "o.status = ANY('{PAID}')",
        "'PAID' IN (o.status, o.code)",
        "(o.status, o.amount) <> ('CANCELLED', 1)",
        "CASE o.status WHEN 'PAID' THEN TRUE ELSE TRUE END",
        # True of every row when the list is empty, and for one of two values.
        "o.status <> ANY(ARRAY['CANCELLED', 'REFUNDED'])",
        "o.status <> ALL(ARRAY[]::text[])",
        "o.status <> ALL(ARRAY['CANCELLED']::varchar(3)[])",
        "o.status <> ALL(ARRAY(SELECT 'CANCELLED' WHERE FALSE))",
        "o.status NOT IN (SELECT 'CANCELLED' WHERE FALSE)",
    ],
)
def test_anything_weaker_is_reported(condition):
    assert found(where(condition)) == ["missing"]


def test_a_callers_value_proves_nothing():
    text, array = {"parameters": {"s": "string"}}, {"parameters": {"s": "string[]"}}
    assert found(where("o.status = :s"), **text) == ["missing"]
    assert found(where("o.status = :s"), **text, values={"s": "PAID"}) == ["missing"]
    assert found(where("o.status <> :s"), **text, values={"s": "CANCELLED"}) == ["missing"]
    assert found(where("o.status <> ALL(:s)"), **array) == ["missing"]
    assert found(where("o.status = ANY(:s)"), **array, values={"s": ["PAID"]}) == ["missing"]
    assert found(where("o.status = :s AND o.status <> 'CANCELLED'"), **text) == []


@pytest.mark.parametrize(
    ("rule", "expected"),
    [
        (
            ("orders.is_test", "=", False),
            {
                "NOT o.is_test": [],
                "o.is_test = FALSE": [],
                "o.is_test = 'f'": [],
                "o.is_test <> TRUE": [],
                "o.is_test IS FALSE": [],
                "NOT (o.is_test OR o.amount > 1)": [],
                "NOT (o.is_test AND o.amount > 1)": ["missing"],
                "NOT o.is_gift": ["missing"],
                "o.is_gift IS FALSE": ["missing"],
                "o.is_test IS NOT TRUE": ["missing"],
                "o.is_test IS DISTINCT FROM TRUE": ["missing"],
                "o.is_test": ["conflict"],
                "o.is_test IS NOT FALSE": ["conflict"],
                "o.is_test IS NULL": ["conflict"],
            },
        ),
        (
            ("orders.is_test", "!=", True),
            {
                "NOT o.is_test": [],
                "o.is_test = FALSE": [],
                "o.is_test IS NOT TRUE": [],
                "o.is_test IS NULL": [],
                "o.is_test IS NOT FALSE": ["missing"],
                "o.is_test": ["conflict"],
                "o.is_test IS TRUE": ["conflict"],
            },
        ),
        (
            ("orders.deleted_at", "=", None),
            {
                "o.deleted_at IS NULL": [],
                "NOT (o.deleted_at IS NOT NULL)": [],
                "o.paid_at IS NULL": ["missing"],
                "o.deleted_at IS NOT NULL": ["conflict"],
                "o.deleted_at > '2026-01-01T00:00:00Z'": ["conflict"],
            },
        ),
        (
            ("orders.paid_at", "!=", None),
            {
                "o.paid_at IS NOT NULL": [],
                "o.paid_at >= :a AND o.paid_at < :a": [],
                "o.paid_at BETWEEN :a AND :a": [],
                "o.paid_at IS DISTINCT FROM :a": ["missing"],
                "o.paid_at <> ALL(ARRAY[]::timestamptz[])": ["missing"],
                "o.paid_at IS NULL": ["conflict"],
            },
        ),
        (
            ("orders.amount", ">", 0),
            {
                "o.amount > 0": [],
                "0 < o.amount": [],
                "NOT o.amount <= 0": [],
                "o.amount IN (1, 2.5)": [],
                "o.amount > -1": ["missing"],
                "o.amount >= 0": ["missing"],
                "o.amount IS NULL": ["missing"],
                "o.amount IN (1, -2)": ["missing"],
                "o.amount = 0": ["conflict"],
            },
        ),
        (
            ("orders.amount", ">=", 9),
            {
                "o.amount BETWEEN 9 AND 10": [],
                "o.amount = 9": [],
                "o.amount BETWEEN 1 AND 9": ["missing"],
                "o.amount BETWEEN SYMMETRIC 9 AND 1": ["missing"],
                "o.amount NOT BETWEEN 1 AND 9": ["missing"],
            },
        ),
        # PostgreSQL ignores the trailing spaces of char(n), reads a uuid in several spellings,
        # and only it knows the order of text and which of two texts is the later time.
        (
            ("orders.code", "!=", "AB"),
            {"o.code = 'CD'": [], "o.code = 'AB  '": ["missing"], "o.code = 'AB'": ["conflict"]},
        ),
        (
            ("orders.ref", "!=", UUID),
            {f"o.ref <> '{UUID}'": [], f"o.ref = '{UUID.upper()}'": ["missing"]},
        ),
        (
            ("orders.paid_at", ">=", "2026-01-01T00:00:00Z"),
            {
                "o.paid_at >= '2026-01-01T00:00:00Z'": [],
                "o.paid_at = '2027-01-01T00:00:00Z'": ["missing"],
            },
        ),
        (
            ("orders.status", ">", "A"),
            {"o.status > 'A'": [], "o.status = 'B'": ["missing"], "o.status = 'A'": ["conflict"]},
        ),
    ],
    ids=lambda case: " ".join(map(str, case)) if isinstance(case, tuple) else "",
)
def test_conditions_of_other_kinds(rule, expected):
    parameters = {sql: {"a": "date-time"} if ":a" in sql else {} for sql in expected}
    checked = {sql: found(where(sql), rule, parameters=parameters[sql]) for sql in expected}
    assert checked == expected


# where it has to be -----------------------------------------------------------------------

ON = "o.customer_id = c.id AND o.status <> 'CANCELLED'"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM customers",
        f"SELECT c.id FROM customers c JOIN orders o ON {ON}",
        f"SELECT c.id, SUM(o.amount) FROM customers c LEFT JOIN orders o ON {ON} GROUP BY c.id",
        f"SELECT c.id FROM orders o RIGHT JOIN customers c ON {ON}",
        "SELECT c.id FROM customers c, orders o WHERE o.status <> 'CANCELLED'",
        "SELECT c.id FROM customers c LEFT JOIN (orders o JOIN orders p ON p.id = o.id "
        "AND p.status <> 'CANCELLED' AND o.status <> 'CANCELLED') ON o.customer_id = c.id",
        "WITH v AS (SELECT * FROM orders WHERE status <> 'CANCELLED') SELECT COUNT(*) FROM v",
        "WITH orders AS (SELECT * FROM orders WHERE status <> 'CANCELLED') SELECT id FROM orders",
        f"SELECT c.id, x.n FROM customers c CROSS JOIN LATERAL "
        f"(SELECT COUNT(*) AS n FROM orders o WHERE {ON}) x",
        # Not true for the NULLs of a customer without orders either: the same as an inner join.
        "SELECT c.id FROM customers c LEFT JOIN orders o ON o.customer_id = c.id "
        "WHERE o.status <> 'CANCELLED'",
        f"SELECT o.id FROM customers c FULL JOIN orders o ON o.id = c.id WHERE {ON}",
        "SELECT x.s FROM orders AS x(i, c, s) WHERE x.s <> 'CANCELLED'",
        "SELECT o.id FROM orders o CROSS JOIN (SELECT 'CANCELLED' AS s) p WHERE o.status <> p.s",
    ],
)
def test_the_select_that_reads_the_table_has_the_condition(sql):
    assert found(sql) == []


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM orders",
        "SELECT COUNT(*) FILTER (WHERE status <> 'CANCELLED') FROM orders",
        "SELECT status FROM orders GROUP BY status HAVING status <> 'CANCELLED'",
        # The ON of an outer join keeps the rows of its other side.
        f"SELECT o.id FROM orders o LEFT JOIN customers c ON {ON}",
        f"SELECT o.id FROM customers c RIGHT JOIN orders o ON {ON}",
        f"SELECT o.id FROM customers c FULL JOIN orders o ON {ON}",
        # Loses the customers whose orders are all cancelled, but not those without orders.
        "SELECT c.id FROM customers c LEFT JOIN orders o ON o.customer_id = c.id "
        "WHERE o.status <> 'CANCELLED' OR o.status IS NULL",
        "SELECT c.id FROM customers c LEFT JOIN orders o ON o.customer_id = c.id "
        "JOIN customers d ON o.status IS DISTINCT FROM 'CANCELLED'",
        # Another table, or another read of the same one.
        "SELECT o.id FROM customers c JOIN orders o ON c.status <> 'CANCELLED'",
        "SELECT a.id FROM orders a JOIN orders b ON a.id = b.id WHERE a.status <> 'CANCELLED'",
        "SELECT id FROM orders WHERE status <> 'CANCELLED' UNION SELECT id FROM orders",
        "SELECT o.id FROM orders o WHERE EXISTS "
        "(SELECT 1 FROM customers c WHERE o.status <> 'CANCELLED')",
        "SELECT c.id FROM customers c WHERE NOT EXISTS "
        "(SELECT 1 FROM orders o WHERE o.customer_id = c.id)",
        "SELECT (SELECT MAX(amount) FROM orders) FROM customers",
        # Too late: the inner query has already ranked the rows.
        "WITH v AS (SELECT * FROM orders) SELECT COUNT(*) FROM v WHERE status <> 'CANCELLED'",
        # Each row of `p` is another value, or another list of values.
        "SELECT o.id FROM orders o CROSS JOIN (SELECT 'CANCELLED' AS s UNION SELECT 'X') p "
        "WHERE o.status <> p.s",
        "SELECT o.id FROM orders o CROSS JOIN (SELECT ARRAY['CANCELLED'] AS s "
        "UNION SELECT ARRAY['X']) p WHERE o.status <> ALL(p.s)",
    ],
)
def test_a_condition_elsewhere_does_not_count(sql):
    assert found(sql) == ["missing"]


def test_a_null_condition_on_a_table_that_an_outer_join_adds_belongs_in_its_on():
    kept = ("orders.deleted_at", "=", None)
    join = "SELECT c.id FROM customers c {} JOIN (orders o JOIN orders p ON p.id = o.id{}) ON {}"
    both = " AND o.deleted_at IS NULL AND p.deleted_at IS NULL"
    assert found(join.format("LEFT", "", "o.customer_id = c.id" + both), kept) == []
    assert found(join.format("LEFT", both, "o.customer_id = c.id"), kept) == []
    assert found(join.format("", "", "TRUE") + " WHERE TRUE" + both, kept) == []
    late = join.format("LEFT", "", "TRUE") + " WHERE TRUE" + both
    assert found(late, kept) == ["missing"] * 2

    # Any outer join on the way counts, and no other.
    on, where_ = "ON o.customer_id = c.id", "WHERE o.deleted_at IS NULL"
    full = f"SELECT c.id FROM customers c FULL JOIN orders o {on} {where_}"
    then = f"SELECT c.id FROM customers c LEFT JOIN orders o {on} JOIN customers d ON TRUE {where_}"
    assert found(full, kept) == found(then, kept) == ["missing"]
    beside = f"SELECT o.id FROM orders o, customers c LEFT JOIN customers d ON TRUE {where_}"
    after = f"SELECT o.id FROM orders o LEFT JOIN customers c {on} {where_}"
    assert found(beside, kept) == found(after, kept) == []

    context = ContextDefinition.model_validate(definition(kept))
    result = validate_sql_operation(late, "postgresql", context, {})
    assert "to the ON of the outer join that adds o" in result.errors[0].message
    result = validate_sql_operation("SELECT id FROM orders", "postgresql", context, {})
    assert "to the WHERE of that SELECT" in result.errors[0].message


def test_each_condition_and_each_read_is_reported_with_the_sql_to_add():
    context = ContextDefinition.model_validate(
        definition(NOT_CANCELLED, ("Orders.Deleted_At", "=", None))
    )
    sql = (
        'SELECT a.id FROM orders a JOIN orders "B" ON a.id = "B".id WHERE a.status <> \'CANCELLED\''
    )
    result = validate_sql_operation(sql, "postgresql", context, {})
    needed = [e.message.split("`")[1] for e in result.errors]
    assert sorted(needed) == [
        '"B".deleted_at IS NULL',
        "\"B\".status != 'CANCELLED'",
        "a.deleted_at IS NULL",
    ]
    assert "(rule r0)" in result.errors[0].message + result.errors[1].message


@pytest.mark.parametrize(
    ("condition", "sql"),
    [
        (NOT_CANCELLED, "o.status = TRUE"),
        (NOT_CANCELLED, "o.status = '5'::int"),
        (("orders.amount", "!=", 5), "o.amount = TRUE"),
    ],
)
def test_a_value_of_another_type_proves_nothing(condition, sql):
    assert found(where(sql), condition) == ["missing"]


def test_sql_for_the_excluded_rows_only_is_a_conflict():
    both = "o.status = 'CANCELLED' AND o.status <> 'CANCELLED'"
    assert found(where(both)) == found(where("o.status = 'CANCELLED'")) == ["conflict"]
    assert found(where("NOT (o.status <> 'CANCELLED')")) == ["conflict"]
    # A value given for this one operation counts here, though it proves nothing about others.
    given = where("o.status = :s AND o.status <> 'CANCELLED'")
    text = {"s": "string"}
    assert found(given, parameters=text, values={"s": "CANCELLED"}) == ["conflict"]
    assert found(given, parameters=text, values={"s": "PAID"}) == []
    # An array is no value of the field: the 5 in it is the required one.
    listed, array = where("o.amount = ANY(:s)"), {"s": "number[]"}
    five = ("orders.amount", "=", 5)
    assert found(listed, five, parameters=array, values={"s": [5]}) == ["missing"]
    # The NULLs of an outer join are not rows of the table: customers without orders.
    anti = "SELECT c.id FROM customers c LEFT JOIN orders o ON o.id = c.id AND {} WHERE {}"
    paid = ("orders.paid_at", "!=", None)
    assert found(anti.format("o.paid_at IS NOT NULL", "o.paid_at IS NULL"), paid) == []


def test_a_rule_that_is_not_always_applied_is_not_required():
    context = ContextDefinition.model_validate(definition(NOT_CANCELLED, always=False))
    result = validate_sql_operation("SELECT COUNT(*) FROM orders", "postgresql", context, {})
    assert result.valid and "required_conditions" not in result.checks


# the Context ------------------------------------------------------------------------------


def issues(data):
    return [(i.code, i.ref) for i in definition_issues(ContextDefinition.model_validate(data))]


def test_an_always_rule_needs_a_condition_and_null_needs_equality():
    data = definition()
    data["rules"] = [{"id": "r", "text": "규칙", "always": True}]
    assert issues(data) == [("invalid_rule_condition", "rules.r.condition")]
    assert issues(definition(("orders.amount", ">", None))) == [
        ("invalid_rule_condition", "rules.r0.condition")
    ]
    with pytest.raises(ValidationError):  # null is written, never assumed
        data["rules"] = [{"id": "r", "text": "규칙", "condition": {"field": "orders.id"}}]
        ContextDefinition.model_validate(data)


def metric(**changes):
    return {
        "id": "order_count",
        "description": "주문 수",
        "resource": "orders",
        "aggregate": {"kind": "row_count"},
    } | changes


def test_metrics_apply_the_conditions_of_every_resource_they_read():
    joined = metric(joins=[{"from": "orders.customer_id", "to": "customers.id"}])
    rules = [
        ("orders.deleted_at", "=", None),
        ("orders.paid_at", "!=", None),
        ("customers.status", "!=", "TEST"),
    ]
    context = ContextDefinition.model_validate(definition(*rules, metrics=[joined]))
    sql, types = metric_template(context, context.metrics[0], None, "postgresql")
    result = validate_sql_operation(sql, "postgresql", context, types, {}, CONTRACT_POLICY)
    assert result.valid, result.errors
    binding = MetricBinding(metric_id="order_count")
    assert binding_issues(context, binding, sql, types, "postgresql") == []
    # The model is shown the metric as it is compiled.
    shown = (
        "orders.deleted_at IS NULL AND orders.paid_at IS NOT NULL AND customers.status != 'TEST'"
    )
    assert f"fixed filters: {shown}" in render_metrics(context)

    prompt = metric_prompt(context, "UTC", datetime.fromisoformat(REFERENCE_TIME), None, None)
    always = {"field": "orders.deleted_at", "op": "=", "value": None}
    assert '"fixed_filters": [' + json.dumps(always) in prompt

    optional = ContextDefinition.model_validate(definition(*rules, always=False, metrics=[joined]))
    assert "WHERE" not in metric_template(optional, optional.metrics[0], None, "postgresql")[0]
    alone = ContextDefinition.model_validate(definition(*rules, metrics=[metric()]))
    assert "customers" not in metric_template(alone, alone.metrics[0], None, "postgresql")[0]
    assert "TEST" not in render_metrics(alone)


def test_a_condition_that_is_already_a_fixed_filter_is_not_repeated():
    fixed = {"field": "orders.status", "op": "!=", "value": "CANCELLED"}
    context = ContextDefinition.model_validate(
        definition(NOT_CANCELLED, metrics=[metric(fixed_filters=[fixed])])
    )
    sql, _ = metric_template(context, context.metrics[0], None, "postgresql")
    assert sql.count("CANCELLED") == 1


@pytest.mark.parametrize(
    ("rule", "fixed", "empty"),
    [
        (NOT_CANCELLED, ("=", "CANCELLED"), True),
        (NOT_CANCELLED, ("=", "PAID"), False),
        (NOT_CANCELLED, ("!=", "CANCELLED"), False),
        (("orders.status", "!=", None), ("=", None), True),
        (("orders.status", "=", None), ("=", "PAID"), True),
        (("orders.status", "=", "PAID"), ("=", None), True),
        (("orders.status", ">", "PAID"), ("=", "DONE"), False),  # order of text: unknown
    ],
)
def test_a_metric_of_excluded_rows_only_is_rejected(rule, fixed, empty):
    op, value = fixed
    filters = [{"field": "orders.status", "op": op, "value": value}]
    metrics = [metric(fixed_filters=filters)]
    expected = [("invalid_metric_contract", "order_count.fixed_filters[0]")] * empty
    assert issues(definition(rule, metrics=metrics)) == expected
    assert issues(definition(rule, always=False, metrics=metrics)) == []


def test_a_fixed_filter_on_another_field_is_not_compared_with_the_rule():
    metrics = [metric(fixed_filters=[{"field": "orders.code", "op": "=", "value": "AB"}])]
    assert issues(definition(("orders.status", "=", "PAID"), metrics=metrics)) == []


def test_null_is_not_a_constant_that_a_parameter_could_replace():
    context = ContextDefinition.model_validate(
        definition(NOT_CANCELLED, ("orders.deleted_at", "=", None))
    )
    assert [c.field for c in registered_constants(context)] == ["orders.status"]


# generation -------------------------------------------------------------------------------


def test_the_prompt_says_where_the_condition_belongs():
    context = ContextDefinition.model_validate(definition(("orders.deleted_at", "=", None)))
    [line] = [x for x in render_context(context).splitlines() if x.startswith("- [r0]")]
    assert "(fixed: orders.deleted_at IS NULL; " in line
    assert "every SELECT that reads orders" in line


def test_prompts_without_such_rules_are_unchanged():
    data = definition(NOT_CANCELLED, always=False, metrics=[metric()])
    data["rules"].append({"id": "prose", "text": "설명만 있는 규칙"})
    context = ContextDefinition.model_validate(data)
    line = "- [r0] 업무 규칙 (fixed: orders.status != 'CANCELLED'; always a SQL literal, "
    assert line + "never an input)\n- [prose] 설명만 있는 규칙" in render_context(context)
    prompt = metric_prompt(context, "UTC", datetime.fromisoformat(REFERENCE_TIME), None, None)
    condition = {"field": "orders.status", "op": "!=", "value": "CANCELLED"}
    rules = [
        {"id": "r0", "text": "업무 규칙", "condition": condition},
        {"id": "prose", "text": "설명만 있는 규칙"},
    ]
    assert '"rules": ' + json.dumps(rules, ensure_ascii=False) in prompt


async def save(client, data, context=None):
    body = {
        "name": "shop",
        "dialect": "postgresql",
        "timezone": "Asia/Seoul",
        "allow_generated_sql": True,
        "definition": data,
    }
    if context is None:
        res = await client.post("/api/v1/contexts", json=body)
    else:
        body["expected_version"] = context["version"]
        res = await client.put(f"/api/v1/contexts/{context['id']}", json=body)
    assert res.status_code in (200, 201), res.text
    return res.json()


async def test_generated_sql_without_the_condition_is_repaired(client, fake):
    context = await save(client, definition(NOT_CANCELLED))
    provider = fake(
        ok("SELECT COUNT(*) FROM orders", [], suggestion=False),
        ok(where("o.status != 'CANCELLED'"), [], suggestion=False),
    )
    question = {
        "context_id": context["id"],
        "question": "주문 수",
        "reference_time": REFERENCE_TIME,
    }
    res = await client.post("/api/v1/generate", json=question)
    assert res.status_code == 200, res.text
    assert "CANCELLED" in res.json()["operations"][0]["operation"]["statement"]
    repair = provider.calls[1][1][-1].content
    assert "[required_condition_missing]" in repair and "`orders.status != 'CANCELLED'`" in repair


async def test_saved_tools_need_a_condition_that_is_added_later(client):
    context = await save(client, definition())
    tool = {
        "context_id": context["id"],
        "name": "count_orders",
        "description": "주문 수",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        "operation": {"type": "sql", "statement": "SELECT COUNT(*) FROM orders"},
    }
    assert (await client.post("/api/v1/tools", json=tool)).status_code == 201

    updated = await save(client, copy.deepcopy(definition(NOT_CANCELLED)), context)
    [invalid] = updated["revalidation"]["invalid"]
    assert invalid["name"] == "count_orders"
    assert [e["code"] for e in invalid["errors"]] == ["required_condition_missing"]
    invoked = await client.post(tool_path("count_orders", "/invoke"), json={"arguments": {}})
    assert invoked.status_code == 409

    again = await client.post("/api/v1/tools", json=tool | {"name": "count_again"})
    assert again.status_code == 422 and "required_condition_missing" in again.text
