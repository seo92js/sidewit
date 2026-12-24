"""Generate paths behind one interface (SPEC §6).

- SqlPlanner: the model writes parameterized SQL (Context without registered metrics).
- MetricPlanner: the model picks a registered metric, its inputs and a period; the server
  compiles the SQL from the developer-owned contract (metrics only).
- HybridPlanner: one call picks the route — a registered metric when one answers the whole
  question, otherwise model-written SQL that applies the metrics' definitions as rules.

A planner owns its prompt, provider DTO and conversion into a domain Operation. The provider
DTOs never leave this module and `service`.
"""

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from sidewit.domain.context import ContextDefinition
from sidewit.domain.dialect import Dialect
from sidewit.domain.issue import Issue
from sidewit.domain.metric import MetricBinding
from sidewit.domain.operation import SqlOperation
from sidewit.domain.period import Period
from sidewit.generation.clarification import ClarificationAnswer, LLMClarification
from sidewit.generation.dto import LLMGenerationOutput, LLMToolSuggestion
from sidewit.generation.metric_compiler import compile_plan
from sidewit.generation.metric_plan import (
    METRIC_PROMPT_VERSION,
    LLMHybridPlan,
    LLMMetricPlan,
    metric_prompt,
)
from sidewit.generation.parameters import convert_parameter
from sidewit.generation.periods import bind_periods
from sidewit.generation.prompt import (
    HYBRID_PROMPT_VERSION,
    PROMPT_VERSION,
    render_hybrid_prompt,
    render_repair_message,
    render_system_prompt,
)
from sidewit.validation.model_values import settle_model_values, with_warnings
from sidewit.validation.sql_validator import (
    CONTRACT_POLICY,
    ValidationResult,
    generate_policy,
    validate_sql_operation,
)


class InvalidGenerateRequest(Exception):
    """Structured request options that cannot apply to this Context (422 before any LLM call)."""


@dataclass(frozen=True)
class MetricOptions:
    """Caller choices that pin the request to registered metrics; each overrides the model.
    Any of them (or `require_metric`) disables model-written SQL for this request."""

    metric_id: str | None = None
    date_field: str | None = None
    period: Period | None = None
    require_metric: bool = False

    def any(self) -> bool:
        return (
            self.require_metric
            or self.metric_id is not None
            or self.date_field is not None
            or self.period is not None
        )


@dataclass(frozen=True)
class GenerationInput:
    question: str
    reference_time: datetime
    options: MetricOptions = field(default_factory=MetricOptions)
    clarification_answers: tuple[ClarificationAnswer, ...] = ()

    @property
    def intent(self) -> str:
        # Offered alternatives are not user choices and must not reach literal/date checks.
        return "\n".join([self.question, *(a.answer for a in self.clarification_answers)])


@dataclass
class Plan:
    """Result of converting an `ok` model output."""

    kind: Literal["ok", "ambiguous", "invalid"]
    operation: SqlOperation | None = None
    validation: ValidationResult | None = None
    binding: MetricBinding | None = None
    reason: str | None = None
    clarifications: list[LLMClarification] = field(default_factory=list)


class StatusOutput(Protocol):
    """Fields every planner DTO shares; the service handles non-ok answers through these."""

    status: Literal["ok", "ambiguous", "unanswerable"]
    reason: str | None
    clarifications: list[LLMClarification]
    tool_suggestion: LLMToolSuggestion | None

    def model_dump_json(self) -> str: ...


class Planner[O: BaseModel](Protocol):
    """`O` is the planner's provider DTO: requested from the provider as `output_schema`
    and passed back to `plan` for `ok` answers, and to `repair_message` when that plan is
    invalid. Planners keep no state between calls: one serves a plan's concurrent tasks."""

    prompt_version: str
    output_schema: type[O]

    def system_prompt(self) -> str: ...
    def plan(self, output: O) -> Plan: ...
    def repair_message(self, output: O, errors: list[Issue]) -> str: ...


def planner_for(
    definition: ContextDefinition,
    allow_generated_sql: bool,
    dialect: Dialect,
    timezone: str,
    request: GenerationInput,
) -> Planner[Any]:
    """Registered metrics first; model-written SQL only when the Context and the request allow
    it. Raises InvalidGenerateRequest for options that cannot apply."""
    args = (definition, dialect, timezone, request)
    if request.options.any():
        if not definition.metrics:
            raise InvalidGenerateRequest(
                "metric_id, date_field, period and require_metric need registered metrics."
            )
        _check_metric_options(definition, request.options)
        return MetricPlanner(*args)
    if not definition.metrics:
        return SqlPlanner(*args)
    return HybridPlanner(*args) if allow_generated_sql else MetricPlanner(*args)


def _check_metric_options(definition: ContextDefinition, options: MetricOptions) -> None:
    metric = None
    if options.metric_id is not None:
        metric = next((m for m in definition.metrics if m.id == options.metric_id), None)
        if metric is None:
            raise InvalidGenerateRequest("Choose a registered metric.")
    if options.date_field is not None and (
        metric is None or metric.time_field(options.date_field) is None
    ):
        raise InvalidGenerateRequest("date_field requires a metric_id and one of its time_fields.")
    # Known before any LLM call: no answer could apply the period, so every attempt would fail.
    candidates = [metric] if metric is not None else definition.metrics
    if options.period is not None and not any(m.time_fields for m in candidates):
        raise InvalidGenerateRequest("period requires a metric with time_fields.")


class _PlannerBase:
    """What every planner plans against: one Context, one request."""

    def __init__(
        self,
        definition: ContextDefinition,
        dialect: Dialect,
        timezone: str,
        request: GenerationInput,
    ) -> None:
        self.definition = definition
        self.dialect = dialect
        self.timezone = timezone
        self.request = request


class SqlPlanner(_PlannerBase):
    prompt_version = PROMPT_VERSION
    output_schema = LLMGenerationOutput

    def system_prompt(self) -> str:
        return render_system_prompt(
            self.definition, self.dialect, self.timezone, self.request.reference_time
        )

    def plan(self, output: LLMGenerationOutput) -> Plan:
        """Values that cannot be converted to their declared type are kept as-is for the
        Validator to reject; SQL is never rewritten."""
        parameters: dict[str, object] = {}
        parameter_types: dict[str, str] = {}
        duplicates: list[Issue] = []
        for param in output.parameters:
            if param.name in parameter_types:
                duplicates.append(
                    Issue(
                        code="duplicate_parameter",
                        message=f"Parameter '{param.name}' is listed more than once.",
                        ref=param.name,
                    )
                )
                continue
            parameters[param.name] = convert_parameter(param.value, param.type)
            parameter_types[param.name] = param.type
        periods = bind_periods(
            output.periods, parameter_types, self.request.reference_time, self.timezone
        )
        parameters.update(periods.values)

        statement = output.statement or ""
        parameters, value_warnings = settle_model_values(
            statement,
            self.dialect,
            self.definition,
            parameter_types,
            parameters,
            self.request.intent,
            wrote_statement=True,
        )
        operation = SqlOperation(
            dialect=self.dialect,
            statement=statement,
            parameters=parameters,
            parameter_types=parameter_types,
        )
        validation = with_warnings(
            validate_sql_operation(
                operation.statement,
                self.dialect,
                self.definition,
                operation.parameter_types,
                operation.parameters,
                replace(generate_policy(self.request.intent), period_parameters=periods.parameters),
            ),
            value_warnings,
        )
        if duplicates or periods.errors:
            validation = validation.model_copy(
                update={
                    "valid": False,
                    "errors": duplicates + periods.errors + validation.errors,
                }
            )
        return Plan(
            kind="ok" if validation.valid else "invalid",
            operation=operation,
            validation=validation,
        )

    def repair_message(self, output: LLMGenerationOutput, errors: list[Issue]) -> str:
        return render_repair_message(errors, self.definition, self.dialect)


class MetricPlanner(_PlannerBase):
    prompt_version = METRIC_PROMPT_VERSION
    output_schema = LLMMetricPlan

    def system_prompt(self) -> str:
        options = self.request.options
        return metric_prompt(
            self.definition,
            self.timezone,
            self.request.reference_time,
            options.metric_id,
            options.period,
            options.date_field,
        )

    def plan(self, output: LLMMetricPlan) -> Plan:
        options = self.request.options
        compiled = compile_plan(
            output,
            self.definition,
            self.request.reference_time,
            self.timezone,
            dialect=self.dialect,
            metric_id=options.metric_id,
            date_field=options.date_field,
            period_override=options.period,
        )
        if compiled.clarifications:
            return Plan(
                kind="ambiguous",
                reason="A date basis must be selected for this metric.",
                clarifications=compiled.clarifications,
            )
        if compiled.operation is None:
            validation = ValidationResult(
                valid=False, errors=compiled.errors or [], warnings=[], checks=["metric_contract"]
            )
            return Plan(kind="invalid", validation=validation, binding=compiled.binding)

        # The server built this SQL from the contract; re-check it structurally anyway. User
        # values are parameters by construction, so no request-literal check is needed.
        operation = compiled.operation
        parameters, value_warnings = settle_model_values(
            operation.statement,
            self.dialect,
            self.definition,
            operation.parameter_types,
            operation.parameters,
            self.request.intent,
        )
        operation = operation.model_copy(update={"parameters": parameters})
        validation = with_warnings(
            validate_sql_operation(
                operation.statement,
                self.dialect,
                self.definition,
                operation.parameter_types,
                operation.parameters,
                CONTRACT_POLICY,
            ),
            value_warnings,
        )
        validation = validation.model_copy(
            update={"checks": [*validation.checks, "metric_contract"]}
        )
        return Plan(
            kind="ok" if validation.valid else "invalid",
            operation=operation,
            validation=validation,
            binding=compiled.binding,
        )

    def repair_message(self, output: LLMMetricPlan, errors: list[Issue]) -> str:
        return _metric_repair_message(errors)


class HybridPlanner(_PlannerBase):
    """Routes each `ok` answer to the metric or SQL planner by the model's `route`. Both
    keep their own conversion and validation; a metric answer is contract-built SQL."""

    prompt_version = HYBRID_PROMPT_VERSION
    output_schema = LLMHybridPlan

    def __init__(
        self,
        definition: ContextDefinition,
        dialect: Dialect,
        timezone: str,
        request: GenerationInput,
    ) -> None:
        super().__init__(definition, dialect, timezone, request)
        self.sql = SqlPlanner(definition, dialect, timezone, request)
        self.metric = MetricPlanner(definition, dialect, timezone, request)

    def system_prompt(self) -> str:
        return render_hybrid_prompt(
            self.definition, self.dialect, self.timezone, self.request.reference_time
        )

    def plan(self, output: LLMHybridPlan) -> Plan:
        common = {
            "status": "ok",
            "reason": None,
            "clarifications": [],
            "parameters": output.parameters,
            "tool_suggestion": output.tool_suggestion,
        }
        misplaced = _misplaced_period(output)
        if misplaced is not None:
            return Plan(
                kind="invalid",
                validation=ValidationResult(
                    valid=False, errors=[misplaced], warnings=[], checks=[]
                ),
            )
        if output.route == "metric":
            return self.metric.plan(
                LLMMetricPlan(
                    **common,
                    metric_id=output.metric_id,
                    period=output.period,
                    date_field=output.date_field,
                )
            )
        if output.route == "sql":
            return self.sql.plan(
                LLMGenerationOutput(**common, statement=output.statement, periods=output.periods)
            )
        issue = Issue(
            code="route_missing",
            message="An ok answer must set route to 'metric' or 'sql'.",
            ref="route",
        )
        return Plan(
            kind="invalid",
            validation=ValidationResult(valid=False, errors=[issue], warnings=[], checks=[]),
        )

    def repair_message(self, output: LLMHybridPlan, errors: list[Issue]) -> str:
        if output.route is None or _misplaced_period(output) is not None:
            base = f"Your previous response failed validation: {_listed(errors)}"
        elif output.route == "metric":
            base = _metric_repair_message(errors)
        else:
            base = render_repair_message(errors, self.definition, self.dialect)
        return (
            base + " You may switch the route if a registered metric answers the whole "
            "question exactly, or if none does."
        )


def _metric_repair_message(errors: list[Issue]) -> str:
    return (
        "The metric plan failed validation. Return a corrected plan for the same "
        f"question; do not return SQL. Errors: {_listed(errors)}"
    )


def _listed(errors: list[Issue]) -> str:
    return "; ".join(f"{e.code}: {e.message}" for e in errors)


def _misplaced_period(output: LLMHybridPlan) -> Issue | None:
    """A period in the other route's field would be dropped silently, widening the result."""
    if output.route == "metric" and output.periods:
        message = "A metric answer sets `period`; `periods` must be empty."
    elif output.route == "sql" and (output.period is not None or output.date_field is not None):
        message = "A SQL answer uses `periods`; `period` and `date_field` must be null."
    else:
        return None
    return Issue(code="period_invalid", message=message, ref="periods")
