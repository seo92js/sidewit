"""Deterministic scoring of one generation against a golden case. No LLM, no SQL strings."""

import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from sidewit.domain.context import ContextDefinition
from sidewit.domain.operation import SqlOperation
from sidewit.domain.params import parse_date_time
from sidewit.eval.analysis import AnalysisError, Comparison, Parameter, SqlFacts, analyze
from sidewit.eval.cases import ConstraintExpectation, OperationExpectations
from sidewit.validation.sql_validator import (
    CONTRACT_POLICY,
    DEFAULT_POLICY,
    GENERATE_POLICY,
    validate_sql_operation,
)


class Failure(BaseModel):
    expectation: str
    detail: str


def score_operation(
    expect: OperationExpectations,
    operation: SqlOperation,
    context: ContextDefinition,
    timezone: str,
    source: str | None = None,
    tool: str | None = None,
    argument_sources: dict[str, str] | None = None,
) -> list[Failure]:
    """Failures of an `ok` operation against `expect` (empty list: the case passes).
    `source` is the API's provenance: SQL compiled from a metric contract is re-checked with
    the policy Generate used for it. `tool` and `argument_sources` describe a saved Tool step."""
    nulls = frozenset(name for name, value in operation.parameters.items() if value is None)
    if source == "tool":
        # An omitted optional input binds null; its uses must sit inside a null guard.
        policy = replace(DEFAULT_POLICY, nullable_parameters=nulls)
    else:
        policy = CONTRACT_POLICY if source == "metric" else GENERATE_POLICY
    validation = validate_sql_operation(
        operation.statement,
        operation.dialect,
        context,
        operation.parameter_types,
        operation.parameters,
        policy,
    )
    failures = [
        Failure(expectation="validity", detail=f"{error.code}: {error.message}")
        for error in validation.errors
    ]
    failures += _provenance_failures(expect, source, tool, argument_sources or {})
    try:
        facts = analyze(operation.statement, operation.dialect, context, nulls)
    except AnalysisError as e:
        return failures + [Failure(expectation="analysis", detail=str(e))]

    tz = ZoneInfo(timezone)
    values = operation.parameters

    def fail(expectation: str, detail: str) -> None:
        failures.append(Failure(expectation=expectation, detail=detail))

    if expect.resources is not None:
        expected = {r.lower() for r in expect.resources}
        if facts.resources != expected:
            fail(
                "resources",
                f"expected exactly {sorted(expected)}, referenced {sorted(facts.resources)}",
            )
    for ref in expect.fields:
        if ref.lower() not in facts.fields:
            fail("fields", f"{ref} is not referenced")
    for ref in expect.forbidden_fields:
        if ref.lower() in facts.fields:
            fail("forbidden_fields", f"{ref} must not be used")
    for a, b in expect.joins:
        if frozenset((a.lower(), b.lower())) not in facts.joins:
            fail("joins", f"no join {a} = {b}")
    for aggregate in expect.aggregates:
        if (
            aggregate.function,
            aggregate.field.lower(),
            aggregate.distinct,
        ) not in facts.aggregates:
            prefix = "DISTINCT " if aggregate.distinct else ""
            fail("aggregates", f"no {aggregate.function.upper()}({prefix}{aggregate.field})")
    for ref in expect.group_by:
        if ref.lower() not in facts.group_by:
            fail("group_by", f"{ref} is not grouped")
    for detail in _constraint_failures(expect.constraints, facts, values, tz):
        fail("constraints", detail)
    for param in expect.parameters:
        if not any(
            _same(param.value, actual, tz)
            and (param.type is None or operation.parameter_types.get(name) == param.type)
            and (param.name is None or name == param.name)
            for name, actual in values.items()
        ):
            typed = f" ({param.type})" if param.type else ""
            named = f" named {param.name}" if param.name else ""
            fail("parameters", f"no parameter{named} with value {param.value!r}{typed}")
    for forbidden in expect.forbidden_parameter_values:
        names = [
            n
            for n, v in values.items()
            if _same(forbidden, v, tz)
            or (isinstance(v, list) and any(_same(forbidden, item, tz) for item in v))
        ]
        if names:
            fail(
                "forbidden_parameter_values",
                f"{forbidden!r} must be a SQL literal, not parameter :{names[0]}",
            )
    for literal in expect.forbidden_literals:
        if any(_same_literal(literal, actual, tz) for actual in facts.literals):
            fail("forbidden_literals", f"{literal!r} must be a parameter, not a SQL literal")
    for construct in expect.forbidden_constructs:
        if construct in facts.constructs:
            fail("forbidden_constructs", f"{construct} is not allowed")
    return failures


def _provenance_failures(
    expect: OperationExpectations,
    source: str | None,
    tool: str | None,
    argument_sources: dict[str, str],
) -> list[Failure]:
    failures = []
    if expect.origin is not None and source != expect.origin:
        failures.append(
            Failure(expectation="origin", detail=f"expected {expect.origin}, got {source}")
        )
    if expect.tool is not None and (source != "tool" or tool != expect.tool):
        actual = f"saved Tool {tool}" if source == "tool" else source
        failures.append(Failure(expectation="tool", detail=f"expected {expect.tool}, got {actual}"))
    elif expect.tool is not None:
        for name, expected in expect.argument_sources.items():
            actual = argument_sources.get(name)
            if actual != expected:
                failures.append(
                    Failure(
                        expectation="argument_sources",
                        detail=f"{name}: expected {expected}, got {actual}",
                    )
                )
    return failures


_EXCLUDING = frozenset({"!=", "not in"})
_LIST_OF_ONE = {"=": "in", "!=": "not in"}


def _constraint_failures(
    constraints: list[ConstraintExpectation],
    facts: SqlFacts,
    values: dict[str, Any],
    tz: ZoneInfo,
) -> Iterator[str]:
    for expected in constraints:
        field = expected.field.lower()
        table = field.rpartition(".")[0]
        met = [
            any(_meets(expected, comparison, values, tz) for comparison in read.comparisons)
            for read in facts.reads
            if read.table == table
        ]
        if not any(met):
            yield f"no condition {_describe(expected)}"
        elif not all(met):
            yield f"not every part of the answer has the condition {_describe(expected)}"
        elif _excludes(expected):
            # Leaving out one value keeps all others. Whatever else tests the field drops rows
            # the question keeps, unless the case expects that test too.
            others = [
                _shown(test)
                for test in facts.tests
                if test.field == field
                and test.op != "is not null"
                and not any(_meets(other, test, values, tz) for other in constraints)
            ]
            if others:
                yield f"{_describe(expected)} is not the only test: {'; '.join(sorted(others))}"


def _excludes(expected: ConstraintExpectation) -> bool:
    """Whether it names what to leave out."""
    named = expected.value is not None or expected.parameter_value is not None or expected.parameter
    return named and set(expected.ops()) <= _EXCLUDING


def _meets(
    expected: ConstraintExpectation, found: Comparison, values: dict[str, Any], tz: ZoneInfo
) -> bool:
    ops, value = set(expected.ops()), expected.value
    if isinstance(value, bool) and found.op == "=" and ops <= _EXCLUDING:
        ops, value = {"="}, not value  # leaving out one boolean is asking for the other
    if found.field != expected.field.lower() or not ops & {found.op, _LIST_OF_ONE.get(found.op)}:
        return False
    if value is not None:
        # `IN (a, b)` is not `= a`: every listed operand must be the expected value.
        return all(_same(value, operand, tz) for operand in found.operands)
    if expected.parameter_value is None and not expected.parameter:
        return True
    # A list of several parameters stands for none of them.
    bound = [
        values[o.name] for o in found.operands if isinstance(o, Parameter) and o.name in values
    ]
    return len(bound) == len(found.operands) == 1 and (
        expected.parameter_value is None or _same(expected.parameter_value, bound[0], tz)
    )


def _shown(test: Comparison) -> str:
    if test.op == "other":
        return f"{test.field} is used in another condition"
    operands = []
    for operand in test.operands:
        if isinstance(operand, Parameter):
            operands.append(f":{operand.name}")
        elif operand is None:
            operands.append("an expression")
        else:
            operands.append(repr(operand) if isinstance(operand, str) else str(operand))
    return f"{test.field} {test.op} {', '.join(operands)}".rstrip()


def _describe(constraint: ConstraintExpectation) -> str:
    ops = " or ".join(constraint.ops())
    if constraint.value is not None:
        target = repr(constraint.value)
    elif constraint.parameter_value is not None:
        target = f"a parameter bound to {constraint.parameter_value!r}"
    elif constraint.parameter:
        target = "a parameter"
    else:
        target = "anything"
    return f"{constraint.field} {ops} {target}"


def _same(expected: Any, actual: Any, tz: ZoneInfo) -> bool:
    """Equality that ignores representation: instants for dates/date-times (a bare date is
    midnight in the context timezone), numeric value for numbers, otherwise exact."""
    if isinstance(expected, bool) or isinstance(actual, bool):
        return type(expected) is type(actual) and expected == actual
    if expected is None or actual is None:
        return expected is actual
    if isinstance(expected, list) or isinstance(actual, list):
        # Array inputs: the same elements in any order.
        if not (isinstance(expected, list) and isinstance(actual, list)):
            return False
        if len(expected) != len(actual):
            return False
        remaining = list(actual)
        for item in expected:
            match = next((i for i, other in enumerate(remaining) if _same(item, other, tz)), None)
            if match is None:
                return False
            remaining.pop(match)
        return True
    expected_instant, actual_instant = _instant(expected, tz), _instant(actual, tz)
    if expected_instant is not None or actual_instant is not None:
        return expected_instant == actual_instant
    # Numerically only when one side is a number: PostgreSQL reads '007' as 7 against a
    # number, but the strings '007' and '7' differ.
    if not (isinstance(expected, str) and isinstance(actual, str)):
        expected_number, actual_number = _number(expected), _number(actual)
        if expected_number is not None and actual_number is not None:
            return expected_number == actual_number
    return str(expected) == str(actual)


def _same_literal(forbidden: str, actual: Any, tz: ZoneInfo) -> bool:
    """`forbidden_literals` entries are strings; a numeric one also matches a quoted number
    PostgreSQL reads as the same value (`'2500.0'`, `' 02500'`)."""
    if _same(forbidden, actual, tz):
        return True
    number, other = _number(forbidden), _number(actual)
    return number is not None and other is not None and number == other


_LOCAL_TIME = re.compile(r"\d{4}-\d{2}-\d{2}(?:[Tt ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?)?")


def _instant(value: Any, tz: ZoneInfo) -> datetime | None:
    """A date-time; without an offset, and for a date (its midnight), in the Context timezone."""
    if not isinstance(value, str):
        return None
    if (instant := parse_date_time(value)) is not None:
        return instant
    if not _LOCAL_TIME.fullmatch(value):
        return None
    try:
        return datetime.fromisoformat(value).replace(tzinfo=tz)
    except ValueError:
        return None


def _number(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int | float | str):
        try:
            number = Decimal(str(value))
            return number if number.is_finite() else None
        except InvalidOperation:
            return None
    return None
