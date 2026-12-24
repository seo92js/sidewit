"""Structural validation of SQL operations (SPEC §7).

Deterministic and static: no database, no LLM. It guarantees structure only — syntax,
statement policy, resource/field existence and the parameter contract. It does NOT check
whether metric definitions or Business Rules were applied, except Rule conditions that always
apply. Invalid SQL is reported, never rewritten.

Entry points live here; policies and results in `policy.py`; the checks in `checks/`, one
module per concern: `structure` (syntax, statement policy, resources, fields, relations),
`values` (allowed values, known values, registered constants), `required_conditions`,
`parameters` (parameter contract, null guards, arrays, placeholder safety) and
`relative_time`. `_Validator` combines them over the state declared in `checks/base.py`.
"""

import logging
from dataclasses import replace
from typing import Any

from sqlglot import exp
from sqlglot.optimizer.scope import Scope

from sidewit.domain.context import ContextDefinition, ContextField, Rule, registered_constants
from sidewit.domain.dialect import Dialect, holds_text, user_type_identity
from sidewit.domain.issue import Issue
from sidewit.domain.metric import field_type
from sidewit.domain.params import (
    InputType,
    valid_json_unicode,
)
from sidewit.sql import COMPLEXITY_MESSAGE, Query, SqlComplexityError
from sidewit.validation.checks.base import ValidatorBase
from sidewit.validation.checks.parameters import ParameterChecks
from sidewit.validation.checks.relative_time import RelativeTimeChecks, is_current_time
from sidewit.validation.checks.required_conditions import RequiredConditionChecks
from sidewit.validation.checks.structure import StructureChecks
from sidewit.validation.comparisons import (
    Comparison,
    scope_comparisons,
)
from sidewit.validation.functions import function_issues
from sidewit.validation.periods import period_usage_issues
from sidewit.validation.policy import (
    CONTRACT_POLICY,
    DEFAULT_POLICY,
    GENERATE_POLICY,
    OperationAnalysis,
    ValidationPolicy,
    ValidationResult,
    generate_policy,
)
from sidewit.validation.request_literals import request_literal_issues
from sidewit.validation.sql_analysis import (
    FieldRef,
    SqlAnalysis,
    SqlAnalysisError,
)
from sidewit.validation.sql_values import ValueAnalysis

log = logging.getLogger(__name__)
UNEXPECTED_MESSAGE = "Sidewit could not analyze this SQL. Rewrite it with simpler constructs."

__all__ = [
    "CONTRACT_POLICY",
    "DEFAULT_POLICY",
    "GENERATE_POLICY",
    "OperationAnalysis",
    "ValidationPolicy",
    "ValidationResult",
    "allowed_values_by_parameter",
    "analyze_sql_operation",
    "generate_policy",
    "is_current_time",
    "parameter_value_issues",
    "validate_sql_operation",
]


def validate_sql_operation(
    statement: str,
    dialect: Dialect,
    context: ContextDefinition,
    declared_params: dict[str, InputType],
    values: dict[str, Any] | None = None,
    policy: ValidationPolicy = DEFAULT_POLICY,
) -> ValidationResult:
    return analyze_sql_operation(
        statement, dialect, context, declared_params, values, policy
    ).result


def analyze_sql_operation(
    statement: str,
    dialect: Dialect,
    context: ContextDefinition,
    declared_params: dict[str, InputType],
    values: dict[str, Any] | None = None,
    policy: ValidationPolicy = DEFAULT_POLICY,
) -> OperationAnalysis:
    """validate_sql_operation plus what the same pass learned about the parameters."""
    if not valid_json_unicode(declared_params) or not valid_json_unicode(values):
        # Reject before diagnostics can copy an unencodable key into an Issue's message/ref.
        return OperationAnalysis(
            ValidationResult(
                valid=False,
                errors=[
                    Issue(
                        code="parameter_type_mismatch",
                        message="Parameter names and values must contain valid Unicode.",
                    )
                ],
                warnings=[],
                checks=["parameters"],
            ),
            {},
        )
    try:
        validator = _Validator(statement, dialect, context, declared_params, values, policy)
        result = validator.run()
        return OperationAnalysis(
            result,
            validator.parameter_allowed,
            validator.parameter_fields,
            {name: len(nodes) for name, nodes in validator.parameter_nodes.items()},
            validator.compared_text,
        )
    except (RecursionError, SqlComplexityError):
        # Includes type parsing and lineage analysis, not just the initial SQL parse.
        return _analysis_failed(COMPLEXITY_MESSAGE)
    except Exception:
        # Fail closed: SQL the checks cannot handle is invalid, never a crash. Every caller
        # (save, invoke, /validate and Generate's repair loop) then sees an ordinary issue.
        log.error("SQL validation failed unexpectedly", exc_info=True)
        return _analysis_failed(UNEXPECTED_MESSAGE)


def _analysis_failed(message: str) -> OperationAnalysis:
    return OperationAnalysis(
        ValidationResult(
            valid=False,
            errors=[Issue(code="sql_analysis_error", message=message)],
            warnings=[],
            checks=["syntax"],
        ),
        {},
    )


def allowed_values_by_parameter(
    statement: str,
    dialect: Dialect,
    context: ContextDefinition,
    declared: dict[str, InputType] | None = None,
) -> dict[str, list[Any]]:
    """Placeholders compared with an enum-like field, mapped to its allowed values (used to
    constrain Tool inputs). Empty when the statement does not parse. Pass the declared types:
    a cast such as CAST(:s AS text) preserves the value only for a string input, so an
    undeclared placeholder behind a cast gets no enum."""
    return analyze_sql_operation(statement, dialect, context, declared or {}).parameter_allowed


def parameter_value_issues(
    statement: str,
    dialect: Dialect,
    context: ContextDefinition,
    declared: dict[str, InputType],
    values: dict[str, Any],
    period_parameters: tuple[tuple[str, str], ...] = (),
    nullable_parameters: frozenset[str] = frozenset(),
) -> list[Issue]:
    """Check actual inputs with the same rules as /validate.

    The caller has already validated the saved statement and its Context version, so only
    input-dependent failures from this pass apply to invocation.
    """
    policy = replace(
        DEFAULT_POLICY,
        period_parameters=period_parameters,
        nullable_parameters=nullable_parameters,
    )
    result = validate_sql_operation(statement, dialect, context, declared, values, policy)
    return [
        issue
        for issue in result.errors
        if issue.code
        in {
            "value_not_allowed",
            "value_unverifiable",
            "parameter_type_mismatch",
            "sql_analysis_error",
            "period_bound_misused",
        }
    ]


class _Validator(
    StructureChecks, RequiredConditionChecks, ParameterChecks, RelativeTimeChecks, ValidatorBase
):
    def __init__(
        self,
        statement: str,
        dialect: Dialect,
        context: ContextDefinition,
        declared_params: dict[str, InputType],
        values: dict[str, Any] | None,
        policy: ValidationPolicy,
    ) -> None:
        self.statement = statement
        self.policy = policy
        self.context = context
        self.dialect = dialect
        self.declared = declared_params
        self.values = values
        # Stored names; the AST is normalized the same way, so names compare exactly.
        self.fields: dict[str, list[str]] = {
            r.name: [f.name for f in r.fields] for r in context.resources
        }
        self.string_fields: set[FieldRef] = {
            (r.name, f.name)
            for r in context.resources
            for f in r.fields
            if field_type(f) == "string"
        }
        self.boolean_fields: set[FieldRef] = {
            (r.name, f.name)
            for r in context.resources
            for f in r.fields
            if field_type(f) == "boolean"
        }
        self.text_fields: set[FieldRef] = {
            (r.name, f.name) for r in context.resources for f in r.fields if holds_text(f.type)
        }
        # Fields of a user-defined (enum) type: a cast to that same type keeps the value.
        self.user_types: dict[FieldRef, tuple[str, str]] = {
            (r.name, f.name): identity
            for r in context.resources
            for f in r.fields
            if (identity := user_type_identity(f.type)) is not None
        }
        # (resource, field) -> declared allowed values (enum-like fields only).
        self.allowed: dict[FieldRef, list[Any]] = {
            (r.name, f.name): f.allowed_values
            for r in context.resources
            for f in r.fields
            if f.allowed_values
        }
        self.enum_labels: dict[tuple[str, str], set[str]] = {}
        for ref, identity in self.user_types.items():
            labels = self.allowed.get(ref, [])
            if labels and all(isinstance(v, str) for v in labels):
                self.enum_labels.setdefault(identity, set()).update(labels)
        self.constants = registered_constants(context)
        # Literal nodes equal to a registered constant on their field (not request values).
        self.constant_literals: set[int] = set()
        # placeholder -> allowed values of the enum-like field it is compared with.
        self.parameter_allowed: dict[str, list[Any]] = {}
        self.parameter_fields: dict[str, set[FieldRef]] = {}
        self.parameter_nodes: dict[str, set[int]] = {}
        # (resource, field) -> known stored values of a text field (not exhaustive).
        self.known: dict[FieldRef, list[str]] = {
            (r.name, f.name): f.known_values
            for r in context.resources
            for f in r.fields
            if f.known_values
        }
        # Resource name -> the fields and rules whose conditions always apply to it.
        self.required: dict[str, list[tuple[ContextField, Rule]]] = {}
        for rule in context.rules:
            found = context.find_field(rule.condition.field) if rule.condition else None
            if rule.always and found is not None:
                self.required.setdefault(found[0].name, []).append((found[1], rule))
        self.relations: set[tuple[str | None, str | None]] = set()
        for relation in context.relations:
            a, b = context.canonical_ref(relation.from_), context.canonical_ref(relation.to)
            self.relations |= {(a, b), (b, a)}
        self.comparisons: list[tuple[Scope, Comparison]] = []
        self.compared_text: list[tuple[exp.Expression, str]] = []
        self.errors: list[Issue] = []
        self.warnings: list[Issue] = []
        self.checks: list[str] = []

    def run(self) -> ValidationResult:
        query = self._parse()
        if query is not None:
            self._check(query)
        return ValidationResult(
            valid=not self.errors,
            errors=_dedupe(self.errors),
            warnings=_dedupe(self.warnings),
            checks=self.checks,
        )

    def _check(self, query: Query) -> None:
        """Checks that need name resolution are skipped when the analysis fails; the others
        (parameters, placeholders, relative time) still run."""
        ast = query.tree
        self.checks.append("functions")
        self.errors += function_issues(query, self.context.sql_extensions)
        comparisons = None
        try:
            self.analysis = SqlAnalysis(ast, self.fields, self.string_fields, self.user_types)
            scopes = self.analysis.scopes
            self._check_resources(ast)
            self._check_fields(scopes)
            self._check_relations(scopes)
            self.comparisons = scope_comparisons(self.analysis)
            self.value_analysis = ValueAnalysis(self.analysis)
            comparisons = list(self._field_comparisons())
            self.compared_text = list(self._compared_text())
        except SqlAnalysisError as e:
            self._error("sql_analysis_error", str(e))
        self._check_parameters(query)
        if self.policy.period_parameters:
            self.checks.append("periods")
            self.errors += period_usage_issues(ast, self.policy.period_parameters)
        if comparisons is not None:
            self._check_allowed_values(comparisons)
            self._check_constants(comparisons)
            self._check_required_conditions(ast)
            self._check_known_values(comparisons)
        elif self.allowed or (self.constants and not self.policy.allow_constant_parameters):
            self._error(
                "value_unverifiable", "Required Context value policies could not be analyzed."
            )
        self._check_placeholder_safety(ast)
        if not self.policy.allow_relative_time:
            self._check_relative_time(ast, analyzed=comparisons is not None)
        # Text matching is only meaningful on structurally valid SQL.
        if self.policy.request_text is not None and not self.errors:
            self.checks.append("request_literals")
            self.errors += request_literal_issues(
                self._data_literals(),
                self.context,
                self.policy.request_text,
                self.constant_literals,
            )


def _dedupe(issues: list[Issue]) -> list[Issue]:
    seen: set[tuple[str, str | None, str]] = set()
    unique: list[Issue] = []
    for issue in issues:
        key = (issue.code, issue.ref, issue.message)
        if key not in seen:
            seen.add(key)
            unique.append(issue)
    return unique
