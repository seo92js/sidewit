"""Small intent DTO: SQL, joins, aggregate and fixed filters are not model outputs."""

import json
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from sidewit.domain.context import ContextDefinition, Rule, metric_conditions
from sidewit.domain.metric import MetricDefinition, field_for
from sidewit.domain.period import Period
from sidewit.generation.clarification import CLARIFICATION_INSTRUCTIONS, LLMClarification
from sidewit.generation.dto import LLMParameter, LLMPeriod, LLMPeriodBounds, LLMToolSuggestion
from sidewit.generation.periods import PERIOD_KINDS, PERIOD_LIMITS
from sidewit.generation.prompts import template

METRIC_PROMPT_VERSION = "metric_plan_v4"


class LLMHybridPlan(BaseModel):
    """One call decides the route: a registered metric (server-built SQL) or model-written SQL."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "ambiguous", "unanswerable"]
    reason: str | None
    clarifications: list[LLMClarification]
    route: Literal["metric", "sql"] | None
    metric_id: str | None
    date_field: str | None
    period: LLMPeriod | None
    statement: str | None
    parameters: list[LLMParameter]
    periods: list[LLMPeriodBounds]
    tool_suggestion: LLMToolSuggestion | None


class LLMMetricPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "ambiguous", "unanswerable"]
    reason: str | None
    clarifications: list[LLMClarification]
    metric_id: str | None
    date_field: str | None
    parameters: list[LLMParameter]
    period: LLMPeriod | None
    tool_suggestion: LLMToolSuggestion | None


def metric_prompt(
    definition: ContextDefinition,
    timezone: str,
    reference_time: datetime,
    metric_id: str | None,
    period: Period | None,
    date_field: str | None = None,
) -> str:
    context = {
        "metrics": [_metric_json(definition, m) for m in definition.metrics],
        "rules": [_rule_json(rule) for rule in definition.rules],
        "timezone": timezone,
        "reference_time": reference_time.isoformat(),
        "required_metric_id": metric_id,
        "required_date_field": date_field,
        "period_override": period.model_dump() if period else None,
    }
    return template(METRIC_PROMPT_VERSION).substitute(
        context_json=json.dumps(context, ensure_ascii=False),
        period_kinds=PERIOD_KINDS,
        period_limits=PERIOD_LIMITS,
        clarification_instructions=CLARIFICATION_INSTRUCTIONS,
    )


def _rule_json(rule: Rule) -> dict:
    data: dict = {"id": rule.id, "text": rule.text}
    if rule.condition is not None:
        data["condition"] = rule.condition.model_dump(mode="json")
    return data


def _metric_json(definition: ContextDefinition, metric: MetricDefinition) -> dict:
    """The contract as the server compiles it plus, for inputs on enum-like fields, the values
    they accept."""
    data = metric.model_dump(mode="json", by_alias=True)
    data["fixed_filters"] = [
        condition.model_dump(mode="json") for condition in metric_conditions(definition, metric)
    ]
    for item, param in zip(data["inputs"], metric.inputs, strict=True):
        field = field_for(definition, param.field)
        if field is not None and field.allowed_values:
            item["allowed_values"] = field.allowed_values
        if field is not None and field.known_values:
            item["known_values"] = field.known_values  # stored spellings; others may exist
        if field is not None and field.value_aliases:
            item["value_aliases"] = field.value_aliases  # user wording -> stored value
    data["time_field_descriptions"] = {
        ref: field.description
        for ref in metric.time_fields
        if (field := field_for(definition, ref)) is not None and field.description
    }
    return data
