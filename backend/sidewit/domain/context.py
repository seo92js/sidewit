import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sidewit.domain.issue import Issue
from sidewit.domain.metric import (
    Comparison,
    FixedCondition,
    MetricDefinition,
    field_type,
    fixed_value_problem,
    metric_issues,
)
from sidewit.domain.params import value_matches_type

NAME_PATTERN = r"^[^.\s]+$"
REF_PATTERN = r"^[^.\s]+\.[^.\s]+$"

ScalarValue = str | int | float | bool
MAX_KNOWN_VALUES = 200
# Request bounds: a display name, and a resource.field reference (generous for quoted names).
MAX_CONTEXT_NAME = 200
MAX_FIELD_REF = 512
MAX_VALUE_ALIASES = 200


class ContextField(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    name: str = Field(pattern=NAME_PATTERN)
    type: str = Field(min_length=1)
    description: str | None = None
    primary_key: bool = False
    nullable: bool = True
    # The complete set of values this field holds (an enum, a CHECK list, or a code column
    # declared by the developer). Empty: unrestricted. Values compared with the field must be
    # one of these, spelled exactly.
    allowed_values: list[ScalarValue] = []
    # Values the text field is known to hold, spelled as stored; others may exist. Shown to
    # the model so it binds stored spellings; an unlisted value only warns.
    known_values: list[str] = Field(default=[], max_length=MAX_KNOWN_VALUES)
    # User wording -> stored value (e.g. "AI 입문 워크숍" -> "AI 입문", "취소" -> "CANCELLED").
    # Values the model binds that match an alias are replaced with its stored value.
    value_aliases: dict[str, str] = Field(default={}, max_length=MAX_VALUE_ALIASES)


def value_key(value: str) -> str:
    """How aliases match: Unicode-width, case and whitespace insensitive."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value)).strip().casefold()


class Resource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=NAME_PATTERN)
    description: str | None = None
    fields: list[ContextField] = []


class Relation(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: str = Field(alias="from", pattern=REF_PATTERN)
    to: str = Field(pattern=REF_PATTERN)


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    # Prose for the model.
    text: str = Field(min_length=1)
    # Optional machine-readable form of the rule's constant, enforced by the server
    # (constant_as_parameter). Prose-only rules guide generation but are not enforced.
    condition: FixedCondition | None = None
    # Whether every SELECT that reads the condition's resource needs it, as if SQL could only
    # read a view with it (required_condition_missing).
    always: bool = False


class ContextDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resources: list[Resource] = []
    relations: list[Relation] = []
    rules: list[Rule] = []
    metrics: list[MetricDefinition] = []
    sql_extensions: list[Literal["postgis"]] = Field(default_factory=list, max_length=1)

    def find_resource(self, name: str) -> Resource | None:
        key = name.lower()
        return next((r for r in self.resources if r.name.lower() == key), None)

    def find_field(self, ref: str) -> tuple[Resource, ContextField] | None:
        """Case-insensitive lookup of `resource.field`."""
        resource_name, _, field_name = ref.partition(".")
        resource = self.find_resource(resource_name)
        if resource is None:
            return None
        key = field_name.lower()
        field = next((f for f in resource.fields if f.name.lower() == key), None)
        return None if field is None else (resource, field)

    def has_field(self, ref: str) -> bool:
        return self.find_field(ref) is not None

    def canonical_ref(self, ref: str) -> str | None:
        """`resource.field` spelled as stored."""
        found = self.find_field(ref)
        return None if found is None else f"{found[0].name}.{found[1].name}"

    def to_json(self) -> dict:
        return self.model_dump(mode="json", by_alias=True)


def definition_issues(definition: ContextDefinition) -> list[Issue]:
    """Integrity checks that Pydantic field validation cannot express. Names compare
    case-insensitively."""
    issues: list[Issue] = []

    seen_resources: set[str] = set()
    for resource in definition.resources:
        key = resource.name.lower()
        if key in seen_resources:
            issues.append(
                Issue(
                    code="duplicate_resource",
                    message=f"Resource '{resource.name}' is defined more than once.",
                    ref=resource.name,
                )
            )
        seen_resources.add(key)

        seen_fields: set[str] = set()
        for field in resource.fields:
            field_key = field.name.lower()
            if field_key in seen_fields:
                ref = f"{resource.name}.{field.name}"
                issues.append(
                    Issue(
                        code="duplicate_field",
                        message=f"Field '{ref}' is defined more than once.",
                        ref=ref,
                    )
                )
            seen_fields.add(field_key)

    for relation in definition.relations:
        for ref in (relation.from_, relation.to):
            if not definition.has_field(ref):
                issues.append(
                    Issue(
                        code="unknown_relation_endpoint",
                        message=f"Relation endpoint '{ref}' does not exist in the context.",
                        ref=ref,
                    )
                )

    seen_rules: set[str] = set()
    for rule in definition.rules:
        issues += _rule_condition_issues(definition, rule)
        if rule.id in seen_rules:
            issues.append(
                Issue(
                    code="duplicate_rule_id",
                    message=f"Rule id '{rule.id}' is used more than once.",
                    ref=rule.id,
                )
            )
        seen_rules.add(rule.id)

    for resource in definition.resources:
        for field in resource.fields:
            issues += allowed_value_issues(resource, field)
            issues += value_hint_issues(resource, field)

    return issues + metric_issues(definition)


def allowed_value_issues(resource: Resource, field: ContextField) -> list[Issue]:
    ref = f"{resource.name}.{field.name}"
    values = field.allowed_values
    issues: list[Issue] = []
    if len({repr(v) for v in values}) != len(values):
        issues.append(
            Issue(code="invalid_allowed_values", message=f"'{ref}' repeats a value.", ref=ref)
        )
    kind = field_type(field)
    if kind is not None and any(not value_matches_type(v, kind) for v in values):
        issues.append(
            Issue(
                code="invalid_allowed_values",
                message=f"Allowed values of '{ref}' must be {kind} values.",
                ref=ref,
            )
        )
    return issues


def misfit_aliases(field: ContextField) -> tuple[list[str], list[str]]:
    """Aliases spelled like a stored value, and aliases of a value that is not stored (known
    only for a field that lists its values)."""
    stored = [v for v in [*field.allowed_values, *field.known_values] if isinstance(v, str)]
    stored_keys = {value_key(v) for v in stored}
    lists_values = bool(field.allowed_values or field.known_values)
    return (
        sorted(a for a in field.value_aliases if value_key(a) in stored_keys),
        sorted(a for a, v in field.value_aliases.items() if lists_values and v not in stored),
    )


def value_hint_issues(resource: Resource, field: ContextField) -> list[Issue]:
    """known_values and value_aliases must describe stored text values unambiguously."""
    ref = f"{resource.name}.{field.name}"
    issues: list[Issue] = []

    def bad(code: str, message: str) -> None:
        issues.append(Issue(code=code, message=message, ref=ref))

    kind = field_type(field)
    if (field.known_values or field.value_aliases) and kind not in (None, "string"):
        bad("invalid_value_hints", f"Known values and aliases of '{ref}' need a text field.")
        return issues
    if field.known_values:
        if field.allowed_values:
            bad(
                "invalid_known_values",
                f"'{ref}' has allowed_values (the complete list); remove known_values.",
            )
        keys = [value_key(v) for v in field.known_values]
        if any(not k for k in keys):
            bad("invalid_known_values", f"Known values of '{ref}' must not be blank.")
        if len(set(keys)) != len(keys):
            bad("invalid_known_values", f"'{ref}' repeats a known value.")
    alias_keys = [value_key(a) for a in field.value_aliases]
    if any(not k for k in alias_keys):
        bad("invalid_value_aliases", f"Aliases of '{ref}' must not be blank.")
    if len(set(alias_keys)) != len(alias_keys):
        bad("invalid_value_aliases", f"'{ref}' repeats an alias.")
    targets = [value_key(v) for v in field.value_aliases.values()]
    if any(not t for t in targets):
        bad("invalid_value_aliases", f"Aliases of '{ref}' must map to a non-blank value.")
    if set(targets) & set(alias_keys):
        bad("invalid_value_aliases", f"Aliases of '{ref}' must map to stored values, not aliases.")
    same, unknown = misfit_aliases(field)
    if same:
        bad(
            "invalid_value_aliases",
            f"Aliases of '{ref}' must differ from its stored values: {', '.join(same)}",
        )
    if unknown:
        bad(
            "invalid_value_aliases",
            f"Aliases of '{ref}' must map to its allowed or known values: "
            + ", ".join(sorted({field.value_aliases[a] for a in unknown})),
        )
    return issues


def generation_issues(definition: ContextDefinition, allow_generated_sql: bool) -> list[Issue]:
    """A Context must have at least one way to answer: registered metrics, model-written SQL,
    or both (metrics first)."""
    if not allow_generated_sql and not definition.metrics:
        return [
            Issue(
                code="no_generation_path",
                message="allow_generated_sql=false requires at least one registered metric.",
                ref="allow_generated_sql",
            )
        ]
    return []


def _rule_condition_issues(definition: ContextDefinition, rule: Rule) -> list[Issue]:
    ref = f"rules.{rule.id}.condition"
    if rule.condition is None:
        if not rule.always:
            return []
        message = "A rule that always applies needs a condition."
        return [Issue(code="invalid_rule_condition", message=message, ref=ref)]
    if not definition.has_field(rule.condition.field):
        return [
            Issue(
                code="invalid_rule_condition",
                message=f"Field '{rule.condition.field}' does not exist in the context.",
                ref=ref,
            )
        ]
    if (problem := fixed_value_problem(definition, rule.condition)) is not None:
        return [Issue(code="invalid_rule_condition", message=problem, ref=ref)]
    return []


@dataclass(frozen=True)
class RegisteredConstant:
    field: str  # resource.field as stored
    op: Comparison
    value: Any
    source: str  # "rule <id>" or "metric <id>"


def registered_constants(definition: ContextDefinition) -> list[RegisteredConstant]:
    """Business constants the Context declares as data: Rule conditions and metric fixed
    filters. Generated SQL must keep them as literals, never as caller-supplied parameters."""
    conditions = [(r.condition, f"rule {r.id}") for r in definition.rules if r.condition]
    conditions += [(f, f"metric {m.id}") for m in definition.metrics for f in m.fixed_filters]
    return [
        RegisteredConstant(field, condition.op, condition.value, source)
        for condition, source in conditions
        if condition.value is not None
        and (field := definition.canonical_ref(condition.field)) is not None
    ]


def metric_conditions(
    definition: ContextDefinition, metric: MetricDefinition
) -> list[FixedCondition]:
    """The conditions on the rows a metric reads: its fixed filters, and the Rule conditions
    that always apply to its resources."""
    refs = [f"{metric.resource}.", *(ref for j in metric.joins for ref in (j.from_, j.to))]
    resources = {ref.partition(".")[0].lower() for ref in refs}
    conditions = list(metric.fixed_filters)
    for rule in definition.rules:
        if rule.always and rule.condition is not None:
            always = rule.condition
            if always.field.partition(".")[0].lower() in resources and always not in conditions:
                conditions.append(always)
    return conditions


def check_field_count(resources: int, fields: int) -> None:
    """Part of check_context_size that a DDL import can apply before it has built them all."""
    if resources > 100 or fields > 1000:
        raise ValueError("Context supports at most 100 resources and 1000 fields.")


def check_context_size(definition: ContextDefinition) -> None:
    """Bound write/generation inputs; keep reads available for inspection and recovery."""
    check_field_count(len(definition.resources), sum(len(r.fields) for r in definition.resources))
    if len(definition.model_dump_json().encode("utf-8")) > 128 * 1024:
        raise ValueError("Context definition exceeds 128 KiB of JSON.")
