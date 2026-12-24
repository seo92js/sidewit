"""Differential test of `constraints` scoring: if the evaluator says that a condition holds, every
row PostgreSQL returns must meet it. All random queries return orders, found through joins, outer
joins, semijoins, UNION, EXCEPT, CTEs and conditions in many forms."""

import re
from collections import Counter
from random import Random
from zoneinfo import ZoneInfo

import pytest

from sidewit.domain.context import ContextDefinition
from sidewit.eval.analysis import SqlFacts, analyze
from sidewit.eval.cases import ConstraintExpectation
from sidewit.eval.scoring import _constraint_failures

TABLES = {
    "customers": {"id": "bigint", "region": "text"},
    "orders": {"id": "bigint", "customer_id": "bigint", "status": "text", "paid": "boolean"},
}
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
            for table, fields in TABLES.items()
        ]
    }
)
# Every combination of status, paid and region, with NULL. Every order has a customer.
DATA = """
    INSERT INTO customers SELECT i, (ARRAY['x', 'y', NULL])[1 + i % 3] FROM generate_series(1, 9) i;
    INSERT INTO orders SELECT i, 1 + (i * 5) % 9, (ARRAY['A', 'B', 'C', NULL])[1 + (i / 3) % 4],
        (ARRAY[true, false, NULL])[1 + (i / 12) % 3] FROM generate_series(1, 72) i;
"""
EXPECTATIONS = {
    "status": ({"field": "orders.status", "op": ["=", "in"], "value": "A"}, lambda r: r[1] == "A"),
    "other": ({"field": "orders.status", "op": ["!=", "not in"], "value": "A"},
              lambda r: r[1] != "A"),
    "paid": ({"field": "orders.paid", "op": "=", "value": True}, lambda r: r[2] is True),
    "customer": ({"field": "orders.customer_id", "op": "=", "value": 5}, lambda r: r[3] == 5),
    "region": ({"field": "customers.region", "op": "=", "value": "x"}, lambda r: r[4] == "x"),
    "id": ({"field": "customers.id", "op": "=", "value": 5}, lambda r: r[3] == 5),
}  # fmt: skip

STATUS = """
    {0}.status = 'A' | {0}.status = 'A' | {0}.status = 'A' | 'A' = {0}.status | {0}.status <> 'A'
    {0}.status <> 'A' | {0}.status IN ('A') | {0}.status IN ('A', 'B') | {0}.status NOT IN ('A')
    {0}.status NOT IN ('A', 'B') | {0}.status = ANY (ARRAY['A']) | {0}.status IS NOT NULL
    {0}.status = ANY (ARRAY['A', 'B']) | {0}.status <> ALL (ARRAY['A']) | {0}.status IS NULL
    {0}.status = ALL (ARRAY['A', 'B']) | {0}.status <> ANY (ARRAY['A', 'B'])
    {0}.status IS DISTINCT FROM 'A' | {0}.status IS NOT DISTINCT FROM 'A' | {0}.status > 'A'
    {0}.status BETWEEN 'A' AND 'A' | {0}.status NOT BETWEEN 'A' AND 'A' | {0}.status LIKE 'B'
    CASE WHEN {0}.status = 'A' THEN true ELSE false END | upper({0}.status) = 'B'
"""
ORDER = """
    {0}.paid | NOT {0}.paid | {0}.paid = true | {0}.paid IS TRUE | {0}.paid IS NOT TRUE
    {0}.paid <> true | {0}.paid IS NOT FALSE | {0}.paid IS FALSE | TRUE | FALSE
    {0}.customer_id = 5 | {0}.customer_id = 5 | {0}.customer_id <> 5 | {0}.customer_id IN (4, 5)
"""
CUSTOMER = """
    {0}.region = 'x' | {0}.region = 'x' | {0}.region = 'x' | {0}.region <> 'x' | {0}.region IS NULL
    {0}.region IN ('x', 'y') | NOT {0}.region = 'x' | {0}.id = 5 | {0}.id = 5 | {0}.id = 5
    {0}.id <> 5 | {0}.id IS NULL | {0}.id IS NOT NULL | TRUE
"""
# The partner (`{1}`) of an order: another read of the same order, or its customer.
PARTNERS = """
    {0}.id IN (SELECT {1}.id FROM orders {1} WHERE {2}) | {0}.id NOT IN (SELECT {1}.id FROM orders {1} WHERE {2})
    {0}.id = ANY (SELECT {1}.id FROM orders {1} WHERE {2}) | {0}.id <> ALL (SELECT {1}.id FROM orders {1} WHERE {2})
    EXISTS (SELECT 1 FROM orders {1} WHERE {1}.id = {0}.id AND {2})
    NOT EXISTS (SELECT 1 FROM orders {1} WHERE {1}.id = {0}.id AND {2})
    EXISTS (SELECT 1 FROM orders {1} WHERE {2})
"""  # noqa: E501
OTHERS = """
    {0}.customer_id IN (SELECT {1}.customer_id FROM orders {1} WHERE {2})
    {0}.status IN (SELECT {1}.status FROM orders {1} WHERE {2})
    {0}.customer_id IN (SELECT {1}.id FROM customers {1} WHERE {3})
    {0}.customer_id NOT IN (SELECT {1}.id FROM customers {1} WHERE {3})
    EXISTS (SELECT 1 FROM customers {1} WHERE {1}.id = {0}.customer_id AND {3})
    NOT EXISTS (SELECT 1 FROM customers {1} WHERE {1}.id = {0}.customer_id AND {3})
    EXISTS (SELECT 1 FROM customers {1} WHERE {3})
    {0}.customer_id IN (SELECT {1}.id FROM customers {1} WHERE {3} UNION SELECT {1}.customer_id FROM orders {1} WHERE {2})
    EXISTS (SELECT 1 FROM customers {1} WHERE {1}.id = {0}.customer_id AND {3} UNION ALL SELECT 1 FROM orders {1} WHERE {1}.id = {0}.id AND {2})
"""  # noqa: E501


def forms(text: str) -> list[str]:
    return [form.strip() for form in re.split(r"[|\n]", text) if form.strip()]


class RandomQuery:
    """`only_status`: conditions on nothing but the status, and no rows that are lost otherwise."""

    def __init__(self, seed: int, only_status: bool) -> None:
        self.random, self.only_status, self.names = Random(seed), only_status, 0

    def name(self) -> str:
        self.names += 1
        return f"t{self.names}"

    def one_of(self, *texts: str) -> str:
        return self.random.choice([form for text in texts for form in forms(text)])

    def condition(self, order: str, depth: int, joined: tuple[tuple[str, str], ...] = ()) -> str:
        chance = self.random.random()
        if depth <= 0 or chance < 0.4:
            if joined and self.random.random() < 0.5:
                name, table = self.random.choice(joined)
                if table == "customers":
                    return self.one_of(CUSTOMER).format(name)
                order = name
            return self.one_of(STATUS, "" if self.only_status else ORDER).format(order)
        left = self.condition(order, depth - 1, joined)
        if chance < 0.5:
            return f"NOT ({left})"
        if chance < 0.75:
            operator = self.random.choice(["AND", "AND", "OR"])
            return f"({left} {operator} {self.condition(order, depth - 1, joined)})"
        partner = self.name()
        inner = self.condition(partner, depth - 1)
        form = self.one_of(PARTNERS, "" if self.only_status else OTHERS)
        return form.format(order, partner, inner, self.one_of(CUSTOMER).format(partner))

    def item(self, depth: int) -> tuple[str, str]:
        name = self.name()
        if depth <= 0 or self.random.random() < 0.5:
            return f"orders {name}", name
        columns = self.random.choice(["", "(id, customer_id, status, paid)"])
        return f"({self.rows(depth - 1)}) AS {name}{columns}", name

    def rows(self, depth: int) -> str:
        chance = self.random.random() if depth > 0 else 1
        if chance < 0.15:
            return f"{self.rows(depth - 1)} UNION ALL ({self.rows(depth - 1)})"
        if chance < 0.2:
            return f"({self.rows(depth - 1)}) INTERSECT ({self.rows(depth - 1)})"
        if chance < 0.25 and not self.only_status:
            return f"({self.rows(depth - 1)}) EXCEPT ({self.rows(depth - 1)})"
        if chance < 0.35:
            cte, a, b = self.name(), self.name(), self.name()
            body = self.random.choice(
                [
                    f"SELECT * FROM {cte} {a} WHERE {self.condition(a, depth - 1)}",
                    f"SELECT * FROM {cte} {a} WHERE {self.condition(a, 0)} "
                    f"UNION ALL SELECT * FROM {cte} {b} WHERE {self.condition(b, 0)}",
                ]
            )
            return f"(WITH {cte} AS ({self.rows(depth - 1)}) {body})"
        item, order = self.item(depth)
        joins, joined = "", []
        for _ in range(self.random.choice([0, 0, 1, 1, 2]) if depth > 0 else 0):
            side = self.random.choice(["", "", "LEFT", "LEFT", "RIGHT", "FULL"])
            if self.only_status or self.random.random() < 0.5:
                other, name = self.item(depth - 1)
                key, table = f"{name}.id = {order}.id", "orders"
                condition = self.condition(self.random.choice([order, name]), 0)
            else:
                name, table = self.name(), "customers"
                other, key = f"customers {name}", f"{name}.id = {order}.customer_id"
                condition = self.one_of(CUSTOMER).format(name)
                if self.random.random() < 0.3:
                    part = self.random.choice(["customer_id, 'x' FROM orders", "* FROM customers"])
                    other = f"(SELECT * FROM {other} WHERE {condition} UNION SELECT {part}) {name}"
            joined.append((name, table))
            on = f"{key} AND {condition}" if self.random.random() < 0.7 else key
            joins += f" {side} JOIN {other} ON {on}"
        returned = self.random.choice([order] * 3 + [n for n, table in joined if table == "orders"])
        where = f" WHERE {self.condition(order, depth, tuple(joined))}"
        columns = ", ".join(f"{returned}.{column}" for column in TABLES["orders"])
        return f"SELECT {columns} FROM {item}{joins}{where if self.random.random() < 0.75 else ''}"


@pytest.fixture
async def orders(connection):
    for table, fields in TABLES.items():
        columns = ", ".join(f"{name} {type_}" for name, type_ in fields.items())
        await connection.execute(f"CREATE TEMP TABLE {table} ({columns}, PRIMARY KEY (id))")
    await connection.execute(DATA)
    rows = await connection.fetch(
        "SELECT o.id, status, paid, customer_id, region "
        "FROM orders o JOIN customers c ON c.id = o.customer_id"
    )
    return {row[0]: tuple(row) for row in rows}


def met(name: str, facts: SqlFacts) -> bool:
    expected = ConstraintExpectation(**EXPECTATIONS[name][0])
    return not list(_constraint_failures([expected], facts, {}, ZoneInfo("UTC")))


@pytest.mark.parametrize("seed", range(3))
async def test_every_returned_row_meets_a_condition_that_counts(connection, orders, seed):
    query, count = RandomQuery(seed, only_status=False), Counter()
    for _ in range(400):
        statement = query.rows(query.random.choice([1, 2, 2, 3]))
        facts = analyze(statement, "postgresql", CONTEXT)
        found = {row["id"] for row in await connection.fetch(statement)} - {None}
        for name, (_, meets) in EXPECTATIONS.items():
            if name in {"region", "id"} and re.search(r"FULL JOIN|status IN \(SELECT", statement):
                continue  # not the order's own customer: `joins` says how tables are joined
            if met(name, facts):
                count[name] += 1
                assert all(meets(orders[id_]) for id_ in found), (name, statement)
    assert all(count[name] > 3 for name in EXPECTATIONS), count


@pytest.mark.parametrize("seed", range(2))
async def test_every_other_value_is_kept(connection, orders, seed):
    query, count = RandomQuery(seed, only_status=True), 0
    others = {id_ for id_, row in orders.items() if row[1] not in {"A", None}}
    for _ in range(400):
        statement = query.rows(query.random.choice([1, 2, 2, 3]))
        if met("other", analyze(statement, "postgresql", CONTEXT)):
            count += 1
            found = {row["id"] for row in await connection.fetch(statement)} - {None}
            assert others <= found and all(orders[id_][1] != "A" for id_ in found), statement
    assert count > 5
