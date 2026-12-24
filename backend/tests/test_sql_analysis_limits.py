"""The limits of what is analyzed: nesting, depth and lineage work. SQL beyond them is invalid,
not a crash, and small CTE graphs do not expand into exponential work."""

import pytest

import sidewit.sql as sql
from sidewit.domain.context import ContextDefinition
from sidewit.postgres.grammar import MAX_NESTING
from sidewit.validation.input_schema import input_schema_for
from sidewit.validation.sql_analysis import SqlAnalysis
from sidewit.validation.sql_kinds import KindAnalysis
from sidewit.validation.sql_validator import (
    DEFAULT_POLICY,
    GENERATE_POLICY,
    validate_sql_operation,
)
from sidewit.validation.sql_values import ValueAnalysis
from tests.test_contexts_api import create
from tests.test_generate_api import fake as fake
from tests.test_generate_api import ok

DEFINITION = ContextDefinition.model_validate(
    {
        "resources": [
            {
                "name": "orders",
                "fields": [{"name": "status", "type": "text", "allowed_values": ["A", "B"]}],
            }
        ]
    }
)


def renamed_ctes(levels: int = 24) -> str:
    """Each reads the one before it twice, under a column name of that reference."""
    ctes = ["t0 AS (SELECT status AS c0 FROM orders)"]
    ctes += [
        f"t{i} AS (SELECT a.x AS c{i} FROM t{i - 1} AS a(x) JOIN t{i - 1} AS b(y) ON a.x = b.y)"
        for i in range(1, levels + 1)
    ]
    return "WITH " + ", ".join(ctes)


def repeated_ctes(first: str, column: str, levels: int = 24) -> str:
    ctes = [f"t0 AS ({first})"]
    ctes += [
        f"t{i} AS (SELECT {column} FROM t{i - 1} UNION ALL SELECT {column} FROM t{i - 1})"
        for i in range(1, levels + 1)
    ]
    return "WITH " + ", ".join(ctes)


@pytest.mark.parametrize(
    "owner, method, sql, policy",
    [
        (
            SqlAnalysis,
            "_column_fields",
            repeated_ctes("SELECT status FROM orders", "status")
            + " SELECT status FROM t24 WHERE status = :status",
            DEFAULT_POLICY,
        ),
        (
            SqlAnalysis,
            "_column_fields",
            renamed_ctes() + " SELECT z FROM t24 AS t(z) WHERE z = :status",
            DEFAULT_POLICY,
        ),
        (
            ValueAnalysis,
            "column",
            repeated_ctes("SELECT :status AS v", "v")
            + " SELECT status FROM orders WHERE status = (SELECT v FROM t24)",
            DEFAULT_POLICY,
        ),
        (
            KindAnalysis,
            "column",
            repeated_ctes("SELECT status FROM orders", "status")
            + " SELECT status::date FROM t24 WHERE status = :status",
            GENERATE_POLICY,
        ),
    ],
)
def test_repeated_cte_branches_have_bounded_work(monkeypatch, owner, method, sql, policy):
    original = getattr(owner, method)
    calls = 0

    def counted(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        # Fail promptly on regression rather than hanging the suite on exponential work.
        assert calls < 1000, "Lineage repeatedly expanded the same CTE"
        return original(self, *args, **kwargs)

    monkeypatch.setattr(owner, method, counted)
    result = validate_sql_operation(
        sql, "postgresql", DEFINITION, {"status": "string"}, {"status": "A"}, policy
    )
    assert result.valid, result.errors
    assert calls > 24


def test_a_renamed_reference_stays_the_same_object():
    """The caches of an analysis go by the identity of its scopes."""
    query = sql.parse_query(
        "WITH a AS (SELECT status FROM orders) SELECT r.x FROM a AS r(x), a", "postgresql"
    )
    analysis = SqlAnalysis(query.tree, {"orders": ["status"]}, set())
    first, second = (analysis.selected(analysis.scopes[-1]) for _ in range(2))
    assert first["r"] is second["r"]
    assert first["r"] is not first["a"]
    assert [analysis.source_names(first[name]) for name in "ra"] == [["x"], ["status"]]


def test_distinct_union_values_are_not_lost():
    statement = repeated_ctes("SELECT 'A' AS v UNION ALL SELECT 'OUTSIDE' AS v", "v")
    statement += " SELECT status FROM orders WHERE status = ANY(SELECT v FROM t24)"
    result = validate_sql_operation(statement, "postgresql", DEFINITION, {})
    assert not result.valid
    assert "value_not_allowed" in {e.code for e in result.errors}


@pytest.mark.parametrize("projection_value, valid", [("X", True), ("A", False)])
def test_cached_lineage_keeps_join_position_visibility(projection_value, valid):
    definition = ContextDefinition.model_validate(
        {
            "resources": [
                *DEFINITION.to_json()["resources"],
                {"name": "no_status", "fields": [{"name": "id", "type": "int"}]},
                {
                    "name": "inner_orders",
                    "fields": [{"name": "status", "type": "text", "allowed_values": ["X", "Y"]}],
                },
            ]
        }
    )
    # The first ON sees the outer status; the SELECT sees the later inner table's status.
    statement = (
        f"SELECT (SELECT status = '{projection_value}' FROM no_status a "
        "JOIN no_status b ON status = 'A' JOIN inner_orders c ON TRUE) FROM orders"
    )
    result = validate_sql_operation(statement, "postgresql", definition, {})
    assert result.valid is valid, result.errors


async def test_exhausted_analysis_budget_is_a_validation_result(client, monkeypatch):
    response = await client.post(
        "/api/v1/contexts",
        json={"name": "bounded", "dialect": "postgresql", "definition": DEFINITION.to_json()},
    )
    assert response.status_code == 201
    monkeypatch.setattr(sql, "MAX_ANALYSIS_WORK", 0)
    response = await client.post(
        "/api/v1/validate",
        json={
            "context_id": response.json()["id"],
            "operation": {"statement": "SELECT status FROM orders WHERE status = 'A'"},
        },
    )
    assert response.status_code == 200
    result = response.json()
    assert result["valid"] is False
    assert result["errors"][0]["code"] == "sql_analysis_error"


async def test_runtime_analysis_failure_cannot_be_ignored_by_cached_tool_checks(
    client, monkeypatch
):
    context = await client.post(
        "/api/v1/contexts",
        json={"name": "cached", "dialect": "postgresql", "definition": DEFINITION.to_json()},
    )
    tool = await client.post(
        "/api/v1/tools",
        json={
            "context_id": context.json()["id"],
            "name": "status_query",
            "description": "Find orders by status",
            "operation": {"statement": "SELECT status FROM orders WHERE status = :status"},
            "input_schema": input_schema_for({"status": "string"}),
        },
    )
    assert tool.status_code == 201, tool.text
    monkeypatch.setattr(sql, "MAX_ANALYSIS_WORK", 0)
    response = await client.post(
        f"/api/v1/tools/{tool.json()['id']}/invoke", json={"arguments": {"status": "A"}}
    )
    assert response.status_code == 422
    assert response.json()["error"] == "invalid_arguments"
    assert response.json()["details"]["errors"][0]["code"] == "sql_analysis_error"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT " + "(" * 50 + "1" + ")" * 50,
        "SELECT " + " + ".join(["1"] * (sql.MAX_AST_DEPTH + 5)),
        "SELECT " + "CASE WHEN TRUE THEN " * 100 + "1" + " END" * 100,
    ],
)
async def test_complex_sql_returns_validation_error_and_generation_can_repair(client, fake, sql):
    context = await create(client)
    response = await client.post(
        "/api/v1/validate",
        json={
            "context_id": context["id"],
            "operation": {"statement": sql},
        },
    )
    assert response.status_code == 200
    assert not response.json()["valid"]
    assert "limit" in response.json()["errors"][0]["message"]
    # No uncaught error in Tool save either, and no file is saved.
    tool = await client.post(
        "/api/v1/tools",
        json={
            "name": "nested",
            "context_id": context["id"],
            "description": "nested",
            "operation": {"statement": sql},
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
    )
    assert tool.status_code == 422
    assert (await client.get("/api/v1/tools")).json()["items"] == []
    provider = fake(ok(sql, []), ok("SELECT 1", []))
    generated = await client.post(
        "/api/v1/generate", json={"context_id": context["id"], "question": "count"}
    )
    assert generated.status_code == 200
    assert generated.json()["status"] == "ok"
    assert len(provider.calls) == 2


def test_nesting_limit_ignores_literals_and_comments():
    sql = "SELECT '" + "(" * 100 + "' /*" + "(" * 100 + "*/"
    assert validate_sql_operation(sql, "postgresql", ContextDefinition(), {}).valid
    sql = "SELECT " + "(" * MAX_NESTING + "1" + ")" * MAX_NESTING
    assert validate_sql_operation(sql, "postgresql", ContextDefinition(), {}).valid
