"""Names PostgreSQL gives unaliased output columns (FigureColname in parse_target.c)."""

from sqlglot import exp

from sidewit.domain.dialect import parsed_type
from sidewit.postgres.functions import TRIMS
from sidewit.validation.functions import function_name, is_aggregate

# With a node of their own, but named like a function.
_FORMS = (
    *(exp.Array, exp.Coalesce, exp.Exists, exp.Extract, exp.Greatest, exp.Least, exp.Nullif),
    *(exp.StrPosition, exp.Substring, exp.CurrentDate, exp.CurrentTime, exp.CurrentTimestamp),
    *(exp.Localtime, exp.Localtimestamp),
)
_NAMES: dict[type[exp.Expression], str] = {
    exp.Tuple: "row",
    exp.AtTimeZone: "timezone",
    exp.Overlaps: "overlaps",
}


def output_name(projection: exp.Expression) -> str | None:
    """None for a column without a name, which PostgreSQL shows as `?column?`, and for that of
    a subquery with a star."""
    return projection.alias if isinstance(projection, exp.Alias) else _figure(projection)[0]


def _figure(node: exp.Expression) -> tuple[str | None, int]:
    """The name and, as in PostgreSQL, how good it is: 2 for one from the expression itself, 1
    for a type or "case", which gives way to the name of what a cast or CASE returns."""
    if isinstance(node, exp.Paren | exp.Bracket | exp.Collate):
        return _figure(node.this)
    if isinstance(node, exp.Window | exp.Filter | exp.WithinGroup):
        return _figure(node.this)
    if isinstance(node, exp.Column | exp.Dot) and not node.is_star:
        return node.name, 2
    if isinstance(node, exp.Cast | exp.Case):
        inner = node.this if isinstance(node, exp.Cast) else node.args.get("default")
        found = (None, 0) if inner is None else _figure(inner)
        if found[1] == 2:
            return found
        if isinstance(node, exp.Case):
            return "case", 1
        type_ = parsed_type(node.to)
        return (type_.name, 1) if type_ is not None else (None, 0)
    if isinstance(node, exp.Boolean):  # 't'::bool to its grammar
        return "bool", 1
    if isinstance(node, exp.Subquery) and isinstance(node.this, exp.Query):
        return output_name(node.this.selects[0]) if node.this.selects else None, 2
    if isinstance(node, exp.Trim):
        return TRIMS.get(node.args.get("position"), "btrim"), 2
    if type(node) in _NAMES:
        return _NAMES[type(node)], 2
    if isinstance(node, (exp.Anonymous, *_FORMS)) or is_aggregate(node):
        return function_name(node), 2
    return None, 0
