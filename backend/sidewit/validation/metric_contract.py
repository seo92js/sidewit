"""Deterministic SQL compilation and validation of developer-owned metric contracts.

This layer has no provider, model output or database dependency.
"""

from sqlglot import exp

from sidewit.domain.context import ContextDefinition, metric_conditions
from sidewit.domain.dialect import Dialect, identifier
from sidewit.domain.issue import Issue
from sidewit.domain.metric import MetricBinding, MetricDefinition, field_for, field_type
from sidewit.domain.params import DATE_TYPES, ParamType
from sidewit.sql import parse_query, render_sql

_COMPARISONS = {"=": exp.EQ, "!=": exp.NEQ, ">": exp.GT, ">=": exp.GTE, "<": exp.LT, "<=": exp.LTE}


def canonical_ref(definition: ContextDefinition, ref: str) -> str:
    canonical = definition.canonical_ref(ref)
    if canonical is None:
        raise ValueError("Unknown metric field.")
    return canonical


def _column(definition: ContextDefinition, ref: str) -> exp.Column:
    resource, field = canonical_ref(definition, ref).split(".")
    return exp.Column(this=identifier(field), table=identifier(resource))


def metric_template(
    definition: ContextDefinition,
    metric: MetricDefinition,
    time_field: str | None,
    dialect: Dialect,
) -> tuple[str, dict[str, ParamType]]:
    """Canonical SQL + required parameters; trusted input only, no runtime values.
    Identifiers are quoted only when the database would otherwise resolve a different name."""
    aggregate = metric.aggregate
    target = _column(definition, aggregate.field) if aggregate.field else exp.Star()
    if aggregate.distinct:
        target = exp.Distinct(expressions=[target])
    function = {
        "row_count": exp.Count,
        "non_null_count": exp.Count,
        "sum": exp.Sum,
        "avg": exp.Avg,
        "min": exp.Min,
        "max": exp.Max,
    }[aggregate.kind](this=target)
    groups = [_column(definition, ref) for ref in metric.group_by]
    root = definition.find_resource(metric.resource)
    if root is None:
        raise ValueError("Unknown metric resource.")
    query = exp.select(*groups, exp.alias_(function, "value")).from_(
        exp.Table(this=identifier(root.name))
    )
    available = {root.name.lower()}
    for join in metric.joins:
        left, right = (ref.partition(".")[0] for ref in (join.from_, join.to))
        resource = definition.find_resource(right if left.lower() in available else left)
        if resource is None:
            raise ValueError("Unknown metric join resource.")
        query = query.join(
            exp.Table(this=identifier(resource.name)),
            on=exp.EQ(
                this=_column(definition, join.from_),
                expression=_column(definition, join.to),
            ),
            join_type="INNER",
        )
        available.add(resource.name.lower())
    predicates: list[exp.Expression] = []
    types: dict[str, ParamType] = {}
    for fixed in metric_conditions(definition, metric):
        column = _column(definition, fixed.field)
        if fixed.value is None:
            predicates.append(exp.Is(this=column, expression=exp.Null(), negate=fixed.op == "!="))
        else:
            predicates.append(
                _COMPARISONS[fixed.op](this=column, expression=exp.convert(fixed.value))
            )
    for param in metric.inputs:
        predicates.append(
            _COMPARISONS[param.op](
                this=_column(definition, param.field),
                expression=exp.Placeholder(this=param.name),
            )
        )
        types[param.name] = param.type
    if time_field is not None:
        canonical = canonical_ref(definition, time_field)
        if canonical.lower() not in {r.lower() for r in metric.time_fields}:
            raise ValueError("Time field is not allowed by this metric.")
        field = field_for(definition, canonical)
        kind = field_type(field) if field else None
        if kind not in DATE_TYPES:
            raise ValueError("Unsupported time field type.")
        for name, comparison in (("start_at", exp.GTE), ("end_at", exp.LT)):
            predicates.append(
                comparison(
                    this=_column(definition, canonical),
                    expression=exp.Placeholder(this=name),
                )
            )
            types[name] = kind
    if predicates:
        query = query.where(*predicates)
    if groups:
        query = query.group_by(*[g.copy() for g in groups])
    return render_sql(query, dialect), types


def binding_issues(
    definition: ContextDefinition,
    binding: MetricBinding,
    statement: str,
    types: dict[str, ParamType],
    dialect: Dialect,
) -> list[Issue]:
    """Fail closed on contract edits. Accept formatting, comments and quoting that resolves to
    the same names; reject SQL rewrites. The caller's definition is already integrity-checked
    (Context save rejects invalid contracts)."""
    metric = next((m for m in definition.metrics if m.id == binding.metric_id), None)
    message = "Tool SQL and input types must match its current metric contract."
    try:
        if metric is None:
            raise ValueError("Missing metric.")
        expected, required = metric_template(definition, metric, binding.time_field, dialect)
        # Names in a parsed tree are the ones the database stores, however they were quoted.
        same = parse_query(statement, dialect).tree == parse_query(expected, dialect).tree
        if not same or types != required:
            raise ValueError(message)
    except ValueError:
        return [Issue(code="metric_contract_mismatch", message=message, ref=binding.metric_id)]
    return []
