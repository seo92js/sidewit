"""Server-filled period bounds are half-open: `x >= :start AND x < :end`, nothing else.

Each bound must filter rows: it sits in a WHERE, HAVING or JOIN ON condition (or an
aggregate's FILTER (WHERE ...), which is a WHERE; CASE is not, since its ELSE could keep every
row), joined to the rest of that condition only by AND (after NOTs are pushed inward, De
Morgan), so OR cannot widen the range. The start and the end bound the same expression in
the same condition.
"""

from collections import defaultdict
from collections.abc import Iterable, Sequence

from sqlglot import exp

from sidewit.domain.issue import Issue
from sidewit.validation.comparisons import FLIPPED, NODES, _negated, comparisons

# One entry per placeholder occurrence: (operator as a bound, compared expression, id of the
# condition it filters by), or None when that occurrence is not such a bound.
_Use = tuple[str, str, int] | None


def period_usage_issues(ast: exp.Expression, parameters: Sequence[tuple[str, str]]) -> list[Issue]:
    uses = _bound_uses(ast)
    issues = []
    for start, end in parameters:
        misused = {
            name: op
            for name, op in ((start, ">="), (end, "<"))
            if uses[name] and not _only(uses[name], op)
        }
        for name, op in misused.items():
            issues.append(
                Issue(
                    code="period_bound_misused",
                    message=(
                        f"Period parameter ':{name}' is a half-open bound: use it only as "
                        f"`field {op} :{name}` in a WHERE, HAVING, JOIN ON or aggregate "
                        "FILTER (WHERE ...) condition joined by AND."
                    ),
                    ref=name,
                )
            )
        if misused or not (uses[start] or uses[end]):
            continue
        if _bounded(uses[start]) != _bounded(uses[end]):
            issues += [
                Issue(
                    code="period_bound_misused",
                    message=(
                        f"Period parameters ':{start}' and ':{end}' must bound the same "
                        f"expression in one condition: `field >= :{start} AND field < :{end}`."
                    ),
                    ref=name,
                )
                for name in (start, end)
            ]
    return sorted(issues, key=lambda issue: issue.ref or "")


def period_inputs(ast: exp.Expression, names: Iterable[str]) -> list[tuple[str, str]]:
    """(start, end) pairs among `names` bounding the same expressions as a half-open range,
    so the server may fill them from a period."""
    uses = _bound_uses(ast)
    starts = {n: _bounded(uses[n]) for n in names if _only(uses[n], ">=")}
    ends = {n: _bounded(uses[n]) for n in names if _only(uses[n], "<")}
    pairs = []
    for start, bounded in sorted(starts.items()):
        matches = [end for end, other in ends.items() if other == bounded]
        if len(matches) == 1:
            pairs.append((start, matches[0]))
    return pairs


def _bound_uses(ast: exp.Expression) -> defaultdict[str, list[_Use]]:
    found: dict[int, tuple[str, str, int]] = {}
    for node in ast.find_all(*NODES):
        condition = _filter_condition(node)
        if condition is None:
            continue
        if isinstance(node, exp.Between) and _negated(node):
            # NOT BETWEEN a AND b is `x < a OR x > b`: neither side alone bounds the range.
            for placeholder in node.find_all(exp.Placeholder):
                found[id(placeholder)] = ("", "", 0)
            continue
        for c in comparisons(node):
            if c.right is None or c.column is not None:
                continue
            for bound, other, op in ((c.right, c.left, c.op), (c.left, c.right, FLIPPED[c.op])):
                placeholder = _placeholder(bound)
                if placeholder is not None and _placeholder(other) is None:
                    if id(placeholder) in found:
                        # One occurrence in several comparisons (a row comparison): no bound.
                        found[id(placeholder)] = ("", "", 0)
                    else:
                        found[id(placeholder)] = (op, other.sql(), condition)
    uses: defaultdict[str, list[_Use]] = defaultdict(list)
    for placeholder in ast.find_all(exp.Placeholder):
        uses[placeholder.this].append(found.get(id(placeholder)))
    return uses


def _filter_condition(node: exp.Expression) -> int | None:
    """The id of the WHERE/HAVING/JOIN ON condition `node` is a conjunct of, or None when it
    is not one: under an OR (or an AND under an odd number of NOTs), in CASE, a function,
    the select list, ..."""
    path: list[exp.Expression] = []
    child, parent = node, node.parent
    while isinstance(parent, exp.Paren | exp.And | exp.Or | exp.Not):
        path.append(parent)
        child, parent = parent, parent.parent
    if not (
        isinstance(parent, exp.Where | exp.Having)
        or (isinstance(parent, exp.Join) and child.arg_key == "on")
    ):
        return None
    negated = False
    for connective in reversed(path):  # outermost first
        if isinstance(connective, exp.Not):
            negated = not negated
        elif isinstance(connective, exp.And | exp.Or) and isinstance(connective, exp.Or) != negated:
            return None  # OR, or NOT (a AND b): either side alone may select rows
    return id(child)


def _only(uses: list[_Use], op: str) -> bool:
    return bool(uses) and all(use is not None and use[0] == op for use in uses)


def _bounded(uses: list[_Use]) -> frozenset[tuple[str, int]]:
    """(compared expression, condition) pairs: a start and its end must bound the same."""
    return frozenset((use[1], use[2]) for use in uses if use is not None)


def _placeholder(node: exp.Expression) -> exp.Placeholder | None:
    # No casts: `:start::date` would truncate a server-computed timestamp.
    node = node.unnest()
    return node if isinstance(node, exp.Placeholder) else None
