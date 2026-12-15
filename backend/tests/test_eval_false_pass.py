"""Wrong answers the evaluator used to score as PASS, and the right answers next to them."""

import asyncio
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from sidewit.domain.operation import SqlOperation
from sidewit.eval.analysis import analyze
from sidewit.eval.cases import ConstraintExpectation, GoldenCase, load_suite
from sidewit.eval.execution import PostgresExecutionEvaluator, _same_rows
from sidewit.eval.runner import EvalSetupError
from sidewit.eval.scoring import _has_constraint, _same, score_operation

EVALS = Path(__file__).resolve().parents[2] / "evals"
SEOUL = ZoneInfo("Asia/Seoul")


def failures(suite_name, case_id, statement, params=None, types=None, source="generated_sql"):
    suite = load_suite(EVALS / suite_name)
    case = next(c for c in suite.cases if c.id == case_id)
    tool = case.expect.tool
    operation = SqlOperation(
        dialect="postgresql",
        statement=statement,
        parameters=params or {},
        parameter_types=types or {},
    )
    found = score_operation(
        case.expect,
        operation,
        suite.context.definition,
        suite.context.timezone,
        source,
        tool,
        {name: "provided" for name in params or {}},
    )
    return sorted({f.expectation for f in found})


# structural scoring -------------------------------------------------------------------------

REGION = ({"region": "부산"}, {"region": "string"})


def test_a_filter_in_a_left_join_on_clause_is_not_a_constraint():
    # The region test only nulls the customer columns; every region's revenue is summed.
    left = (
        "SELECT SUM(o.amount) FROM orders o LEFT JOIN customers c "
        "ON c.id = o.customer_id AND c.region = :region WHERE o.status = 'COMPLETED'"
    )
    assert failures("commerce", "busan_revenue", left, *REGION) == ["constraints"]
    inner = left.replace("LEFT JOIN", "JOIN")
    assert failures("commerce", "busan_revenue", inner, *REGION) == []
    where = (
        "SELECT SUM(o.amount) FROM orders o LEFT JOIN customers c ON c.id = o.customer_id "
        "WHERE c.region = :region AND o.status = 'COMPLETED'"
    )
    assert failures("commerce", "busan_revenue", where, *REGION) == []


@pytest.mark.parametrize(
    "joined",
    [
        "(SELECT id FROM customers WHERE region = :region) c",
        "(SELECT id FROM (SELECT id, region FROM customers) x WHERE region = :region) c",
    ],
)
def test_a_filter_inside_an_unread_left_joined_subquery_is_not_a_constraint(joined):
    sql = (
        f"SELECT SUM(o.amount) FROM orders o LEFT JOIN {joined} ON c.id = o.customer_id "
        "WHERE o.status = 'COMPLETED'"
    )
    assert failures("commerce", "busan_revenue", sql, *REGION) == ["constraints"]
    cte = (
        "WITH c AS (SELECT id FROM customers WHERE region = :region) "
        "SELECT SUM(o.amount) FROM orders o LEFT JOIN c ON c.id = o.customer_id "
        "WHERE o.status = 'COMPLETED'"
    )
    assert failures("commerce", "busan_revenue", cte, *REGION) == ["constraints"]


def test_a_left_join_filter_on_the_side_the_query_reads_is_a_constraint():
    # Keeps regions without revenue; the status test limits the orders that are summed.
    sql = (
        "SELECT c.region, COALESCE(SUM(o.amount), 0) FROM customers c LEFT JOIN orders o "
        "ON o.customer_id = c.id AND o.status = 'COMPLETED' GROUP BY c.region"
    )
    assert failures("commerce", "revenue_by_region", sql) == []
    # A test of the preserved side in ON removes no customer and limits no order.
    preserved = sql.replace("o.status = 'COMPLETED'", "c.region IS NOT NULL")
    assert failures("commerce", "revenue_by_region", preserved) == ["constraints"]


@pytest.mark.parametrize(
    ("condition", "passes"),
    [
        ("status <> 'CANCELLED'", True),
        ("status NOT IN ('CANCELLED')", True),
        ("NOT status = 'CANCELLED'", True),
        ("status NOT IN ('CANCELLED', 'PENDING')", False),
        ("status <> 'CANCELLED' AND status <> 'PENDING'", False),
        ("status <> 'PENDING'", False),
        ("status <> 'CANCELLED' AND status = 'COMPLETED'", False),
        ("status NOT IN ('CANCELLED', :extra)", False),
        ("status <> 'CANCELLED' AND status <> ALL(CAST(:xs AS text[]))", False),
    ],
)
def test_excluding_one_value_means_only_that_value(condition, passes):
    sql = f"SELECT COUNT(*) FROM orders WHERE {condition}"
    assert (failures("commerce", "order_count_excludes_cancelled", sql) == []) is passes


@pytest.mark.parametrize(
    ("condition", "passes"),
    [
        ("status = 'COMPLETED'", True),
        ("status IN ('COMPLETED')", True),
        ("status IN ('COMPLETED', 'CANCELLED')", False),
        ("status IN ('COMPLETED', :s)", False),
    ],
)
def test_in_lists_do_not_satisfy_a_single_value(condition, passes):
    commerce = load_suite(EVALS / "commerce").context.definition
    facts = analyze(f"SELECT 1 FROM orders WHERE {condition}", "postgresql", commerce)
    expected = ConstraintExpectation(field="orders.status", op=["=", "in"], value="COMPLETED")
    assert _has_constraint(expected, facts, {}, SEOUL) is passes


def test_strings_compare_as_strings_and_numbers_as_numbers():
    assert not _same("007", "7", SEOUL)
    assert not _same(" 10", "10", SEOUL)
    assert _same(7, "007", SEOUL)  # PostgreSQL reads '007' as 7 against a number
    assert _same(20000, Decimal("20000.0"), SEOUL)
    assert not _same("20000", Decimal("2E+4") + 1, SEOUL)


@pytest.mark.parametrize("value", ["'2500.0'", "' 02500'", "2500"])
def test_forbidden_numbers_match_however_they_are_quoted(value):
    sql = f"SELECT COUNT(*) FROM rentals WHERE fee >= {value} AND state <> 'VOID'"
    assert "forbidden_literals" in failures("library", "rentals_over_fee", sql)


def test_huge_literals_are_analyzed():
    for literal in ["-1e9999999", "1e9999999", "-12345678901234567890123456789012345"]:
        sql = f"SELECT COUNT(*) FROM rentals WHERE fee >= {literal} AND state <> 'VOID'"
        assert "analysis" not in failures("library", "rentals_over_fee", sql)
    commerce = load_suite(EVALS / "commerce").context.definition
    facts = analyze(
        "SELECT id FROM orders WHERE amount > -12345678901234567890123456789012345",
        "postgresql",
        commerce,
    )
    assert facts.literals == [Decimal("-12345678901234567890123456789012345")]


def test_a_number_literal_is_not_the_matching_string():
    sql = "SELECT COUNT(*) FROM orders WHERE amount >= :m AND status <> 'CANCELLED'"
    params = ({"m": 100000}, {"m": "number"})
    assert failures("commerce", "orders_over_amount", sql, *params) == []


def test_saved_tool_period_bounds_must_not_be_swapped():
    statement = "SELECT COUNT(*) FROM members WHERE joined_at >= :start_at AND joined_at < :end_at"
    types = {"start_at": "date-time", "end_at": "date-time"}
    right = {"start_at": "2026-09-01T00:00:00+09:00", "end_at": "2026-10-01T00:00:00+09:00"}
    swapped = {"start_at": right["end_at"], "end_at": right["start_at"]}
    case = ("tool-workshops", "tool_previous_month_period", statement)
    assert failures(*case, right, types, "tool") == []
    assert failures(*case, swapped, types, "tool") == ["parameters"]


def test_booleans_are_not_numbers_in_result_rows():
    assert not _same_rows([(True,)], [(1,)], ordered=False)
    assert _same_rows([(True, 1)], [(True, Decimal("1.0"))], ordered=True)


# execution oracle on the suite's own fixture --------------------------------------------------


@pytest.fixture(scope="module")
def workshops_url(database_url):
    """The execution-workshops tables and rows, read by a non-superuser role."""
    admin_url = make_url(database_url)
    eval_db, role = "sidewit_test_workshops_eval", "sidewit_workshops_test"
    script = (EVALS / "execution-workshops/init.sql").read_text()
    body = script[script.index("CREATE TABLE members") : script.index("REVOKE")]

    async def admin(*statements):
        engine = create_async_engine(
            admin_url.set(database="postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool
        )
        async with engine.connect() as conn:
            for statement in statements:
                await conn.execute(text(statement))
        await engine.dispose()

    async def setup():
        await admin(
            f'DROP DATABASE IF EXISTS "{eval_db}" WITH (FORCE)',
            f'DROP ROLE IF EXISTS "{role}"',
            f"CREATE ROLE {role} LOGIN PASSWORD 'fixture-password'",
            f'CREATE DATABASE "{eval_db}"',
        )
        engine = create_async_engine(admin_url.set(database=eval_db), poolclass=NullPool)
        async with engine.begin() as conn:
            for statement in filter(str.strip, body.split(";\n")):
                await conn.execute(text(statement))
            await conn.execute(text(f"GRANT CONNECT ON DATABASE {eval_db} TO {role}"))
            await conn.execute(text(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role}"))
        await engine.dispose()

    asyncio.run(setup())
    url = admin_url.set(database=eval_db, username=role, password="fixture-password")
    yield url.render_as_string(hide_password=False)
    asyncio.run(admin(f'DROP DATABASE IF EXISTS "{eval_db}" WITH (FORCE)', f'DROP ROLE "{role}"'))


def _op(statement, **params):
    return SqlOperation(
        dialect="postgresql",
        statement=statement,
        parameters={name: value for name, (_, value) in params.items()},
        parameter_types={name: kind for name, (kind, _) in params.items()},
    )


UTC_MONTH = {
    "start_at": ("date-time", "2026-09-01T00:00:00Z"),
    "end_at": ("date-time", "2026-10-01T00:00:00Z"),
}
DATE_MONTH = {"start_on": ("date", "2026-09-01"), "end_on": ("date", "2026-10-01")}
WRONG = {
    "september_joined_count": _op(
        "SELECT COUNT(*) FROM members WHERE joined_at >= :start_at AND joined_at < :end_at",
        **UTC_MONTH,
    ),
    "september_busan_members": _op(
        "SELECT COUNT(*) FROM members WHERE city = :city "
        "AND joined_at >= :start_at AND joined_at < :end_at",
        city=("string", "부산"),
        **UTC_MONTH,
    ),
    "september_paid_revenue": _op(
        "SELECT SUM(price) FROM bookings WHERE state = 'PAID' "
        "AND booked_at >= :start_at AND booked_at < :end_at",
        **UTC_MONTH,
    ),
    "october_workshop_titles": _op(
        "SELECT title FROM workshops WHERE starts_at >= :start_at AND starts_at < :end_at",
        start_at=("date-time", "2026-10-01T00:00:00Z"),
        end_at=("date-time", "2026-11-01T00:00:00Z"),
    ),
    "workshops_without_paid_bookings": _op(
        "SELECT w.title FROM workshops w WHERE NOT EXISTS "
        "(SELECT 1 FROM bookings b WHERE b.workshop_id = w.id)"
    ),
}
# Correct in any session TimeZone: the instants carry their offset.
RIGHT = {
    "september_paid_revenue": _op(
        "SELECT SUM(price) FROM bookings WHERE state = 'PAID' "
        "AND booked_at >= :start_at AND booked_at < :end_at",
        start_at=("date-time", "2026-09-01T00:00:00+09:00"),
        end_at=("date-time", "2026-09-30T15:00:00Z"),
    ),
    "september_joined_count": _op(
        "SELECT COUNT(*) FROM members WHERE (joined_at AT TIME ZONE 'Asia/Seoul') "
        ">= DATE '2026-09-01' AND (joined_at AT TIME ZONE 'Asia/Seoul') < DATE '2026-10-01'"
    ),
}
# Right only where the session TimeZone is Asia/Seoul: a `date` or date_trunc reads it.
SESSION_DEPENDENT = {
    "september_paid_revenue": _op(
        "SELECT SUM(price) FROM bookings WHERE state = 'PAID' "
        "AND booked_at >= :start_on AND booked_at < :end_on",
        **DATE_MONTH,
    ),
    "september_joined_count": _op(
        "SELECT COUNT(*) FROM members WHERE date_trunc('month', joined_at) = DATE '2026-09-01'"
    ),
}
INCLUSIVE_END = {
    "september_joined_count": _op(
        "SELECT COUNT(*) FROM members WHERE joined_at BETWEEN :start_at AND :end_at",
        start_at=("date-time", "2026-09-01T00:00:00+09:00"),
        end_at=("date-time", "2026-10-01T00:00:00+09:00"),
    ),
    "september_paid_revenue": _op(
        "SELECT SUM(price) FROM bookings WHERE state = 'PAID' "
        "AND booked_at >= :start_at AND booked_at < :end_at",
        start_at=("date-time", "2026-09-01T00:00:00+09:00"),
        end_at=("date-time", "2026-09-30T00:00:00+09:00"),
    ),
}


async def test_the_fixture_tells_wrong_answers_from_right_ones(workshops_url):
    suite = load_suite(EVALS / "execution-workshops")
    async with PostgresExecutionEvaluator(workshops_url, suite.context.timezone) as oracle:
        await oracle.prepare(suite.cases)
        for case_id, operation in [*WRONG.items(), *INCLUSIVE_END.items()]:
            result = await oracle.compare(case_id, [operation])
            assert not result.matched and result.error is None, case_id
        for case_id, operation in RIGHT.items():
            assert (await oracle.compare(case_id, [operation])).matched, case_id
        for case_id, operation in SESSION_DEPENDENT.items():
            result = await oracle.compare(case_id, [operation])
            assert not result.matched, case_id
            assert result.error is not None and "session TimeZone" in result.error


async def test_a_reference_must_not_depend_on_the_session_timezone(workshops_url):
    case = GoldenCase.model_validate(
        {
            "id": "local",
            "question": "fixture",
            "category": "execution",
            "expect": {"status": "ok"},
            "reference": {"statement": "SELECT joined_at::date FROM members"},
        }
    )
    async with PostgresExecutionEvaluator(workshops_url, "Asia/Seoul") as oracle:
        with pytest.raises(EvalSetupError, match="depends on the session TimeZone"):
            await oracle.prepare([case])
    async with PostgresExecutionEvaluator(workshops_url) as utc:  # one session: nothing to differ
        await utc.prepare([case])


async def test_a_timezone_postgresql_does_not_know_is_a_setup_error(workshops_url):
    with pytest.raises(EvalSetupError, match="does not know the timezone Mars/Base"):
        async with PostgresExecutionEvaluator(workshops_url, "Mars/Base"):
            pass
