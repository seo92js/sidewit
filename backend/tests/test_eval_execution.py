import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from sidewit.domain.operation import SqlOperation
from sidewit.domain.params import value_matches_type
from sidewit.eval.cases import GoldenCase, load_suite
from sidewit.eval.execution import PostgresExecutionEvaluator, _bindable, _convert, _same_rows
from sidewit.eval.runner import EvalSetupError


@pytest.mark.parametrize(
    "value",
    ["2026-10-01T15:00:00Z", "2026-10-01t15:00:00z", "2026-10-02T00:00+09:00"],
)
def test_execution_binds_every_date_time_sidewit_accepts(value):
    assert value_matches_type(value, "date-time")
    assert _convert(value, "date-time") == datetime(2026, 10, 1, 15, tzinfo=UTC)


@pytest.fixture(scope="module")
def execution_url(database_url):
    admin_url = make_url(database_url)
    eval_db = "sidewit_test_eval"
    role = "sidewit_eval_test"

    async def setup():
        admin = create_async_engine(
            admin_url.set(database="postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool
        )
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{eval_db}" WITH (FORCE)'))
            await conn.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
            await conn.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD 'fixture-password'"))
            await conn.execute(text(f'CREATE DATABASE "{eval_db}"'))
        await admin.dispose()

        database = create_async_engine(admin_url.set(database=eval_db), poolclass=NullPool)
        async with database.begin() as conn:
            await conn.execute(text("CREATE TABLE items (value INTEGER, happened_at TIMESTAMPTZ)"))
            await conn.execute(
                text(
                    "INSERT INTO items VALUES (1, '2026-10-01T00:00:00+09:00'), "
                    "(1, '2026-10-02T00:00:00+09:00'), "
                    "(2, '2026-10-03T00:00:00+09:00')"
                )
            )
            await conn.execute(text(f"GRANT CONNECT ON DATABASE {eval_db} TO {role}"))
            await conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
            await conn.execute(text(f"GRANT SELECT ON items TO {role}"))
        await database.dispose()

    async def teardown():
        admin = create_async_engine(
            admin_url.set(database="postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool
        )
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{eval_db}" WITH (FORCE)'))
            await conn.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
        await admin.dispose()

    asyncio.run(setup())
    eval_url = admin_url.set(database=eval_db, username=role, password="fixture-password")
    yield eval_url.render_as_string(hide_password=False)
    asyncio.run(teardown())


def _case(case_id, statement, *, ordered=False):
    return GoldenCase.model_validate(
        {
            "id": case_id,
            "question": "fixture",
            "category": "execution",
            "expect": {"status": "ok"},
            "reference": {"statement": statement, "ordered": ordered},
        }
    )


def _operation(statement, parameters=None, parameter_types=None):
    return SqlOperation(
        dialect="postgresql",
        statement=statement,
        parameters=parameters or {},
        parameter_types=parameter_types or {},
    )


async def test_execution_comparison_preserves_duplicates_and_optional_order(execution_url):
    async with PostgresExecutionEvaluator(execution_url) as evaluator:
        await evaluator.prepare(
            [
                _case("unordered", "SELECT value FROM items"),
                _case("ordered", "SELECT value FROM items ORDER BY value", ordered=True),
            ]
        )
        reversed_rows = _operation("SELECT value FROM items ORDER BY value DESC")
        assert (await evaluator.compare("unordered", [reversed_rows])).matched
        assert not (
            await evaluator.compare("unordered", [_operation("SELECT DISTINCT value FROM items")])
        ).matched
        assert not (await evaluator.compare("ordered", [reversed_rows])).matched


async def test_execution_uses_typed_parameters_and_blocks_writes(execution_url):
    case = GoldenCase.model_validate(
        {
            "id": "since",
            "question": "fixture",
            "category": "execution",
            "expect": {"status": "ok"},
            "reference": {
                "statement": "SELECT COUNT(*) FROM items WHERE happened_at >= :since",
                "parameters": {"since": "2026-10-02T00:00:00+09:00"},
                "parameter_types": {"since": "date-time"},
            },
        }
    )
    async with PostgresExecutionEvaluator(execution_url) as evaluator:
        await evaluator.prepare([case])
        same = await evaluator.compare(
            "since",
            [
                _operation(
                    "SELECT COUNT(*) FROM items WHERE happened_at >= :when",
                    {"when": "2026-10-02T00:00:00+09:00"},
                    {"when": "date-time"},
                )
            ],
        )
        assert same.matched and same.expected_row_count == same.actual_row_count == 1
        write = await evaluator.compare("since", [_operation("DELETE FROM items RETURNING value")])
        assert not write.matched and write.error is not None
        assert write.error.startswith("Generated SQL failed (")
        assert "DELETE" not in write.error


async def test_execution_limits_rows(execution_url):
    async with PostgresExecutionEvaluator(execution_url) as evaluator:
        await evaluator.prepare([_case("small", "SELECT value FROM items")])
        result = await evaluator.compare("small", [_operation("SELECT generate_series(1, 1001)")])
        assert result.error == "Generated SQL failed (_TooManyRows)."


async def test_execution_rejects_superuser_and_non_eval_database(database_url, execution_url):
    # execution_url creates sidewit_test_eval; connect to it as the superuser here.
    with pytest.raises(EvalSetupError, match="ending in _eval"):
        PostgresExecutionEvaluator(database_url)
    superuser_url = (
        make_url(database_url)
        .set(database="sidewit_test_eval")
        .render_as_string(hide_password=False)
    )
    with pytest.raises(EvalSetupError, match="must not be a superuser"):
        async with PostgresExecutionEvaluator(superuser_url):
            pass


def test_convert_binds_null_and_arrays_element_wise():
    assert _convert(None, "date-time") is None
    assert _convert(["2026-10-01T15:00:00Z"], "date-time[]") == [
        datetime(2026, 10, 1, 15, tzinfo=UTC)
    ]
    with pytest.raises(ValueError, match="must be a list"):
        _convert("coding", "string[]")


async def test_execution_binds_omitted_optional_inputs_and_arrays(execution_url):
    case = GoldenCase.model_validate(
        {
            "id": "optional",
            "question": "fixture",
            "category": "execution",
            "expect": {"status": "ok"},
            "reference": {
                "statement": (
                    "SELECT value FROM items WHERE (CAST(:v AS integer) IS NULL OR value = :v)"
                ),
                "parameters": {"v": None},
                "parameter_types": {"v": "integer"},
            },
        }
    )
    async with PostgresExecutionEvaluator(execution_url) as evaluator:
        await evaluator.prepare([case])
        both = _operation(
            "SELECT value FROM items WHERE value = ANY(:vs)", {"vs": [1, 2]}, {"vs": "integer[]"}
        )
        assert (await evaluator.compare("optional", [both])).matched
        one = _operation(
            "SELECT value FROM items WHERE value = ANY(:vs)", {"vs": [1]}, {"vs": "integer[]"}
        )
        assert not (await evaluator.compare("optional", [one])).matched


async def test_execution_pairs_plan_operations_with_references_in_any_order(execution_url):
    case = GoldenCase.model_validate(
        {
            "id": "plan",
            "question": "fixture",
            "category": "execution",
            "expect": {"status": "ok", "source": "plan", "steps": [{}, {}]},
            "references": [
                {"statement": "SELECT value FROM items WHERE value = 1"},
                {"statement": "SELECT COUNT(*) FROM items"},
            ],
        }
    )
    count = _operation("SELECT COUNT(*) FROM items")
    ones = _operation("SELECT value FROM items WHERE value = :v", {"v": 1}, {"v": "integer"})
    twos = _operation("SELECT value FROM items WHERE value = 2")
    async with PostgresExecutionEvaluator(execution_url) as evaluator:
        await evaluator.prepare([case])
        result = await evaluator.compare("plan", [count, ones])
        assert result.matched and result.unmatched_operations == 0
        assert (result.expected_row_count, result.actual_row_count) == (3, 3)
        wrong = await evaluator.compare("plan", [count, twos])
        assert not wrong.matched and wrong.unmatched_operations == 1
        short = await evaluator.compare("plan", [count])
        assert short.error == "Expected 2 operations, got 1."


async def test_execution_requires_a_reference_per_step(execution_url):
    case = GoldenCase.model_validate(
        {
            "id": "plan",
            "question": "fixture",
            "category": "execution",
            "expect": {"status": "ok", "source": "plan", "steps": [{}, {}]},
            "reference": {"statement": "SELECT 1"},
        }
    )
    async with PostgresExecutionEvaluator(execution_url) as evaluator:
        with pytest.raises(EvalSetupError, match="one reference per expected step"):
            await evaluator.prepare([case])


@pytest.mark.parametrize(
    ("statement", "names", "expected"),
    [
        ("SELECT :a", {"a"}, "SELECT :a"),
        ("SELECT ':a', ' :b'", {"a"}, "SELECT '\\:a', ' \\:b'"),
        ("SELECT 1 -- :a\n, :a", {"a"}, "SELECT 1 -- \\:a\n, :a"),
        ("SELECT /* :a */ :a", {"a"}, "SELECT /* \\:a */ :a"),
        ("SELECT $$ :a $$, :a", {"a"}, "SELECT $$ \\:a $$, :a"),
        ("SELECT :a::integer, x::text", {"a"}, "SELECT :a\\:\\:integer, x\\:\\:text"),
        ("SELECT E'\\\\:a', :a", {"a"}, "SELECT E'\\\\\\:a', :a"),
        ("SELECT :undeclared", {"a"}, "SELECT \\:undeclared"),
        ("SELECT :limit", {"limit"}, "SELECT :limit"),
    ],
)
def test_bindable_escapes_every_colon_but_declared_placeholders(statement, names, expected):
    assert _bindable(statement, names) == expected


async def test_execution_binds_only_real_placeholders(execution_url):
    async with PostgresExecutionEvaluator(execution_url) as evaluator:
        await evaluator.prepare(
            [_case("literal", "SELECT ' :v' AS note, value FROM items WHERE value = 1 -- :x")]
        )
        same = _operation(
            "SELECT ' :v' AS note, value FROM items /* :v */ WHERE value = :v::integer",
            {"v": 1},
            {"v": "integer"},
        )
        result = await evaluator.compare("literal", [same])
        assert result.error is None and result.matched
        other_literal = _operation("SELECT ':v' AS note, value FROM items WHERE value = 1")
        assert not (await evaluator.compare("literal", [other_literal])).matched


def test_rows_compare_numbers_exactly_unless_the_reference_opts_in():
    assert not _same_rows([(Decimal("1.3333"),)], [(Decimal("1.33"),)], ordered=False)
    assert _same_rows([(Decimal("1.3333"),)], [(Decimal("1.33"),)], False, places=2)
    assert _same_rows([(Decimal("1.3333"),)], [(1.3333333333333333,)], False, places=2)
    assert not _same_rows([(Decimal("1.3333"),)], [(Decimal("1.3"),)], False, places=2)
    # Half away from zero, like PostgreSQL's round(); the boolean marker stays separate.
    assert _same_rows([(Decimal("2.5"), -2.5)], [(3, -3)], True, places=0)
    assert not _same_rows([(True,)], [(1,)], False, places=0)
    # Column order and extra columns stay significant.
    assert not _same_rows([(1, "a")], [("a", 1)], ordered=False)
    assert not _same_rows([(1,)], [(1, "a")], ordered=False)


async def test_execution_decimal_places_tolerates_avg_precision_only(execution_url):
    def avg_case(case_id, places=None):
        reference = {"statement": "SELECT AVG(value) FROM items"}  # 4/3
        if places is not None:
            reference["decimal_places"] = places
        return GoldenCase.model_validate(
            {
                "id": case_id,
                "question": "fixture",
                "category": "execution",
                "expect": {"status": "ok"},
                "reference": reference,
            }
        )

    rounded = _operation("SELECT ROUND(AVG(value), 2) FROM items")
    double = _operation("SELECT CAST(AVG(value) AS double precision) FROM items")
    coarse = _operation("SELECT ROUND(AVG(value), 1) FROM items")
    wrong = _operation("SELECT AVG(value) FROM items WHERE value = 1")
    async with PostgresExecutionEvaluator(execution_url) as evaluator:
        await evaluator.prepare([avg_case("exact"), avg_case("two_places", 2)])
        assert not (await evaluator.compare("exact", [rounded])).matched
        assert (await evaluator.compare("two_places", [rounded])).matched
        assert (await evaluator.compare("two_places", [double])).matched
        assert not (await evaluator.compare("two_places", [coarse])).matched
        assert not (await evaluator.compare("two_places", [wrong])).matched


def test_execution_suite_has_new_cases_and_references():
    from pathlib import Path

    suite = load_suite(Path(__file__).resolve().parents[2] / "evals/execution-workshops")
    assert len(suite.cases) == 24
    assert all(case.expect.status == "ok" and case.reference for case in suite.cases)
