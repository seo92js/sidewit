"""PostgreSQL name resolution and value lineage for the structural validator.

The caller passes an AST whose identifiers are already normalized (unquoted names folded to
lower case), so names compare exactly, as PostgreSQL does. The module owns the three name
rules every check relies on:

- visibility: which FROM items a name at a given position may reference (reachable). A
  correlated subquery sees the enclosing query; a derived table or CTE does not see its
  siblings; a LATERAL item or table function sees only the items before it; a JOIN's ON
  sees only the items up to that join.
- joined columns: the columns a FROM clause exposes after JOIN USING / NATURAL JOIN merge
  common columns into one (joined_columns), which unqualified names and `*` resolve against.
- value lineage: the Context field whose stored value an expression carries unchanged
  (field). Output existence and lineage are separate: SUM(x) is an output column, but it
  does not carry x's allowed values.

Shapes whose columns cannot be known (table functions without a column list,
record-returning functions) are opaque: neither rejected nor traced.
"""

import copy
from collections.abc import Iterator
from dataclasses import dataclass, field

from sqlglot import exp
from sqlglot.errors import OptimizeError
from sqlglot.optimizer.scope import Scope, ScopeType, traverse_scope

from sidewit.domain.dialect import unbounded_text, user_type_identity
from sidewit.sql import AnalysisBudget
from sidewit.validation.output_names import output_name

FieldRef = tuple[str, str]
Source = exp.Expression | Scope


class SqlAnalysisError(Exception):
    """The query is structurally inconsistent (e.g. duplicate aliases in one FROM)."""


@dataclass(frozen=True)
class OutputColumn:
    name: str
    scope: Scope
    expression: exp.Expression | None  # None: no traceable expression (VALUES, column list)
    # For an aliased join `(a JOIN b) AS j`: the field the column carries, already resolved.
    origin: FieldRef | None = None


@dataclass(frozen=True)
class JoinedColumn:
    """A column of a FROM clause. A JOIN USING / NATURAL column merges several origins, and has
    none when every side is opaque (an unknown table or function)."""

    name: str
    aliases: tuple[str, ...]


@dataclass(frozen=True)
class UsingProblem:
    name: str
    side: str  # "left" or "right"
    ambiguous: bool  # True: the side has the column more than once; False: not at all


def unwrap_preserving(node: exp.Expression) -> tuple[exp.Expression, bool]:
    """Strips wrappers that keep the stored value: parentheses, aliases, COLLATE, and casts
    to unbounded text (`::text`, `::varchar`). Returns the inner node and whether a text
    cast was crossed: that keeps the value only for a string field (`flag::text` turns
    boolean true into 'true'), which `field` checks. A bounded cast (`::varchar(1)`) can
    truncate and any other cast can change the value, so those stop the unwrapping."""
    text_cast = False
    while True:
        if isinstance(node, exp.Alias | exp.Paren | exp.Collate):
            node = node.this
        elif isinstance(node, exp.Cast) and unbounded_text(node.to):
            node, text_cast = node.this, True
        else:
            return node, text_cast


def selected(scope: Scope) -> dict[str, Source]:
    """Sources in this scope's FROM/JOIN. `Scope.sources` also contains every CTE visible to
    the scope, which must not take part in column resolution."""
    try:
        sources = {
            name: _renamed_reference(node, source)
            for name, (node, source) in scope.selected_sources.items()
        }
    except OptimizeError as e:
        raise SqlAnalysisError(str(e)) from e
    if _is_aliased_join(scope):
        # sqlglot omits the first table of `(a JOIN b ...) AS j` from the join's scope.
        sources.setdefault(scope.expression.alias_or_name, scope.expression)
    return sources


_RENAMED = "sidewit_renamed_scope"


def _renamed_reference(node: exp.Expression, source: Source) -> Source:
    """`FROM cte AS x(a, b)` renames the CTE's first columns for this reference only. The
    CTE's scope is shared by every reference, so a reference with a column list gets its own
    copy carrying those names (cached, so analysis caches keyed by scope hold)."""
    if not isinstance(source, Scope) or not isinstance(node, exp.Table):
        return source
    alias = node.args.get("alias")
    if not isinstance(alias, exp.TableAlias) or not alias.columns:
        return source
    # Cached on the CTE's scope (which lives as long as one analysis), keyed by reference.
    copies = source.__dict__.setdefault(_RENAMED, {})
    if id(node) not in copies:
        renamed = copy.copy(source)
        renamed.__dict__.pop(_RENAMED, None)
        renamed.reference_columns = [c.name for c in alias.columns]
        copies[id(node)] = (node, renamed)  # holding node keeps its id unique
    return copies[id(node)][1]


def from_clause(scope: Scope) -> tuple[exp.Expression, list[exp.Join]] | None:
    """(first item, joins) of a SELECT's FROM or of an aliased join `(a JOIN b) AS j`."""
    expression = scope.expression
    if isinstance(expression, exp.Select):
        from_ = expression.args.get("from_")
        return None if from_ is None else (from_.this, expression.args.get("joins") or [])
    if _is_aliased_join(scope):
        return expression, expression.args["joins"]
    return None


def _is_aliased_join(scope: Scope) -> bool:
    expression = scope.expression
    return isinstance(expression, exp.Table) and bool(expression.args.get("joins"))


@dataclass(frozen=True)
class Env:
    """What a name sees at one position of a FROM clause: the visible items (by alias),
    their columns as joined at that point, and whether one of them is opaque."""

    aliases: frozenset[str]
    columns: list[JoinedColumn]
    opaque: bool


@dataclass(frozen=True)
class _JoinInfo:
    group: int  # comma group of the join tree
    side: str
    left: Env  # the join's left side (what a LATERAL on its right may see)
    on: Env  # left and right joined (what its ON sees)


@dataclass
class _FromState:
    """A FROM clause evaluated as PostgreSQL binds it: comma-separated groups, each a join
    tree (parenthesized joins nest), JOIN binding tighter than commas."""

    groups: list[Env] = field(default_factory=list)
    joins: dict[int, _JoinInfo] = field(default_factory=dict)  # id(exp.Join) -> info
    comma_group: dict[int, int] = field(default_factory=dict)  # id(comma exp.Join) -> group
    problems: list[UsingProblem] = field(default_factory=list)
    # JOIN USING / NATURAL: (join, column, left aliases, right aliases), an implied equality.
    equalities: list[tuple[exp.Join, str, tuple[str, ...], tuple[str, ...]]] = field(
        default_factory=list
    )

    def before(self, group: int) -> Env:
        """Every item of the comma groups before `group`."""
        return _concat(self.groups[:group])

    def all(self) -> Env:
        return _concat(self.groups)


def _concat(envs: list[Env]) -> Env:
    return Env(
        frozenset().union(*(e.aliases for e in envs)),
        [c for e in envs for c in e.columns],
        any(e.opaque for e in envs),
    )


def _unparenthesized(item: exp.Expression) -> exp.Expression:
    """The FROM item inside redundant parentheses: `((a JOIN b ON ...))`, `((t))`. Each
    level is an unaliased Subquery; a parenthesized query keeps its own parentheses."""
    while (
        isinstance(item, exp.Subquery)
        and not item.alias
        and (isinstance(item.this, exp.Subquery) or not isinstance(item.this, exp.Query))
    ):
        item = item.this
    return item


def _join_tree(item: exp.Expression) -> tuple[exp.Expression, list[exp.Join]] | None:
    """`(a JOIN b ON ...)`: sqlglot nests the joins under the first table, at any depth of
    parentheses. With an alias, `(a JOIN b) AS j` is one item instead (its own scope; a and
    b are hidden outside)."""
    inner = _unparenthesized(item)
    if inner is item or isinstance(inner, exp.Subquery):
        return None
    joins = inner.args.get("joins") or []
    return (inner, joins) if joins else None


def _is_comma(join: exp.Join) -> bool:
    return not (join.args.get("on") or join.args.get("using") or join.kind or join.method)


class SqlAnalysis:
    def __init__(
        self,
        ast: exp.Expression,
        tables: dict[str, list[str]],
        string_fields: set[FieldRef],
        user_types: dict[FieldRef, tuple[str, str]] | None = None,
    ):
        """`tables`: Context resource name -> field names, as stored. `string_fields`:
        fields whose values are strings, so a text cast keeps them."""
        self.tables = tables
        self.string_fields = string_fields
        self.user_types = user_types or {}
        self.budget = AnalysisBudget()
        self._fields: dict[tuple[int, int, bool], FieldRef | None] = {}
        self._field_cycles = 0
        _check_with_names(ast)
        try:
            self.scopes = traverse_scope(ast)
            for scope in self.scopes:
                selected(scope)  # duplicate aliases fail before any policy checks
        except OptimizeError as e:
            raise SqlAnalysisError(str(e)) from e
        self._roots = {id(scope.expression): scope for scope in self.scopes}
        self._owners: dict[int, Scope | None] = {}  # id(expression) -> scope of its children
        _check_scoped(ast, self._roots)
        self._outputs: dict[int, list[OutputColumn] | None] = {}
        self._joined: dict[int, _FromState] = {}
        for values in ast.find_all(exp.Values):
            if len({len(row.expressions) for row in values.expressions}) > 1:
                raise SqlAnalysisError("VALUES lists must all be the same length.")
        for scope in self.scopes:
            select = scope.expression
            if (
                isinstance(select, exp.Select)
                and select.args.get("from_") is None
                and any(isinstance(p, exp.Star) for p in select.expressions)
            ):
                raise SqlAnalysisError("SELECT * with no tables specified is not valid.")
            # Every set operation, including the top-level one, must have arms of equal
            # width; computing its outputs checks that.
            if isinstance(select, exp.SetOperation):
                self.outputs(scope)
            self._check_positions(scope)
        self._check_scalar_subqueries(ast)

    def _check_positions(self, scope: Scope) -> None:
        """`ORDER BY 2` / `GROUP BY 2` / `DISTINCT ON (2)` must name a select-list position,
        as in PostgreSQL."""
        query = scope.expression
        clauses = [query.args.get("order")]
        if isinstance(query, exp.Select):
            clauses.append(query.args.get("group"))
            distinct = query.args.get("distinct")
            on = distinct.args.get("on") if isinstance(distinct, exp.Distinct) else None
            clauses.append(on if isinstance(on, exp.Tuple) else None)
        outputs = None
        for clause in clauses:
            for item in clause.expressions if clause else []:
                item = item.this if isinstance(item, exp.Ordered) else item
                if not (isinstance(item, exp.Literal) and item.is_int):
                    continue
                if outputs is None:
                    outputs = self.outputs(scope)
                    if outputs is None or any(
                        u.args.get("offset") for u in query.find_all(exp.Unnest)
                    ):
                        return  # unknown star expansion, or WITH ORDINALITY's extra column
                position = int(item.this)
                if not 1 <= position <= len(outputs):
                    kind = (
                        "ORDER BY"
                        if isinstance(clause, exp.Order)
                        else "GROUP BY"
                        if isinstance(clause, exp.Group)
                        else "DISTINCT ON"
                    )
                    raise SqlAnalysisError(f"{kind} position {position} is not in the select list.")

    def _check_scalar_subqueries(self, ast: exp.Expression) -> None:
        """PostgreSQL's column counts for subqueries used as values: a scalar subquery,
        ARRAY(...) and the right side of IN / = ANY return one column, or as many as the row
        they are compared with. FROM items, set-operation arms, EXISTS and CTE bodies may
        return any number."""
        for node in ast.find_all(exp.Subquery, exp.Array):
            if isinstance(node, exp.Array):
                for query in node.expressions:
                    if isinstance(query, exp.Select | exp.SetOperation):
                        self._expect_width(query, 1)
                continue
            parent = node.parent
            query = _innermost_query(node)
            if query is None or isinstance(parent, _ANY_WIDTH) or parent is None:
                continue
            if isinstance(parent, exp.In):
                if parent.args.get("query") is node:
                    self._expect_width(query, _row_width(parent.this))
            elif isinstance(parent, exp.Any | exp.All):
                comparison = parent.parent
                if isinstance(comparison, exp.Binary):
                    other = comparison.this if comparison.expression is parent else None
                    self._expect_width(query, _row_width(other) if other is not None else 1)
            elif isinstance(parent, exp.Binary):
                other = parent.expression if parent.this is node else parent.this
                self._expect_width(query, _row_width(other))
            else:
                self._expect_width(query, 1)

    def _expect_width(self, query: exp.Expression, width: int) -> None:
        scope = self._roots.get(id(query))
        outputs = self.outputs(scope) if scope is not None else None
        if outputs is not None and len(outputs) != width:
            raise SqlAnalysisError(
                f"A subquery used as a value must return {width} "
                f"column{'s' if width != 1 else ''} here; it returns {len(outputs)}."
            )

    def scope_of(self, node: exp.Expression) -> Scope | None:
        """Nearest enclosing scope root (an aliased join's ON belongs to the join). Every
        query has a scope (_check_scoped); None only for a node outside any query."""
        path = []
        current = node.parent
        owner: Scope | None = None
        while current is not None:
            key = id(current)
            if key in self._owners:
                owner = self._owners[key]
                break
            if key in self._roots:
                owner = self._owners[key] = self._roots[key]
                break
            path.append(key)
            if isinstance(current, exp.Select | exp.SetOperation):
                break  # unscoped query
            current = current.parent
        for key in path:
            self._owners[key] = owner
        return owner

    def owned(self, scope: Scope, *types: type[exp.Expression]) -> Iterator[exp.Expression]:
        """Nodes of `types` in `scope` itself, not in nested scopes."""
        for node in scope.expression.find_all(*types):
            if node is not scope.expression and self.scope_of(node) is scope:
                yield node

    # columns ----------------------------------------------------------------------------

    def source_names(self, source: Source) -> list[str] | None:
        """Column names a FROM source exposes, or None when they cannot be known."""
        if isinstance(source, Scope):
            outputs = self.outputs(source)
            return None if outputs is None else [c.name for c in outputs]
        if isinstance(source, exp.Table):
            alias = source.args.get("alias")
            renamed = (
                [c.name for c in alias.columns]
                if isinstance(alias, exp.TableAlias) and alias.columns
                else []
            )
            if isinstance(source.this, exp.Identifier):
                # Unknown Context tables are reported as unknown_resource by the caller.
                stored = self.tables.get(source.name)
                if stored is None:
                    return None
                if len(renamed) > len(stored):
                    raise SqlAnalysisError(
                        f"Table '{source.name}' has {len(stored)} columns but "
                        f"{len(renamed)} column aliases."
                    )
                # `orders AS o(x, s)` renames the first columns; the rest keep their names.
                return renamed + stored[len(renamed) :]
            if renamed:
                return renamed
            # PostgreSQL's scalar generate_series exposes its function/table alias as a column.
            if isinstance(source.this, exp.GenerateSeries | exp.ExplodingGenerateSeries):
                return [source.alias_or_name or "generate_series"]
        return None

    # names and positions -----------------------------------------------------------------

    def reachable(self, scope: Scope, node: exp.Expression) -> Iterator[tuple[Scope, Env | None]]:
        """The scopes whose FROM items `node` (an expression in `scope`) may reference,
        nearest first, each with what it sees from that position (None: everything). A
        subquery in WHERE/SELECT/... (correlated), a LATERAL item and a table function see
        the enclosing query; a derived table or CTE does not see the FROM items of the query
        it sits in, but still sees the queries around that one."""
        yield scope, self._env_at(scope, node)
        child = scope
        while child.parent is not None:
            parent = child.parent
            if child.scope_type not in (ScopeType.DERIVED_TABLE, ScopeType.CTE):
                yield parent, self._env_at(parent, child.expression)
            child = parent

    def find_source(self, scope: Scope, alias: str, node: exp.Expression) -> Source | None:
        """The source `alias` names where `node` (in `scope`) can see it."""
        for current, env in self.reachable(scope, node):
            source = selected(current).get(alias)
            if source is not None and (env is None or alias in env.aliases):
                return source
        return None

    def joined_columns(self, scope: Scope) -> tuple[list[JoinedColumn], bool]:
        """Columns of this scope's whole FROM clause in PostgreSQL order (JOIN USING /
        NATURAL columns merged into one), and whether an opaque item may add more."""
        env = self._from(scope).all()
        return env.columns, env.opaque

    def candidates(
        self, scope: Scope, env: Env | None, name: str
    ) -> tuple[list[JoinedColumn], bool]:
        """FROM columns named `name` seen at a position, and whether an opaque visible item
        might have the column too."""
        env = env or self._from(scope).all()
        return [c for c in env.columns if c.name == name], env.opaque

    def using_problems(self, scope: Scope) -> list[UsingProblem]:
        """JOIN USING columns missing from the left or the right side."""
        return self._from(scope).problems

    def using_equalities(
        self, scope: Scope
    ) -> list[tuple[exp.Join, str, tuple[str, ...], tuple[str, ...]]]:
        """`a JOIN b USING (x)` and NATURAL joins compare `a.x = b.x`, written nowhere."""
        return self._from(scope).equalities

    def merged_origins(self, scope: Scope, column: exp.Column) -> tuple[str, ...] | None:
        """The items a bare reference to a merged JOIN USING / NATURAL column reads (it
        equals each of them), or None when the name is not such a column."""
        if column.table:
            return None
        # Only the comparison's own FROM: a correlated reference to an outer merged column
        # would be re-resolved inside the subquery, where the aliases may name other items.
        matches, _ = self.candidates(scope, self._env_at(scope, column), column.name)
        if len(matches) == 1 and len(matches[0].aliases) > 1:
            return matches[0].aliases
        return None

    def _env_at(self, scope: Scope, node: exp.Expression) -> Env | None:
        """What `node` sees by where it is in `scope`'s FROM clause:
        - in a JOIN's ON: that join's two sides, joined (a USING merge further right does
          not exist yet);
        - inside a FROM item (LATERAL subquery, function arguments): the items before it,
          i.e. earlier comma groups and, unless it is the right side of a RIGHT/FULL JOIN,
          the left side of its join;
        - anywhere else (SELECT list, WHERE, ...): None, the whole FROM clause."""
        select = scope.expression
        if from_clause(scope) is None:
            return None
        state = self._from(scope)
        child, parent = node, node.parent
        while parent is not None and child is not select:
            if isinstance(parent, exp.Join):
                info = state.joins.get(id(parent))
                if child is parent.this:
                    if info is None:  # an item after a comma
                        return state.before(state.comma_group[id(parent)])
                    if info.side in ("RIGHT", "FULL"):
                        return state.before(info.group)
                    return _concat([state.before(info.group), info.left])
                if info is not None:
                    return info.on
            elif isinstance(parent, exp.From):
                return Env(frozenset(), [], False)  # the first FROM item sees nothing
            child, parent = parent, parent.parent
        return None

    def _from(self, scope: Scope) -> _FromState:
        key = id(scope)
        if key not in self._joined:
            self._joined[key] = self._evaluate_from(scope)
        return self._joined[key]

    def _evaluate_from(self, scope: Scope) -> _FromState:
        state = _FromState()
        clause = from_clause(scope)
        if clause is None:
            return state
        sources = selected(scope)
        first, joins = clause
        group_joins: list[exp.Join] = []
        for join in [*joins, None]:
            if join is None or _is_comma(join):
                state.groups.append(
                    self._tree_env(first, group_joins, sources, len(state.groups), state)
                )
                if join is not None:
                    state.comma_group[id(join)] = len(state.groups)
                    first, group_joins = join.this, []
            else:
                group_joins.append(join)
        return state

    def _tree_env(
        self,
        first: exp.Expression,
        joins: list[exp.Join],
        sources: dict[str, Source],
        group: int,
        state: _FromState,
    ) -> Env:
        """A join tree's columns, recording what each JOIN's ON and right side see."""
        left = self._item_env(first, sources, group, state)
        for join in joins:
            right = self._item_env(join.this, sources, group, state)
            joined = self._join_columns(left, right, join, state)
            on = Env(left.aliases | right.aliases, joined, left.opaque or right.opaque)
            state.joins[id(join)] = _JoinInfo(group, join.side, left, on)
            left = on
        return left

    def _item_env(
        self, expression: exp.Expression, sources: dict[str, Source], group: int, state: _FromState
    ) -> Env:
        # The first table of a parenthesized join carries its joins but is a plain item.
        if (tree := _join_tree(expression)) is not None:
            return self._tree_env(tree[0], tree[1], sources, group, state)
        expression = _unparenthesized(expression)
        alias = expression.alias_or_name
        source = sources.get(alias)
        names = self.source_names(source) if source is not None else None
        columns = [JoinedColumn(n, (alias,)) for n in names or []]
        return Env(frozenset({alias}), columns, names is None)

    def _aliased_join_outputs(self, scope: Scope) -> list[OutputColumn]:
        sources = selected(scope)
        env = self._from(scope).all()
        columns = []
        for column in env.columns:
            origins = {
                self._source_field(sources[alias], column.name, frozenset(), False)
                for alias in column.aliases
            }
            origin = origins.pop() if len(origins) == 1 else None
            columns.append(OutputColumn(column.name, scope, None, origin))
        return columns

    @staticmethod
    def _join_columns(
        left: Env, right: Env, join: exp.Join, state: _FromState
    ) -> list[JoinedColumn]:
        """`left JOIN right` columns: USING / NATURAL columns merged first, then the rest."""
        if join.method == "NATURAL":
            right_names = {c.name for c in right.columns}
            using = [c.name for c in left.columns if c.name in right_names]
        else:
            using = [i.name for i in join.args.get("using") or []]
        merged = []
        for name in using:
            left_matches = [c for c in left.columns if c.name == name]
            right_matches = [c for c in right.columns if c.name == name]
            # PostgreSQL reports the left side first, and only one problem per column.
            if not left.opaque and len(left_matches) != 1:
                state.problems.append(UsingProblem(name, "left", bool(left_matches)))
            elif not right.opaque and len(right_matches) != 1:
                state.problems.append(UsingProblem(name, "right", bool(right_matches)))
            left_origins = tuple(a for c in left_matches for a in c.aliases)
            right_origins = tuple(a for c in right_matches for a in c.aliases)
            if left_origins and right_origins:
                state.equalities.append((join, name, left_origins, right_origins))
            origins = left_origins + right_origins
            merged.append(JoinedColumn(name, origins))
        return (
            merged
            + [c for c in left.columns if c.name not in using]
            + [c for c in right.columns if c.name not in using]
        )

    def outputs(self, scope: Scope) -> list[OutputColumn] | None:
        """Output columns of a derived table, CTE or set operation; None when unknown."""
        key = id(scope)
        if key not in self._outputs:
            self._outputs[key] = self._compute_outputs(scope)
        return self._outputs[key]

    def _compute_outputs(self, scope: Scope) -> list[OutputColumn] | None:
        expression = scope.expression
        columns: list[OutputColumn] | None
        if isinstance(expression, exp.SetOperation):
            arms = [self.outputs(s) for s in scope.set_operation_scopes]
            columns = arms[0] if arms else None
            if columns is not None and any(
                arm is not None and len(arm) != len(columns) for arm in arms[1:]
            ):
                raise SqlAnalysisError("Set operation arms must have the same number of columns.")
        elif isinstance(expression, exp.Values):
            width = len(expression.expressions[0].expressions) if expression.expressions else 0
            columns = [OutputColumn(f"column{i + 1}", scope, None) for i in range(width)]
        elif isinstance(expression, exp.Select):
            columns = self._select_outputs(scope, expression)
        elif isinstance(expression, exp.Lateral) and scope.subquery_scopes:
            columns = self.outputs(scope.subquery_scopes[0])
        elif isinstance(expression, exp.Table) and expression.args.get("joins"):
            columns = self._aliased_join_outputs(scope)
        else:
            columns = None  # table function (unnest, jsonb_each, ...): known only by name list
        aliases = _column_aliases(scope)
        if aliases:
            if columns is None:
                return [OutputColumn(name, scope, None) for name in aliases]
            if len(aliases) > len(columns):
                raise SqlAnalysisError("Output alias list has more names than the query columns.")
            names = aliases + [c.name for c in columns[len(aliases) :]]
            columns = [
                OutputColumn(n, c.scope, c.expression, c.origin)
                for n, c in zip(names, columns, strict=True)
            ]
        return columns

    def _select_outputs(self, scope: Scope, select: exp.Select) -> list[OutputColumn] | None:
        columns: list[OutputColumn] = []
        for projection in select.expressions:
            if not projection.is_star:
                columns.append(OutputColumn(output_name(projection) or "", scope, projection))
                continue
            if isinstance(projection, exp.Column) and projection.table:
                # alias.*: every column of that one item, merged USING columns included.
                source = selected(scope).get(projection.table)
                names = self.source_names(source) if source is not None else None
                if names is None:
                    return None
                columns.extend(
                    OutputColumn(n, scope, exp.column(n, table=projection.table, quoted=True))
                    for n in names
                )
                continue
            joined, opaque = self.joined_columns(scope)
            if opaque:
                return None  # SELECT * over an opaque source
            columns.extend(OutputColumn(c.name, scope, _column_ref(c)) for c in joined)
        return columns

    # lineage ----------------------------------------------------------------------------

    def field(
        self,
        scope: Scope,
        node: exp.Expression,
        seen: frozenset[tuple[int, str, str]] = frozenset(),
        text_cast: bool = False,
    ) -> FieldRef | None:
        """The Context field whose value `node` carries unchanged, or None (computed value,
        opaque or ambiguous source, recursive reference). Only value-preserving wrappers are
        followed (unwrap_preserving)."""
        self.budget.consume()
        node, crossed = unwrap_preserving(node)
        text_cast = text_cast or crossed
        if isinstance(node, exp.Cast) and (identity := user_type_identity(node.to)) is not None:
            origin = self.field(scope, node.this, seen, text_cast)
            return (
                origin if origin is not None and self.user_types.get(origin) == identity else None
            )
        if not isinstance(node, exp.Column) or node.is_star:
            return None
        marker = (id(scope), node.table, node.name)
        if marker in seen:
            self._field_cycles += 1
            return None  # recursive CTE: no single origin
        # Visibility can differ between ON/LATERAL/projection positions in one scope.
        key = (id(scope), id(node), text_cast)
        if key in self._fields:
            return self._fields[key]
        cycles = self._field_cycles
        result = self._resolve_field(scope, node, seen | {marker}, text_cast)
        # Cycle-cut results depend on the traversal path. Reuse only acyclic proofs.
        if cycles == self._field_cycles:
            self._fields[key] = result
        return result

    def _resolve_field(
        self,
        scope: Scope,
        node: exp.Column,
        seen: frozenset[tuple[int, str, str]],
        text_cast: bool,
    ) -> FieldRef | None:
        if node.table:
            source = self.find_source(scope, node.table, node)
            return (
                None if source is None else self._source_field(source, node.name, seen, text_cast)
            )
        for current, env in self.reachable(scope, node):
            matches, opaque = self.candidates(current, env, node.name)
            if len(matches) > 1 or (not matches and opaque):
                return None  # ambiguous (reported by the validator) or possibly opaque
            if matches:
                sources = selected(current)
                origins = {
                    self._source_field(sources[alias], node.name, seen, text_cast)
                    for alias in matches[0].aliases
                }
                # A merged USING column keeps a domain only when every side is that field.
                return origins.pop() if len(origins) == 1 else None
        return None

    def _source_field(
        self,
        source: Source,
        name: str,
        seen: frozenset[tuple[int, str, str]],
        text_cast: bool,
    ) -> FieldRef | None:
        if isinstance(source, exp.Table):
            names = self.source_names(source) if isinstance(source.this, exp.Identifier) else None
            if names is None or names.count(name) != 1:
                return None
            # The stored field behind a possibly renamed column (`orders AS o(x)`).
            ref = (source.name, self.tables[source.name][names.index(name)])
            return None if text_cast and ref not in self.string_fields else ref
        if not isinstance(source, Scope):
            return None
        outputs = self.outputs(source)
        matches = [i for i, c in enumerate(outputs or []) if c.name == name]
        if len(matches) != 1:
            return None  # unknown, opaque or ambiguous output (reported by the validator)
        return self._arm_field(source, matches[0], seen, text_cast)

    def _arm_field(
        self,
        scope: Scope,
        index: int,
        seen: frozenset[tuple[int, str, str]],
        text_cast: bool,
    ) -> FieldRef | None:
        """A set-operation value keeps its domain only when every arm reads the same field.
        `A UNION B UNION C` nests as `(A UNION B) UNION C`, so arms are followed down."""
        if not isinstance(scope.expression, exp.SetOperation):
            return self._output_field(self.outputs(scope), index, seen, text_cast)
        origins = {
            self._arm_field(arm, index, seen, text_cast) for arm in scope.set_operation_scopes
        }
        return origins.pop() if len(origins) == 1 else None

    def _output_field(
        self,
        outputs: list[OutputColumn] | None,
        index: int,
        seen: frozenset[tuple[int, str, str]],
        text_cast: bool,
    ) -> FieldRef | None:
        if outputs is None or index >= len(outputs):
            return None
        output = outputs[index]
        if output.origin is not None:
            return None if text_cast and output.origin not in self.string_fields else output.origin
        if output.expression is None:
            return None
        return self.field(output.scope, output.expression, seen, text_cast)


# Positions where a parenthesized query may return any number of columns.
_ANY_WIDTH = (
    exp.Subquery,  # the inner level of ((SELECT ...))
    exp.SetOperation,  # (SELECT a, b) UNION (SELECT c, d)
    exp.From,
    exp.Join,
    exp.Lateral,
    exp.Exists,
    exp.CTE,
)


def _innermost_query(node: exp.Subquery) -> exp.Expression | None:
    inner = node.this
    while isinstance(inner, exp.Subquery):
        inner = inner.this
    return inner if isinstance(inner, exp.Select | exp.SetOperation) else None


def _row_width(node: exp.Expression) -> int:
    """Elements of a row operand: `(a, b)` and `ROW(a, b)` have two, anything else one."""
    node = node.unnest()
    if isinstance(node, exp.Tuple):
        return len(node.expressions)
    if (
        isinstance(node, exp.Anonymous)
        and not isinstance(node.this, exp.Identifier)
        and node.name.lower() == "row"
    ):
        return len(node.expressions)
    return 1


def _check_scoped(ast: exp.Expression, roots: dict[int, Scope]) -> None:
    """Fail closed on queries sqlglot builds no scope for: their names could not be checked.
    They occur in a set operation's ORDER BY/LIMIT/OFFSET/FETCH, an aliased join's ON and a
    LATERAL VALUES list."""
    for query in ast.find_all(exp.Select, exp.SetOperation):
        if id(query) not in roots:
            raise SqlAnalysisError(
                "Sidewit cannot check a subquery in the ORDER BY/LIMIT/OFFSET/FETCH of a "
                "UNION, INTERSECT or EXCEPT, in the ON of an aliased join, or in a LATERAL "
                "VALUES list. Wrap the set operation in a derived table "
                "(SELECT * FROM (...) u LIMIT ...), move the join condition to WHERE, or use "
                "LATERAL (SELECT ...)."
            )


def _check_with_names(ast: exp.Expression) -> None:
    for with_ in ast.find_all(exp.With):
        names = [cte.alias_or_name for cte in with_.expressions]
        for name in names:
            if names.count(name) > 1:
                raise SqlAnalysisError(f"WITH query name '{name}' is specified more than once.")
    for table in ast.find_all(exp.Table):
        if table.this is None and not table.alias:
            # `ROWS FROM (...)`: sqlglot gives an unnamed one no name to resolve columns by.
            raise SqlAnalysisError("Give ROWS FROM (...) an alias, e.g. ROWS FROM (...) AS t(x).")


def _column_aliases(scope: Scope) -> list[str]:
    """Column alias list (`WITH r(n) AS ...`, `AS q(a, b)`) naming this query's outputs. An
    arm of a set operation takes the list of the whole operation; sqlglot resolves a
    recursive CTE's self-reference to an arm, which must still see the CTE's names."""
    expression = scope.expression
    while isinstance(expression.parent, exp.SetOperation):
        expression = expression.parent
    holder = expression.parent
    alias = holder.args.get("alias") if isinstance(holder, exp.CTE | exp.Subquery) else None
    if isinstance(alias, exp.TableAlias) and alias.columns:
        own = [c.name for c in alias.columns]
    else:
        own = list(scope.outer_columns)
    # `FROM cte AS x(a)` renames the first columns again, over the CTE's own list.
    reference = getattr(scope, "reference_columns", None) or []
    return reference + own[len(reference) :]


def _column_ref(column: JoinedColumn) -> exp.Column:
    """How a `*` output refers back to its FROM column: qualified for one origin, by bare
    name for a merged USING column (which resolves through joined_columns)."""
    if len(column.aliases) == 1:
        return exp.column(column.name, table=column.aliases[0], quoted=True)
    return exp.column(column.name, quoted=True)
