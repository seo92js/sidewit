"""SQL the checks cannot handle is invalid, never a crash: /validate, Tools and Generate all
see an ordinary `sql_analysis_error`, and Generate still repairs and records the attempt."""

import json
import logging

import pytest

from sidewit.generation import planners
from sidewit.validation import sql_validator
from sidewit.validation.sql_validator import GENERATE_POLICY, UNEXPECTED_MESSAGE
from tests.test_generate_api import REVENUE_SQL, ask, detail, ok
from tests.test_generate_api import context as context
from tests.test_generate_api import fake as fake
from tests.test_sql_validator import validate


def codes(result):
    return [issue.code for issue in result.errors]


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        # `ROWS FROM (...)` has no table name; an unnamed one is still refused.
        ("SELECT * FROM ROWS FROM (generate_series(1, 2))", ["sql_analysis_error"]),
        ("SELECT n FROM ROWS FROM (generate_series(1, 2)) AS g(n)", []),
        ("SELECT o.id FROM orders o, ROWS FROM (generate_series(1, o.id)) g(n)", []),
        ("SELECT * FROM ROWS FROM (pg_sleep(1)) AS s(x)", ["function_not_allowed"]),
    ],
)
def test_rows_from_is_validated(sql, expected):
    assert codes(validate(sql, policy=GENERATE_POLICY)) == expected


@pytest.mark.parametrize(
    "sql",
    ["SELECT (SELECT FROM orders) UNION SELECT 1", "SELECT * FROM (SELECT (SELECT FROM orders)) q"],
)
def test_scalar_subquery_with_empty_select_list_does_not_crash(sql):
    # Only the crash is fixed here. PostgreSQL also requires a scalar subquery to return
    # exactly one column, which the validator does not check yet.
    validate(sql, policy=GENERATE_POLICY)


@pytest.fixture
def crashing_checks(monkeypatch):
    """Makes the next `count` validations fail inside the checks, as an unknown bug would."""

    def install(count=1_000):
        original = sql_validator._Validator.run
        calls = {"left": count}

        def run(self):
            if calls["left"] > 0:
                calls["left"] -= 1
                raise IndexError("list index out of range")
            return original(self)

        monkeypatch.setattr(sql_validator._Validator, "run", run)

    return install


def test_unexpected_errors_fail_closed_and_are_logged(crashing_checks, caplog):
    crashing_checks()
    with caplog.at_level(logging.ERROR, logger="sidewit.validation.sql_validator"):
        result = validate("SELECT id FROM orders")
    assert not result.valid
    assert [(e.code, e.message) for e in result.errors] == [
        ("sql_analysis_error", UNEXPECTED_MESSAGE)
    ]
    [record] = caplog.records
    assert record.exc_info[0] is IndexError


async def test_validate_endpoint_reports_instead_of_failing(client, context, crashing_checks):
    crashing_checks()
    res = await client.post(
        "/api/v1/validate",
        json={"context_id": context["id"], "operation": {"statement": "SELECT id FROM orders"}},
    )
    assert res.status_code == 200
    assert res.json()["valid"] is False
    assert [e["code"] for e in res.json()["errors"]] == ["sql_analysis_error"]


async def test_generate_repairs_sql_the_checks_could_not_analyze(
    client, context, fake, crashing_checks
):
    crashing_checks(count=1)
    provider = fake(ok("SELECT 1 FROM orders", [], suggestion=False), ok())
    res = await ask(client, context)
    assert res.status_code == 200
    assert res.json()["operations"][0]["operation"]["statement"] == REVENUE_SQL
    assert len(provider.calls) == 2
    assert "[sql_analysis_error]" in provider.calls[1][1][2].content


async def test_generate_records_a_failure_when_analysis_keeps_failing(
    client, context, fake, crashing_checks
):
    crashing_checks()
    provider = fake(ok(), ok())
    res = await ask(client, context)
    assert res.status_code == 422
    assert len(provider.calls) == 2
    record = await detail(client, res.json()["details"]["generation_id"])
    assert record["status"] == "failed"
    assert record["attempts"] == 2
    assert [e["code"] for e in record["validation"]["errors"]] == ["sql_analysis_error"]


async def test_a_planner_bug_becomes_a_repairable_failure(client, context, fake, monkeypatch):
    original = planners.SqlPlanner.plan
    calls = {"n": 0}

    def plan(self, output):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyError("unexpected")
        return original(self, output)

    monkeypatch.setattr(planners.SqlPlanner, "plan", plan)
    provider = fake(ok(), ok())
    res = await ask(client, context)
    assert res.status_code == 200
    assert len(provider.calls) == 2
    repair = provider.calls[1][1]
    assert json.loads(repair[1].content)["statement"] == REVENUE_SQL
    assert "[sql_analysis_error]" in repair[2].content
