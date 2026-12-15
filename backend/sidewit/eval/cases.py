"""Golden suite format (SPEC §9): `context.json` + `cases.yaml` in one directory, plus an
optional `tools.yaml` with the saved Tools the suite's Context must hold."""

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from sidewit.domain.context import ContextDefinition, definition_issues, generation_issues
from sidewit.domain.dialect import Dialect
from sidewit.domain.params import InputType
from sidewit.domain.period import is_timezone
from sidewit.domain.tool import TOOL_NAME_PATTERN
from sidewit.validation.input_schema import ArgumentSource, input_schema_issues
from sidewit.yaml_files import load_yaml

Op = Literal["=", "!=", ">", ">=", "<", "<=", "in", "not in"]
Construct = Literal["select_star", "relative_time_function"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConstraintExpectation(_Strict):
    """A comparison on `field` that removes rows (WHERE, HAVING, inner-join ON; see
    analysis.py for outer joins). `op` may list alternatives.
    At most one of `value` (SQL literal), `parameter_value` (bound parameter value) or
    `parameter` (any parameter) narrows the other side."""

    field: str
    op: Op | list[Op]
    value: str | int | float | bool | None = None
    parameter_value: Any = None
    parameter: bool = False

    @field_validator("op", mode="before")
    @classmethod
    def normalize_ops(cls, value):
        def normalize(op):
            return "!=" if op == "<>" else op.lower() if isinstance(op, str) else op

        return [normalize(op) for op in value] if isinstance(value, list) else normalize(value)

    @model_validator(mode="after")
    def validate_target(self):
        if not self.ops():
            raise ValueError("op must contain at least one operator")
        if sum((self.value is not None, self.parameter_value is not None, self.parameter)) > 1:
            raise ValueError("use only one of value, parameter_value or parameter")
        return self

    def ops(self) -> list[str]:
        return self.op if isinstance(self.op, list) else [self.op]


class ParameterExpectation(_Strict):
    value: Any
    type: InputType | None = None
    name: str | None = None  # for saved Tools, whose input names are fixed


class AggregateExpectation(_Strict):
    function: Literal["count", "sum", "avg", "min", "max"]
    field: str
    distinct: bool = False


class OperationExpectations(_Strict):
    resources: list[str] | None = None  # exact set of base resources
    fields: list[str] = []  # must be referenced
    forbidden_fields: list[str] = []
    joins: list[tuple[str, str]] = []  # equality joins, either direction
    aggregates: list[AggregateExpectation] = []
    group_by: list[str] = []
    constraints: list[ConstraintExpectation] = []
    parameters: list[ParameterExpectation] = []  # by value; `name` only when set
    forbidden_parameter_values: list[Any] = []  # e.g. Business Rule constants
    forbidden_literals: list[str] = []  # e.g. user values that must be parameters
    forbidden_constructs: list[Construct] = []
    # Provenance of the operation. `tool` names the saved Tool it must reuse; for such a
    # step, constraints see the Tool's SQL (an optional input's condition sits in a null
    # guard), so check its values with `parameters` and `argument_sources`.
    origin: Literal["tool", "generated_sql", "metric"] | None = None
    tool: str | None = None
    argument_sources: dict[str, ArgumentSource] = {}

    @model_validator(mode="after")
    def validate_origin(self):
        if self.tool is not None and self.origin not in (None, "tool"):
            raise ValueError("tool requires origin tool.")
        if self.argument_sources and self.tool is None:
            raise ValueError("argument_sources requires tool.")
        return self


class Expectations(OperationExpectations):
    status: Literal["ok", "ambiguous", "unanswerable"]
    source: Literal["metric", "generated_sql", "plan"] | None = None
    steps: list[OperationExpectations] | None = Field(default=None, min_length=1, max_length=5)

    @model_validator(mode="after")
    def validate_steps(self):
        if self.steps is not None:
            if self.status != "ok" or self.source != "plan":
                raise ValueError("steps require status ok and source plan.")
            if self.model_fields_set & OperationExpectations.model_fields.keys():
                raise ValueError("Put SQL expectations inside steps when evaluating a plan.")
        return self


class ReferenceAnswer(_Strict):
    """Author-written SQL. Structural suites only check it is satisfiable; optional
    execution evaluation compares its result rows with the generated operation."""

    statement: str
    # null binds an omitted optional input; arrays bind `type[]` inputs.
    parameters: dict[str, Any] = {}
    parameter_types: dict[str, InputType] = {}
    ordered: bool = False
    # Opt-in: round every number in both result sets to this many decimal places before
    # comparing (e.g. AVG written as numeric, ROUND(..., 2) or double precision).
    decimal_places: int | None = Field(default=None, ge=0, le=12)


class GoldenCase(_Strict):
    id: str = Field(pattern=r"^[a-z0-9_]+$")
    question: str = Field(min_length=1)
    category: str
    reference_time: AwareDatetime | None = None
    expect: Expectations
    reference: ReferenceAnswer | None = None
    # One reference per expected step, in the same order (multi-operation plans only).
    references: list[ReferenceAnswer] | None = Field(default=None, min_length=2, max_length=5)

    @model_validator(mode="after")
    def validate_references(self):
        if self.references is None:
            return self
        if self.reference is not None:
            raise ValueError("use reference or references, not both.")
        if self.expect.steps is None or len(self.expect.steps) != len(self.references):
            raise ValueError("references need one expect.steps entry each.")
        return self

    def reference_answers(self) -> list[ReferenceAnswer]:
        if self.references is not None:
            return self.references
        return [self.reference] if self.reference is not None else []


class SuiteContext(_Strict):
    name: str = Field(min_length=1)
    dialect: Dialect = "postgresql"
    timezone: str = "UTC"
    allow_generated_sql: bool = True
    definition: ContextDefinition

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        if not is_timezone(value):
            raise ValueError(f"unknown IANA timezone: {value}")
        return value

    @model_validator(mode="after")
    def validate_definition(self):
        if issues := definition_issues(self.definition) + generation_issues(
            self.definition, self.allow_generated_sql
        ):
            raise ValueError("; ".join(issue.message for issue in issues))
        return self


class SuiteTool(_Strict):
    """A saved Tool the suite registers (created, updated or enabled) before running."""

    name: str = Field(pattern=TOOL_NAME_PATTERN)
    description: str = Field(min_length=1)
    input_schema: dict[str, Any]
    statement: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_schema(self):
        if issues := input_schema_issues(self.input_schema):
            raise ValueError(f"{self.name}: " + "; ".join(issue.message for issue in issues))
        return self


class ToolsFile(_Strict):
    tools: list[SuiteTool] = Field(min_length=1)


class CasesFile(_Strict):
    reference_time: AwareDatetime
    cases: list[GoldenCase] = Field(min_length=1)


class Suite(BaseModel):
    name: str
    context: SuiteContext
    reference_time: AwareDatetime
    cases: list[GoldenCase]
    # None: the suite does not manage Tools. Otherwise the Context holds exactly these.
    tools: list[SuiteTool] | None = None


def _unknown_references(
    cases: list[GoldenCase], definition: ContextDefinition, tools: list[SuiteTool]
) -> list[str]:
    """`case: name` for every resource, field or Tool input an expectation names that the
    suite does not define. A misspelled forbidden field would otherwise always pass."""
    resources = {resource.name.lower() for resource in definition.resources}
    fields = {
        f"{resource.name}.{field.name}".lower()
        for resource in definition.resources
        for field in resource.fields
    }
    inputs = {tool.name: set(tool.input_schema.get("properties") or {}) for tool in tools}
    unknown = []
    for case in cases:
        for step in case.expect.steps or [case.expect]:
            refs = [*step.fields, *step.forbidden_fields, *step.group_by]
            refs += [ref for pair in step.joins for ref in pair]
            refs += [constraint.field for constraint in step.constraints]
            refs += [agg.field for agg in step.aggregates if agg.field != "*"]
            names = [f"field {ref}" for ref in refs if ref.lower() not in fields]
            names += [
                f"resource {name}" for name in step.resources or [] if name.lower() not in resources
            ]
            if step.tool is not None and step.tool in inputs:
                given = [*step.argument_sources, *(p.name for p in step.parameters if p.name)]
                names += [
                    f"input {name} of {step.tool}"
                    for name in given
                    if name not in inputs[step.tool]
                ]
            unknown += [f"{case.id}: {name}" for name in dict.fromkeys(names)]
    return unknown


def load_suite(directory: str | Path) -> Suite:
    path = Path(directory)
    context = SuiteContext.model_validate(json.loads((path / "context.json").read_text()))
    cases = CasesFile.model_validate(load_yaml((path / "cases.yaml").read_text()))
    ids = [c.id for c in cases.cases]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise ValueError(f"Duplicate case ids: {', '.join(duplicates)}")
    tools = None
    if (path / "tools.yaml").exists():
        tools = ToolsFile.model_validate(load_yaml((path / "tools.yaml").read_text())).tools
        names = [t.name for t in tools]
        if repeated := sorted({n for n in names if names.count(n) > 1}):
            raise ValueError(f"Duplicate tool names: {', '.join(repeated)}")
    known = {t.name for t in tools or []}
    expected_tools = {
        step.tool
        for case in cases.cases
        for step in (case.expect.steps or [case.expect])
        if step.tool is not None
    }
    if unknown_tools := sorted(expected_tools - known):
        raise ValueError(f"Cases expect tools missing from tools.yaml: {', '.join(unknown_tools)}")
    if unknown_refs := _unknown_references(cases.cases, context.definition, tools or []):
        raise ValueError("Unknown names in expectations: " + "; ".join(unknown_refs))
    return Suite(
        name=path.name,
        context=context,
        reference_time=cases.reference_time,
        cases=cases.cases,
        tools=tools,
    )
