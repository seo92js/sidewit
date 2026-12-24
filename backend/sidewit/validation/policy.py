"""Validation policies and results (SPEC §7)."""

from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from typing import Any

from pydantic import BaseModel
from sqlglot import exp

from sidewit.domain.issue import Issue


@dataclass(frozen=True)
class ValidationPolicy:
    """Per-path rules on top of the structural checks (SPEC §7)."""

    # False for Generate: relative time must be resolved against reference_time into
    # parameter values, so results never depend on the database clock (SPEC §4).
    allow_relative_time: bool = True
    # Generate: the user's request. Literals it explicitly mentions must be parameters.
    request_text: str | None = None
    # False for Generate: a registered constant (Rule condition, metric fixed filter) must
    # stay a SQL literal; binding it to a parameter would make it caller-controlled.
    allow_constant_parameters: bool = True
    # (start, end) parameters the server filled from a period; each is a half-open bound.
    period_parameters: tuple[tuple[str, str], ...] = ()
    # Optional Tool inputs without a default: bound as null when omitted, so every use must
    # sit inside a null guard `(:x IS NULL OR <condition>)` (SPEC §7.5).
    nullable_parameters: frozenset[str] = frozenset()


DEFAULT_POLICY = ValidationPolicy()
# Model-written SQL without the request text (e.g. re-checking a stored operation).
GENERATE_POLICY = ValidationPolicy(allow_relative_time=False, allow_constant_parameters=False)
# SQL the server compiled from a metric contract. Its parameters are the contract's declared
# inputs, which may legitimately share a field with another metric's fixed filter.
CONTRACT_POLICY = ValidationPolicy(allow_relative_time=False)


def generate_policy(question: str) -> ValidationPolicy:
    return replace(GENERATE_POLICY, request_text=question)


class ValidationResult(BaseModel):
    valid: bool
    errors: list[Issue]
    warnings: list[Issue]
    checks: list[str]


@dataclass(frozen=True)
class OperationAnalysis:
    result: ValidationResult
    # Placeholder -> allowed values of the enum-like field(s) it is compared with (the
    # intersection when it is compared with several). Used to constrain Tool inputs.
    parameter_allowed: dict[str, list[Any]]
    # Placeholder -> fields it is compared with by (in)equality, its value reaching them
    # unchanged. Used to apply Context value aliases.
    parameter_fields: dict[str, set[tuple[str, str]]] = dataclass_field(default_factory=dict)
    # Placeholder -> how many of its occurrences are such comparisons.
    parameter_compared: dict[str, int] = dataclass_field(default_factory=dict)
    # String constants and string placeholders that have to match what a text field holds,
    # with that field. Used to report values the model made up.
    compared_text: list[tuple[exp.Expression, str]] = dataclass_field(default_factory=list)
