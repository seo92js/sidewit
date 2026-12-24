"""What `required_conditions` promises, against PostgreSQL: SQL that passes returns the same rows
whether or not the table holds rows the condition leaves out."""

import random
from collections import Counter

import pytest

from sidewit.domain.context import ContextDefinition
from sidewit.domain.metric import condition_sql
from sidewit.validation.sql_validator import validate_sql_operation

ORDERS = {
    "id": "bigint",
    "customer_id": "bigint",
    "status": "text",
    "amount": "numeric",
    "is_test": "boolean",
    "paid_at": "date",
}
ALL = ", ".join(f"a.{name}" for name in ORDERS)
VALUES = {
    "status": ["'A'", "'B'", "'C'", "NULL"],
    "amount": ["-1", "0", "1", "2.5", "NULL"],
    "is_test": ["TRUE", "FALSE", "NULL"],
    "paid_at": ["DATE '2026-01-01'", "DATE '2026-02-01'", "NULL"],
}
# Rule -> the rows it leaves out, in SQL written here.
RULES = {
    ("status", "!=", "C"): "status = 'C'",
    ("status", "=", "A"): "status IS DISTINCT FROM 'A'",
    ("amount", ">", 0): "(amount > 0) IS NOT TRUE",
    ("is_test", "=", False): "is_test IS NOT FALSE",
    ("is_test", "!=", True): "is_test IS TRUE",
    ("paid_at", "=", None): "paid_at IS NOT NULL",
    ("paid_at", "!=", None): "paid_at IS NULL",
}


CODES = {"required_condition_missing", "required_condition_conflict"}


class RandomQuery:
    def __init__(self, seed: int, column: str, rule: str) -> None:
        self.random, self.column, self.rule = random.Random(seed), column, rule

    def atom(self, alias: str) -> str:
        """The rule's condition, a test of its column, or now and then of another one."""
        if self.random.random() < 0.3:
            return f"{alias}.{self.rule}"
        column = self.column if self.random.random() < 0.8 else self.random.choice([*VALUES])
        name = f"{alias}.{column}"
        value, other = (self.random.choice(VALUES[column]) for _ in range(2))
        kind = {"amount": "numeric", "is_test": "boolean", "paid_at": "date"}.get(column, "text")
        forms = [
            f"{name} IS NULL",
            f"{name} IS NOT NULL",
            f"{name} {self.random.choice(['=', '<>', '>', '<=', '>=', '<'])} {value}",
            f"{value} {self.random.choice(['=', '<>', '>', '<='])} {name}",
            f"{name} IS {self.random.choice(['', 'NOT '])}DISTINCT FROM {value}",
            f"{name} {self.random.choice(['', 'NOT '])}IN ({value}, {other})",
            f"{name} {self.random.choice(['', 'NOT '])}BETWEEN {value} AND {other}",
            f"{name} BETWEEN SYMMETRIC {value} AND {other}",
            f"{name} {self.random.choice(['=', '<>'])} "
            f"{self.random.choice(['ANY', 'ALL'])}(ARRAY[{value}, {other}]::{kind}[])",
            f"{name} = ANY(ARRAY[]::{kind}[])",
            f"{name} <> ALL(ARRAY[]::{kind}[])",
            f"{name} {self.random.choice(['', 'NOT '])}IN "
            f"(SELECT {value}::{kind} WHERE {self.random.choice(['TRUE', 'FALSE'])})",
            f"{name} = (SELECT {value}::{kind})",
        ]
        if column == "is_test":
            forms += [name, name, f"{name} IS TRUE", f"{name} IS NOT TRUE", f"{name} IS NOT FALSE"]
        return self.random.choice(forms)

    def condition(self, aliases: list[str], depth: int = 2) -> str:
        if depth == 0 or self.random.random() < 0.35:
            found = self.atom(self.random.choice(aliases))
        else:
            sides = [self.condition(aliases, depth - 1) for _ in range(2)]
            found = f"({f' {self.random.choice(["AND", "AND", "OR"])} '.join(sides)})"
        return f"NOT ({found})" if self.random.random() < 0.2 else found

    def source(self, alias: str, depth: int) -> str:
        if depth == 0 or self.random.random() < 0.7:
            return f"orders {alias}"
        return f"({self.rows(ALL, depth - 1)}) {alias}"

    def rows(self, columns: str, depth: int) -> str:
        joins, aliases = "", ["a"]
        for alias in "bc"[: self.random.choice([0, 0, 1, 1, 2])]:
            aliases.append(alias)
            side = self.random.choice(["", "LEFT", "RIGHT", "FULL"])
            key = f"{alias}.customer_id = a.customer_id"
            # PostgreSQL runs a FULL JOIN only on conditions it can hash or merge.
            on = key if side == "FULL" else f"{key} AND {self.condition(aliases, 1)}"
            joins += f" {side} JOIN {self.source(alias, depth)} ON {on}"
        where = f" WHERE {self.condition(aliases)}" if self.random.random() < 0.9 else ""
        return f"SELECT {columns} FROM {self.source('a', depth)}{joins}{where}"

    def statement(self) -> str:
        shape = self.random.randrange(4)
        if shape == 0:
            return self.rows("COUNT(*), SUM(a.amount), MAX(a.status)", 1)
        if shape == 1:
            exists = f"SELECT 1 FROM orders o WHERE o.id = c.id AND {self.condition(['o'])}"
            return f"SELECT c.id FROM customers c WHERE NOT EXISTS ({exists})"
        if shape == 2:
            return f"{self.rows('a.id', 0)} EXCEPT {self.rows('a.id', 0)}"
        return self.rows(ALL, 1)


@pytest.fixture
async def schemas(connection):
    """The same tables twice; each test empties `kept.orders` of the rows a rule leaves out."""
    columns = ", ".join(f"{name} {type_}" for name, type_ in ORDERS.items())
    rows = [
        (status, amount, is_test, paid_at)
        for status in VALUES["status"]
        for amount in VALUES["amount"]
        for is_test in VALUES["is_test"]
        for paid_at in VALUES["paid_at"]
    ]
    values = ", ".join(f"({i}, {i % 60}, {', '.join(row)})" for i, row in enumerate(rows))
    for schema in ("everything", "kept"):
        await connection.execute(f"CREATE SCHEMA {schema}")
        await connection.execute(f"CREATE TABLE {schema}.orders ({columns})")
        await connection.execute(f"INSERT INTO {schema}.orders VALUES {values}")
        await connection.execute(f"CREATE TABLE {schema}.customers (id bigint)")
        await connection.execute(f"INSERT INTO {schema}.customers SELECT generate_series(0, 179)")


async def result(connection, schema: str, statement: str) -> Counter:
    await connection.execute(f"SET LOCAL search_path TO {schema}")
    return Counter(tuple(row) for row in await connection.fetch(statement))


@pytest.mark.parametrize("rule", RULES, ids=lambda rule: " ".join(map(str, rule)))
async def test_accepted_sql_never_sees_an_excluded_row(connection, schemas, rule):
    column, op, value = rule
    await connection.execute(f"DELETE FROM kept.orders WHERE {RULES[rule]}")
    fields = [{"name": name, "type": type_} for name, type_ in ORDERS.items()]
    context = ContextDefinition.model_validate(
        {
            "resources": [
                {"name": "orders", "fields": fields},
                {"name": "customers", "fields": [{"name": "id", "type": "bigint"}]},
            ],
            "rules": [
                {
                    "id": "always",
                    "text": "always",
                    "condition": {"field": f"orders.{column}", "op": op, "value": value},
                    "always": True,
                }
            ],
        }
    )
    condition = context.rules[0].condition
    query, accepted, needed = RandomQuery(7, column, condition_sql(column, condition)), 0, 0
    for _ in range(500):
        statement = query.statement()
        checked = validate_sql_operation(statement, "postgresql", context, {})
        assert {e.code for e in checked.errors} <= CODES, checked.errors
        if not checked.valid and needed > 50:
            continue
        everything = await result(connection, "everything", statement)
        same = everything == await result(connection, "kept", statement)
        assert same or not checked.valid, statement
        accepted += checked.valid and bool(everything)
        needed += not same
    assert accepted > 20 and needed > 50, (accepted, needed)

    conflicts = 0
    for _ in range(300):
        statement = f"SELECT a.id FROM orders a WHERE {query.condition(['a'])}"
        checked = validate_sql_operation(statement, "postgresql", context, {})
        if "required_condition_conflict" in {e.code for e in checked.errors}:
            conflicts += 1
            assert not await result(connection, "kept", statement), statement
    assert conflicts > 5
