"""State shared by the validator's checks. `_Validator.__init__` (sql_validator.py) sets it,
except `analysis` and `value_analysis` (see below); each check module adds methods for one
concern."""

from typing import Any

from sqlglot import exp
from sqlglot.optimizer.scope import Scope

from sidewit.domain.context import ContextDefinition, ContextField, RegisteredConstant, Rule
from sidewit.domain.dialect import Dialect
from sidewit.domain.issue import Issue
from sidewit.domain.params import InputType
from sidewit.validation.comparisons import Comparison
from sidewit.validation.policy import ValidationPolicy
from sidewit.validation.sql_analysis import (
    FieldRef,
    SqlAnalysis,
)
from sidewit.validation.sql_values import ValueAnalysis

_MISSING = object()


class ValidatorBase:
    statement: str
    policy: ValidationPolicy
    context: ContextDefinition
    dialect: Dialect
    declared: dict[str, InputType]
    values: dict[str, Any] | None
    # Stored names per resource, and the field kinds value checks need.
    fields: dict[str, list[str]]
    string_fields: set[FieldRef]
    boolean_fields: set[FieldRef]
    text_fields: set[FieldRef]
    user_types: dict[FieldRef, tuple[str, str]]
    allowed: dict[FieldRef, list[Any]]
    enum_labels: dict[tuple[str, str], set[str]]
    known: dict[FieldRef, list[str]]
    required: dict[str, list[tuple[ContextField, Rule]]]
    constants: list[RegisteredConstant]
    constant_literals: set[int]
    parameter_allowed: dict[str, list[Any]]
    parameter_fields: dict[str, set[FieldRef]]
    parameter_nodes: dict[str, set[int]]
    relations: set[tuple[str | None, str | None]]
    comparisons: list[tuple[Scope, Comparison]]
    compared_text: list[tuple[exp.Expression, str]]
    # Not set by __init__: `_Validator._check` sets them, and runs the checks that read them only
    # if the whole analysis succeeds. Reading an unset one raises AttributeError, which
    # analyze_sql_operation reports as sql_analysis_error (fail closed), never as a pass.
    analysis: SqlAnalysis
    value_analysis: ValueAnalysis
    errors: list[Issue]
    warnings: list[Issue]
    checks: list[str]

    def _error(self, code: str, message: str, ref: str | None = None) -> None:
        self.errors.append(Issue(code=code, message=message, ref=ref))
