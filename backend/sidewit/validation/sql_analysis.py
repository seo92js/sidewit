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
from sidewit.postgres.functions import POSTGRES_FUNCTIONS
from sidewit.sql import AnalysisBudget
from sidewit.validation.output_names import output_name

FieldRef = tuple[str, str]
Source = exp.Table | Scope
ColumnRef = tuple[Source, int]  # an item of FROM and the position of its column


class SqlAnalysisError(Exception):
    """The query is structurally inconsistent (e.g. duplicate aliases in one FROM)."""


@dataclass(frozen=True)
class OutputColumn:
    name: str
    scope: Scope
    expression: exp.Expression | None  # None: no traceable expression (VALUES, column list)


@dataclass(frozen=True)
class JoinedColumn:
    """A column of a FROM clause. A JOIN USING / NATURAL column merges several origins, and has
    none when every side is opaque (an unknown table or function)."""

    name: str
    origins: tuple[tuple[str, int], ...]  # items by alias, and the position in each
    source: str | None  # the item PostgreSQL reads it from; None: any (FULL JOIN)

    @property
    def aliases(self) -> tuple[str, ...]:
        return tuple(alias for alias, _ in self.origins)


@dataclass(frozen=True)
class FunctionValue:
    """What a column of a function in FROM has the values of."""

    scope: Scope
    expression: exp.Expression
    elements: bool  # unnest(expression)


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


def from_clause(scope: Scope) -> tuple[exp.Expression, list[exp.Join]] | None:
    """(first item, joins) of a SELECT's FROM."""
    select = scope.expression
    from_ = select.args.get("from_") if isinstance(select, exp.Select) else None
    return None if from_ is None else (from_.this, select.args.get("joins") or [])


@dataclass(frozen=True)
class Env:
    """What a name sees at one position of a FROM clause: the visible items (by alias),
    their columns as joined at that point, and whether one of them is opaque."""

    aliases: frozenset[str]
    columns: list[JoinedColumn]
    opaque: bool


@dataclass(frozen=True)
class _JoinInfo:
    join: exp.Join
    group: int  # comma group of the join tree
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


def _join_tree(item: exp.Expression) -> tuple[exp.Expression, list[exp.Join]] | None:
    """`(a JOIN b ON ...)`: a Subquery of its first item, under which sqlglot nests the
    joins. (sql.py makes `(a JOIN b ON ...) AS j` a query.)"""
    first = item.this if isinstance(item, exp.Subquery) else None
    is_join = isinstance(first, exp.Subquery) or not isinstance(first, exp.Query | None)
    return (first, first.args["joins"]) if is_join else None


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
        self._fields: dict[tuple[int, int, bool], frozenset[FieldRef | None]] = {}
        self._field_cycles = 0
        # `FROM cte AS x(a, b)`, by id of that table: the CTE's scope as this reference has it.
        self._references: dict[int, Scope] = {}
        self._reference_names: dict[int, list[str]] = {}  # by id of the scope: `a` and `b`
        _check_with_names(ast)
        self.scopes = traverse_scope(ast)
        self._roots = {id(scope.expression): scope for scope in self.scopes}
        self._owners: dict[int, Scope | None] = {**self._roots}  # by id of a node above
        for scope in self.scopes:
            self._link_recursion(scope)
            self.selected(scope)  # duplicate aliases fail before any policy checks
        _check_scoped(ast, self._roots)
        self._outputs: dict[int, list[OutputColumn] | None] = {}
        # The columns that a `*` stands for, by id of their expression in `_outputs`: with
        # `SELECT id, id` in FROM, `*` has two of one name.
        self._expanded: dict[int, list[ColumnRef]] = {}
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
        self._check_scalar_subqueries(ast)

    def _link_recursion(self, scope: Scope) -> None:
        """sqlglot stands an empty scope of its first arm in for a recursive query where that
        reads itself: no name resolves there. It reads all of the query."""
        for name, source in scope.sources.items():
            if isinstance(source, Scope) and self._roots[id(source.expression)] is not source:
                query = source.expression.find_ancestor(exp.SetOperation)
                scope.sources[name] = self._roots[id(query)]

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
            parent, query = node.parent, node.this
            if not isinstance(query, exp.Select | exp.SetOperation):
                continue
            if parent is None or isinstance(parent, _ANY_WIDTH):
                continue
            compared = parent.parent if isinstance(parent, exp.Any | exp.All) else parent
            on_the_right = isinstance(parent, exp.Any | exp.All) or (
                node.arg_key in {"query", "expression"}  # IN (SELECT ...), = (SELECT ...)
                and isinstance(parent, exp.In | exp.Binary)
            )
            self._expect_width(query, _row_width(compared.this) if on_the_right else 1)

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
        while current is not None and id(current) not in self._owners:
            path.append(id(current))
            current = current.parent
        owner = None if current is None else self._owners[id(current)]
        self._owners.update(dict.fromkeys(path, owner))
        return owner

    def owned(self, scope: Scope, *types: type[exp.Expression]) -> Iterator[exp.Expression]:
        """Nodes of `types` in `scope` itself, not in nested scopes."""
        for node in scope.expression.find_all(*types):
            if node is not scope.expression and self.scope_of(node) is scope:
                yield node

    # columns ----------------------------------------------------------------------------

    def selected(self, scope: Scope) -> dict[str, Source]:
        """Sources in this scope's FROM/JOIN. `Scope.sources` also contains every CTE visible
        to the scope, which must not take part in column resolution."""
        try:
            sources = scope.selected_sources
        except OptimizeError as e:
            raise SqlAnalysisError(str(e)) from e
        return {name: self._reference(node, source) for name, (node, source) in sources.items()}

    def _reference(self, node: exp.Expression, source: Source) -> Source:
        """`FROM cte AS x(a, b)` renames the CTE's first columns for this reference only. The
        CTE's scope is shared by every reference, so this one gets a copy of its own."""
        names = _alias_columns(node) if isinstance(node, exp.Table) else []
        if not names or not isinstance(source, Scope):
            return source
        if id(node) not in self._references:
            reference = self._references[id(node)] = copy.copy(source)
            self._reference_names[id(reference)] = names
        return self._references[id(node)]

    def source_names(self, source: Source) -> list[str] | None:
        """Column names a FROM source exposes, or None when they cannot be known."""
        if isinstance(source, Scope):
            outputs = self.outputs(source)
            given = self._given_names(source)
            if outputs is None:
                return given or None
            return _renamed([c.name for c in outputs], given, "The query")
        if not isinstance(source.this, exp.Identifier):
            return function_columns(source)
        # Unknown Context tables are reported as unknown_resource by the caller.
        stored = self.tables.get(source.name)
        return None if stored is None else _renamed_columns(source, stored)

    def _given_names(self, scope: Scope) -> list[str]:
        """The column names that `WITH r(n) AS ...` or `AS q(a, b)` gives to a query, for those
        who read it."""
        holder = scope.expression.parent
        own = _alias_columns(holder) if isinstance(holder, exp.CTE | exp.Subquery) else []
        own = own or list(scope.outer_columns)
        # `FROM cte AS x(a)` renames the first columns again, over the CTE's own list.
        reference = self._reference_names.get(id(scope), [])
        return reference + own[len(reference) :]

    def only_column(self, source: Source) -> str | None:
        """Of a function that returns one value: `e` of `jsonb_array_elements(items) AS e` is
        that value, not a row."""
        item = source.expression if isinstance(source, Scope) else source
        if not isinstance(item, exp.Unnest) and not (
            isinstance(item, exp.Table) and isinstance(item.this, exp.Func)
        ):
            return None
        names = function_columns(item) or [item.alias]
        return names[0] if len(names) == 1 else None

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
            source = self.selected(current).get(alias)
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

    def row_conditions(
        self, scope: Scope, alias: str
    ) -> tuple[list[tuple[exp.Expression, bool]], bool]:
        """The conditions a row of the FROM item `alias` has to meet to reach the result: WHERE,
        and the ON of an inner join or of an outer join that adds the item (of its other side,
        an outer join keeps every row). Each with whether an outer join has by then put NULLs in
        place of a missing row of the item, and whether one does so at all."""
        conditions, nulls = [], False
        for info in self._from(scope).joins.values():  # inner ones first
            if alias not in info.on.aliases:
                continue
            on, side = info.join.args.get("on"), info.join.side
            added = side == ("LEFT" if alias not in info.left.aliases else "RIGHT")
            if on is not None and (added or not side):
                conditions.append((on, nulls))
            nulls = nulls or added or side == "FULL"
        if (where := scope.expression.args.get("where")) is not None:
            conditions.append((where.this, nulls))
        return conditions, nulls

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
                if (info := state.joins.get(id(parent))) is None:  # an item after a comma
                    return state.before(state.comma_group[id(parent)])
                if child is not parent.this:
                    return info.on
                if parent.side in ("RIGHT", "FULL"):
                    return state.before(info.group)
                return _concat([state.before(info.group), info.left])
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
        sources = self.selected(scope)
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
            state.joins[id(join)] = _JoinInfo(join, group, left, on)
            left = on
        return left

    def _item_env(
        self, expression: exp.Expression, sources: dict[str, Source], group: int, state: _FromState
    ) -> Env:
        # The first table of a parenthesized join carries its joins but is a plain item.
        if (tree := _join_tree(expression)) is not None:
            return self._tree_env(*tree, sources, group, state)
        alias = expression.alias_or_name
        source = sources.get(alias)
        names = self.source_names(source) if source is not None else None
        columns = [JoinedColumn(n, ((alias, i),), alias) for i, n in enumerate(names or [])]
        return Env(frozenset({alias}), columns, names is None)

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
            left_origins = tuple(o for c in left_matches for o in c.origins)
            right_origins = tuple(o for c in right_matches for o in c.origins)
            if left_origins and right_origins:
                sides = [tuple(alias for alias, _ in o) for o in (left_origins, right_origins)]
                state.equalities.append((join, name, *sides))
            side = right_matches if join.side == "RIGHT" else left_matches
            source = side[0].source if len(side) == 1 and join.side != "FULL" else None
            merged.append(JoinedColumn(name, left_origins + right_origins, source))
        return (
            merged
            + [c for c in left.columns if c.name not in using]
            + [c for c in right.columns if c.name not in using]
        )

    def outputs(self, scope: Scope) -> list[OutputColumn] | None:
        """Output columns of a query by the names they have in it (ORDER BY can use those);
        None when unknown."""
        key = id(scope)
        if key not in self._outputs:
            columns = self._outputs[key] = self._compute_outputs(scope)
            for arm in scope.set_operation_scopes[1:]:  # may read `scope`, if that is recursive
                others = self.outputs(arm)
                if columns is not None and others is not None and len(others) != len(columns):
                    raise SqlAnalysisError(
                        "Set operation arms must have the same number of columns."
                    )
        return self._outputs[key]

    def _compute_outputs(self, scope: Scope) -> list[OutputColumn] | None:
        expression = scope.expression
        if isinstance(expression, exp.SetOperation):
            return self.outputs(scope.set_operation_scopes[0])
        if isinstance(expression, exp.Values):
            width = len(expression.expressions[0].expressions) if expression.expressions else 0
            return [OutputColumn(f"column{i + 1}", scope, None) for i in range(width)]
        if isinstance(expression, exp.Select):
            return self._select_outputs(scope, expression)
        if isinstance(expression, exp.Lateral) and scope.subquery_scopes:
            return self.outputs(scope.subquery_scopes[0])
        names = function_columns(expression)  # unnest(...)
        return None if names is None else [OutputColumn(n, scope, None) for n in names]

    def _select_outputs(self, scope: Scope, select: exp.Select) -> list[OutputColumn] | None:
        columns: list[OutputColumn] = []
        for projection in select.expressions:
            if not projection.is_star:
                columns.append(OutputColumn(output_name(projection) or "", scope, projection))
                continue
            if isinstance(projection, exp.Column) and projection.table:
                # alias.*: every column of that one item, merged USING columns included.
                alias = projection.table
                source = self.selected(scope).get(alias)
                names = self.source_names(source) if source is not None else None
                if names is None:
                    return None
                found = [JoinedColumn(n, ((alias, i),), alias) for i, n in enumerate(names)]
            else:
                found, opaque = self.joined_columns(scope)
                if opaque:
                    return None  # SELECT * over an opaque source
            for column in found:
                reference = _column_ref(column)
                self._expanded[id(reference)] = self._origins(scope, column)
                columns.append(OutputColumn(column.name, scope, reference))
        return columns

    def named_outputs(self, scope: Scope) -> list[OutputColumn]:
        """The output columns of a query, or only the written ones when a `*` has others that
        cannot be known."""
        outputs = self.outputs(scope)
        if outputs is not None:
            return outputs
        query = scope.expression
        written = query.expressions if isinstance(query, exp.Select) else []
        return [
            OutputColumn(output_name(projection) or "", scope, projection) for projection in written
        ]

    def same_value(self, columns: list[OutputColumn]) -> bool:
        """Whether PostgreSQL has the same expression for all these outputs of one SELECT, as
        for `id`, `o.id` and the `id` of `*`."""
        first, *others = [self._qualified(column) for column in columns]
        return first is not None and all(other == first for other in others)

    def _qualified(self, column: OutputColumn) -> exp.Expression | None:
        """The expression of an output, with its FROM columns written in full. None if that does
        not tell which column it is: `*` can have two with one name."""
        if column.expression is None:
            return None
        full = column.expression.copy()
        for part in full.find_all(exp.Identifier):
            part.set("quoted", False)  # names are as stored
        nodes = zip(column.expression.find_all(exp.Column), full.find_all(exp.Column), strict=True)
        for original, name in nodes:
            if self.scope_of(original) not in (column.scope, None):
                continue
            matches, _ = self.candidates(column.scope, None, name.name)
            if name.table:
                matches = [match for match in matches if name.table in match.aliases]
            if len(matches) > 1:
                return None
            if name.table:
                continue
            if matches:
                if matches[0].source is not None:
                    name.set("table", exp.to_identifier(matches[0].source))
                continue
            source = self.find_source(column.scope, name.name, original)
            if source is not None and (only := self.only_column(source)):
                name.set("table", name.this)
                name.set("this", exp.to_identifier(only))
        return full.unalias().unnest()

    # lineage ----------------------------------------------------------------------------

    def column_sources(self, scope: Scope, column: exp.Column) -> list[ColumnRef]:
        """What a reference reads: a column of one FROM item, or of each that JOIN USING merged.
        Empty if that cannot be known: the name is ambiguous (reported by the validator) or
        may be one of an opaque item."""
        if (expanded := self._expanded.get(id(column))) is not None:
            return expanded
        if column.table:
            source = self.find_source(scope, column.table, column)
            names = self.source_names(source) if source is not None else None
            if names is None or names.count(column.name) != 1:
                return []
            return [(source, names.index(column.name))]
        opaque = False
        for current, env in self.reachable(scope, column):
            matches, opaque = self.candidates(current, env, column.name)
            if matches:
                return self._origins(current, matches[0]) if len(matches) == 1 else []
            if opaque:
                break
        source = self.find_source(scope, column.name, column)
        if source is None or not self.only_column(source):
            return []
        # `u` of `unnest(days) AS u` is opaque itself, as the array could hold rows.
        return [] if opaque and self.source_names(source) is not None else [(source, 0)]

    def _origins(self, scope: Scope, column: JoinedColumn) -> list[ColumnRef]:
        sources = self.selected(scope)
        return [(sources[alias], position) for alias, position in column.origins]

    def stored_field(self, column: ColumnRef) -> FieldRef | None:
        """The field behind a column of a Context table, also if renamed (`orders AS o(x)`)."""
        source, position = column
        if not isinstance(source, exp.Table) or not isinstance(source.this, exp.Identifier):
            return None
        stored = self.tables.get(source.name) or []
        return (source.name, stored[position]) if position < len(stored) else None

    def function_value(self, column: ColumnRef) -> FunctionValue | None:
        """The call that a column of a function in FROM comes from. None for the number WITH
        ORDINALITY adds, a further column of an array's rows and any other column."""
        source, position = column
        item = source.expression if isinstance(source, Scope) else source
        scope = self.scope_of(item)
        if scope is None or not isinstance(item, exp.Table | exp.Unnest):
            return None
        for function in _functions(item):
            if isinstance(function, exp.Unnest):
                if position < len(function.expressions):
                    return FunctionValue(scope, function.expressions[position], True)
                position -= len(function.expressions)
            else:
                width = len(OUTPUT_PARAMETERS.get(output_name(function.this), [""]))
                if position < width:
                    return FunctionValue(scope, function.this, False)
                position -= width
        return None

    def written(self, column: ColumnRef) -> list[tuple[Scope, exp.Expression] | None]:
        """What a column of a query is: an expression in its scope, or one of each arm of a set
        operation and each row of VALUES. None where that cannot be known."""
        source, position = column
        query = source.expression if isinstance(source, Scope) else None
        if isinstance(query, exp.Lateral) and source.subquery_scopes:
            return self.written((source.subquery_scopes[0], position))
        if isinstance(query, exp.SetOperation):
            arms = source.set_operation_scopes
            return [written for arm in arms for written in self.written((arm, position))]
        if isinstance(query, exp.Values):
            return [(source, row.expressions[position]) for row in query.expressions]
        outputs = self.outputs(source) if query is not None else None
        output = outputs[position] if outputs and position < len(outputs) else None
        if output is None or output.expression is None:
            return [None]
        return [(output.scope, output.expression)]

    def field(self, scope: Scope, node: exp.Expression) -> FieldRef | None:
        """The Context field whose value `node` carries unchanged, or None (computed value,
        opaque or ambiguous source). Only value-preserving wrappers are followed
        (unwrap_preserving). A merged USING column or one of a set operation keeps a domain
        only when every side or arm is that field."""
        origins = self._origin_fields(scope, node)
        return next(iter(origins)) if len(origins) == 1 else None

    def _origin_fields(
        self,
        scope: Scope,
        node: exp.Expression,
        seen: frozenset[tuple[int, int, bool]] = frozenset(),
        text_cast: bool = False,
    ) -> frozenset[FieldRef | None]:
        """The fields whose values `node` may carry; None stands for any other value."""
        self.budget.consume()
        node, crossed = unwrap_preserving(node)
        text_cast = text_cast or crossed
        if isinstance(node, exp.Cast) and (identity := user_type_identity(node.to)) is not None:
            return frozenset(
                origin if origin is not None and self.user_types.get(origin) == identity else None
                for origin in self._origin_fields(scope, node.this, seen, text_cast)
            )
        if not isinstance(node, exp.Column) or node.is_star:
            return frozenset({None})
        # Visibility can differ between ON/LATERAL/projection positions in one scope.
        key = (id(scope), id(node), text_cast)
        if key in seen:
            self._field_cycles += 1
            return frozenset()  # a recursive query hands on values of its other arms
        if key in self._fields:
            return self._fields[key]
        cycles = self._field_cycles
        columns = self.column_sources(scope, node)
        origins = {
            origin
            for column in columns
            for origin in self._column_fields(column, seen | {key}, text_cast)
        }
        result = frozenset(origins if columns else {None})
        # Cycle-cut results depend on the traversal path. Reuse only acyclic proofs.
        if cycles == self._field_cycles:
            self._fields[key] = result
        return result

    def _column_fields(
        self, column: ColumnRef, seen: frozenset[tuple[int, int, bool]], text_cast: bool
    ) -> Iterator[FieldRef | None]:
        if (field := self.stored_field(column)) is not None:
            yield None if text_cast and field not in self.string_fields else field
            return
        for written in self.written(column):
            if written is None:
                yield None
            else:
                yield from self._origin_fields(*written, seen, text_cast)


# Functions that return a row, or a value with a name of its own.
_ROW_FUNCTIONS = {"json_each", "jsonb_each"}
OUTPUT_PARAMETERS = {
    **dict.fromkeys(_ROW_FUNCTIONS, ["key", "value"]),
    **dict.fromkeys(("json_array_elements", "jsonb_array_elements"), ["value"]),
}


def function_columns(item: exp.Expression) -> list[str] | None:
    """The columns of a function in FROM, which PostgreSQL names after the alias or the
    function; None when they cannot be known: unnest without a list of names, as its array may
    hold rows, and a function outside the policy."""
    given = _alias_columns(item)
    ordinality = bool(item.args.get("ordinality") or item.args.get("offset"))
    parts = _functions(item)
    names: list[str] = []
    unnested = False
    for part in parts:
        if isinstance(part, exp.Unnest):
            unnested = True
            names += ["unnest"] * len(part.expressions)
            continue
        name = output_name(part.this)  # None: syntax of its own, such as EXTRACT
        one = item.alias if len(parts) == 1 else name
        if one is None or name not in POSTGRES_FUNCTIONS | {None}:
            return given or None
        names += OUTPUT_PARAMETERS.get(name, [one])
    if unnested:
        if not given:
            return None
        names += ["unnest"] * (len(given) - ordinality - len(names))
    return _renamed_columns(item, names + ["ordinality"] * ordinality)


def _functions(item: exp.Expression) -> list[exp.Expression]:
    """The functions of `ROWS FROM (a(), b())`, or the only one."""
    return [item] if isinstance(item, exp.Unnest) or item.this else item.args["rows_from"]


def _alias_columns(item: exp.Expression) -> list[str]:
    """`x` and `s` of `orders AS o(x, s)`."""
    alias = item.args.get("alias")
    names = [column.name for column in alias.columns] if isinstance(alias, exp.TableAlias) else []
    # Of `unnest(a) WITH ORDINALITY AS t(x, n)`, sqlglot keeps `n` apart.
    last = item.args.get("offset") if isinstance(item, exp.Unnest) else None
    return [*names, last.name] if isinstance(last, exp.Identifier) else names


def _renamed_columns(item: exp.Expression, names: list[str]) -> list[str]:
    return _renamed(names, _alias_columns(item), f"'{item.alias_or_name}'")


def _renamed(names: list[str], given: list[str], what: str) -> list[str]:
    """`orders AS o(x, s)` renames the first columns; the rest keep their names."""
    if len(given) > len(names):
        raise SqlAnalysisError(f"{what} has {len(names)} columns but {len(given)} column aliases.")
    return given + names[len(given) :]


# Positions where a parenthesized query may return any number of columns.
_ANY_WIDTH = (
    exp.Subquery,  # the first item of ((SELECT ...) a JOIN b ON ...)
    exp.SetOperation,  # (SELECT a, b) UNION (SELECT c, d)
    exp.From,
    exp.Join,
    exp.Lateral,
    exp.Exists,
    exp.CTE,
)


def _row_width(node: exp.Expression) -> int:
    """Elements of a row operand: `(a, b)` has two, anything else one."""
    node = node.unnest()
    return len(node.expressions) if isinstance(node, exp.Tuple) else 1


def _check_scoped(ast: exp.Expression, roots: dict[int, Scope]) -> None:
    """Fail closed on queries sqlglot builds no scope for: their names could not be checked.
    They occur in a set operation's ORDER BY/LIMIT/OFFSET/FETCH."""
    for query in ast.find_all(exp.Select, exp.SetOperation):
        if id(query) not in roots:
            raise SqlAnalysisError(
                "Sidewit cannot check a subquery in the ORDER BY/LIMIT/OFFSET/FETCH of a "
                "UNION, INTERSECT or EXCEPT. Wrap the set operation in a derived table: "
                "SELECT * FROM (...) u LIMIT ...."
            )


def _check_with_names(ast: exp.Expression) -> None:
    for with_ in ast.find_all(exp.With):
        names = [cte.alias_or_name for cte in with_.expressions]
        for name in names:
            if names.count(name) > 1:
                raise SqlAnalysisError(f"WITH query name '{name}' is specified more than once.")


def _column_ref(column: JoinedColumn) -> exp.Column:
    """How a `*` output refers back to its FROM column: qualified for one origin, by bare
    name for a merged USING column (which resolves through joined_columns)."""
    if len(column.aliases) == 1:
        return exp.column(column.name, table=column.aliases[0], quoted=True)
    return exp.column(column.name, quoted=True)
