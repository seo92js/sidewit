"""Optional execution-result oracle for isolated, read-only PostgreSQL eval databases.

This module is imported only by the evaluation CLI's --execution-url path. Sidewit's API
does not import it or acquire a database connection.
"""

from collections import Counter
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import permutations
from typing import Any

import asyncpg
from sqlalchemy import BigInteger, Boolean, Date, DateTime, Numeric, Text, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from sidewit.domain.operation import SqlOperation
from sidewit.domain.params import InputType, element_type, is_array_type
from sidewit.eval.cases import GoldenCase
from sidewit.eval.runner import EvalSetupError, ExecutionComparison

_MAX_ROWS = 1000
_PARAM_TYPES = {
    "string": Text(),
    "integer": BigInteger(),
    "number": Numeric(),
    "boolean": Boolean(),
    "date": Date(),
    "date-time": DateTime(timezone=True),
}


class _TooManyRows(Exception):
    pass


class PostgresExecutionEvaluator:
    def __init__(self, dsn: str, timezone: str = "UTC"):
        try:
            url = make_url(dsn)
        except (ArgumentError, ValueError) as e:
            raise EvalSetupError("Execution URL is malformed.") from e
        if url.drivername != "postgresql+asyncpg" or not (url.database or "").endswith("_eval"):
            raise EvalSetupError(
                "Execution URL must use postgresql+asyncpg and a database ending in _eval."
            )
        self._url = url
        # SQL runs once per session TimeZone: the Context's and UTC. A `date` compared with a
        # timestamptz, date_trunc and ::date read the session TimeZone, which the application
        # running the SQL chooses, so a correct answer must not depend on it (SPEC §4: bind
        # timestamps as date-time with an offset).
        self._timezones = list(dict.fromkeys([timezone, "UTC"]))
        self._engine: AsyncEngine | None = None
        # Per case: (rows, ordered) for each reference, in expected-step order.
        self._expected: dict[str, list[tuple[list[tuple[Any, ...]], bool]]] = {}

    async def __aenter__(self):
        self._engine = create_async_engine(self._url, poolclass=NullPool)
        try:
            async with self._engine.connect() as conn:
                superuser = await conn.scalar(text("SELECT current_setting('is_superuser')"))
                if superuser != "off":
                    raise EvalSetupError("Execution database role must not be a superuser.")
                for timezone in self._timezones:
                    try:
                        await conn.execute(
                            text("SELECT set_config('TimeZone', :tz, true)"), {"tz": timezone}
                        )
                    except SQLAlchemyError as e:  # Python and PostgreSQL zone data differ
                        raise EvalSetupError(
                            f"Execution database does not know the timezone {timezone}."
                        ) from e
        except EvalSetupError:
            await self._engine.dispose()
            raise
        except SQLAlchemyError as e:
            await self._engine.dispose()
            raise EvalSetupError(f"Execution database is unavailable ({type(e).__name__}).") from e
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._engine is not None:
            await self._engine.dispose()

    async def prepare(self, cases: list[GoldenCase]) -> None:
        for case in cases:
            if case.expect.status != "ok":
                continue
            references = case.reference_answers()
            if not references:
                raise EvalSetupError(
                    f"Case {case.id} needs reference SQL for execution evaluation."
                )
            if len(references) != len(case.expect.steps or [None]):
                raise EvalSetupError(f"Case {case.id} needs one reference per expected step.")
            expected = []
            for reference in references:
                try:
                    results = [
                        await self._rows(
                            reference.statement,
                            reference.parameters,
                            reference.parameter_types,
                            timezone,
                        )
                        for timezone in self._timezones
                    ]
                except (SQLAlchemyError, asyncpg.PostgresError, _TooManyRows, ValueError) as e:
                    raise EvalSetupError(
                        f"Reference SQL for {case.id} failed ({type(e).__name__})."
                    ) from e
                rows = results[0]
                if not all(_same_rows(rows, other, reference.ordered) for other in results):
                    raise EvalSetupError(
                        f"Reference SQL for {case.id} depends on the session TimeZone; bind "
                        "timestamps as date-time with an offset."
                    )
                expected.append((rows, reference.ordered))
            self._expected[case.id] = expected

    async def compare(self, case_id: str, operations: list[SqlOperation]) -> ExecutionComparison:
        """Matches when the operations' rows can be paired one-to-one with the references'
        rows. Independent plan steps have no required order."""
        expected = self._expected[case_id]
        expected_count = sum(len(rows) for rows, _ in expected)
        if len(operations) != len(expected):
            return ExecutionComparison(
                matched=False,
                expected_row_count=expected_count,
                error=f"Expected {len(expected)} operations, got {len(operations)}.",
            )
        # Per session TimeZone, the Context's first: each operation's rows.
        actual: list[list[list[tuple[Any, ...]]]] = []
        for timezone in self._timezones:
            rows_by_operation = []
            for operation in operations:
                try:
                    rows_by_operation.append(
                        await self._rows(
                            operation.statement,
                            operation.parameters,
                            operation.parameter_types,
                            timezone,
                        )
                    )
                except (SQLAlchemyError, asyncpg.PostgresError, _TooManyRows, ValueError) as e:
                    return ExecutionComparison(
                        matched=False,
                        expected_row_count=expected_count,
                        error=f"Generated SQL failed ({type(e).__name__}).",
                    )
            actual.append(rows_by_operation)
        unmatched = [_unmatched(expected, rows) for rows in actual]
        error = None
        if unmatched[0] == 0 and any(unmatched):
            error = (
                f"Rows match under the {self._timezones[0]} session TimeZone but not under "
                "UTC; bind timestamps as date-time with an offset."
            )
        return ExecutionComparison(
            matched=not any(unmatched),
            expected_row_count=expected_count,
            actual_row_count=sum(len(rows) for rows in actual[0]),
            error=error,
            unmatched_operations=unmatched[0] if len(expected) > 1 else None,
        )

    async def _rows(
        self,
        statement: str,
        parameters: dict[str, Any],
        parameter_types: dict[str, InputType],
        timezone: str,
    ) -> list[tuple[Any, ...]]:
        assert self._engine is not None
        if parameters.keys() != parameter_types.keys():
            raise ValueError("Parameter values and types differ.")
        bound = text(statement).bindparams(
            *(bindparam(name, type_=_sql_type(kind)) for name, kind in parameter_types.items())
        )
        values = {
            name: _convert(value, parameter_types[name]) for name, value in parameters.items()
        }
        async with self._engine.connect() as conn:
            async with conn.begin():
                await conn.execute(text("SET TRANSACTION READ ONLY"))
                await conn.execute(text("SET LOCAL statement_timeout = '5s'"))
                await conn.execute(
                    text("SELECT set_config('TimeZone', :tz, true)"), {"tz": timezone}
                )
                return await _limited_rows(conn, bound, values)


async def _limited_rows(conn: AsyncConnection, statement: Any, values: dict) -> list[tuple]:
    rows = []
    async with conn.stream(statement, values) as result:
        async for row in result:
            rows.append(tuple(row))
            if len(rows) > _MAX_ROWS:
                raise _TooManyRows
    return rows


def _unmatched(
    expected: list[tuple[list[tuple[Any, ...]], bool]], actual: list[list[tuple[Any, ...]]]
) -> int:
    """References no operation reproduces, under the best one-to-one pairing (at most 5!)."""
    same = [[_same_rows(rows, other, ordered) for other in actual] for rows, ordered in expected]
    return min(
        sum(not same[i][j] for i, j in enumerate(order))
        for order in permutations(range(len(actual)))
    )


def _sql_type(kind: InputType) -> Any:
    scalar = _PARAM_TYPES[element_type(kind)]
    return ARRAY(scalar) if is_array_type(kind) else scalar


def _convert(value: Any, kind: InputType) -> Any:
    if value is None:
        return None  # an omitted optional input
    if is_array_type(kind):
        if not isinstance(value, list):
            raise ValueError("Array parameter value must be a list.")
        item = element_type(kind)
        return [_convert(element, item) for element in value]
    if kind == "date":
        return date.fromisoformat(value)
    if kind == "date-time":
        # Sidewit accepts lowercase t/z (RFC 3339); fromisoformat rejects a lowercase z.
        return datetime.fromisoformat(value.upper())
    if kind == "number":
        return Decimal(str(value))
    return value


def _same_rows(expected: list[tuple], actual: list[tuple], ordered: bool) -> bool:
    left = [_normalize_row(row) for row in expected]
    right = [_normalize_row(row) for row in actual]
    return left == right if ordered else Counter(left) == Counter(right)


def _normalize_row(row: tuple[Any, ...]) -> tuple[Any, ...]:
    return tuple(_normalize(value) for value in row)


def _normalize(value: Any) -> Any:
    if isinstance(value, bool):
        return ("boolean", value)  # True == 1 == Decimal(1) in Python, not in SQL results
    if isinstance(value, int | float | Decimal):
        return Decimal(str(value))
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value
    if isinstance(value, list | tuple):
        return tuple(_normalize(item) for item in value)
    if isinstance(value, dict):
        return tuple(sorted((key, _normalize(item)) for key, item in value.items()))
    return value
