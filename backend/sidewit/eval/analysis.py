"""Deterministic SQL facts for golden expectations, not a proof of SQL equivalence.

Each place that reads a table is a `Read`, and a condition counts as what it says of the rows
read there. So it makes no difference how or where a condition is written (WHERE, a join, a
derived table, a semijoin), and a condition on rows the answer leaves out (NOT IN, EXCEPT, one
branch of an OR) says nothing. Independent of the validator's lineage code on purpose: a
validator bug must not hide the same mistake from scoring.
"""

from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import reduce
from itertools import permutations
from typing import NamedTuple

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.schema import MappingSchema

from sidewit.domain.context import ContextDefinition
from sidewit.domain.dialect import Dialect
from sidewit.sql import COMPLEXITY_MESSAGE, SQLGLOT, SqlError, parse_query
from sidewit.validation.comparisons import FLIPPED, NEGATED
from sidewit.validation.functions import function_name, is_aggregate
from sidewit.validation.sql_validator import is_current_time

_OPS: dict[type[exp.Expression], str] = {
    exp.EQ: "=",
    exp.NEQ: "!=",
    # IS [NOT] DISTINCT FROM: the null-safe forms compare the same values.
    exp.NullSafeEQ: "=",
    exp.NullSafeNEQ: "!=",
    exp.GT: ">",
    exp.GTE: ">=",
    exp.LT: "<",
    exp.LTE: "<=",
}
# Each use of a CTE is read on its own, and joined UNIONs multiply their parts, so a short
# statement can ask for many of them.
_MAX_QUERIES = _MAX_PARTS = 1000


@dataclass(frozen=True)
class Parameter:
    name: str


# What a field is compared with. None: neither a literal nor a parameter.
Operand = str | bool | Decimal | Parameter | None


class Comparison(NamedTuple):
    """A test of a field. Besides the comparison operators, `op` is "in" or "not in" (a list or
    an array), "is null", "is not null", or "other": a test that is not read."""

    field: str
    op: str
    operands: tuple[Operand, ...] = ()


@dataclass(eq=False)
class Read:
    """One place that reads a table, and what each of its rows met to count."""

    table: str
    comparisons: set[Comparison] = field(default_factory=set)


@dataclass
class SqlFacts:
    resources: set[str] = field(default_factory=set)
    fields: set[str] = field(default_factory=set)
    joins: set[frozenset[str]] = field(default_factory=set)
    aggregates: set[tuple[str, str, bool]] = field(default_factory=set)
    group_by: set[str] = field(default_factory=set)
    # Every place that must meet a condition on its table. A part of the answer that should read
    # a table and does not is listed as a read without any comparison.
    reads: list[Read] = field(default_factory=list)
    # Every test of a field in a condition, also one that does not hold for every row.
    tests: set[Comparison] = field(default_factory=set)
    literals: list[str | bool | Decimal] = field(default_factory=list)
    constructs: set[str] = field(default_factory=set)


class AnalysisError(Exception):
    pass


def analyze(
    statement: str,
    dialect: Dialect,
    context: ContextDefinition,
    nulls: frozenset[str] = frozenset(),
) -> SqlFacts:
    """`nulls`: parameters bound to null, which open a null guard (`:x IS NULL OR ...`)."""
    try:
        query = parse_query(statement, dialect)
        ast = query.tree
        outer_joins = any(join.side for join in ast.find_all(exp.Join))
        reader = _Reader(context, nulls, outer_joins)
        facts = reader.facts
        if query.selects_star:
            facts.constructs.add("select_star")
        if any(is_current_time(node) for node in ast.walk()):
            facts.constructs.add("relative_time_function")
        facts.literals = [
            value
            for node in ast.walk()
            if isinstance(node, exp.Literal | exp.Boolean | exp.Neg)
            and not isinstance(node.parent, exp.Neg)
            and (value := _literal(node)) is not None
        ]
        schema = {r.name: {f.name: "TEXT" for f in r.fields} for r in context.resources}
        reader.read(
            qualify(
                ast,
                schema=MappingSchema(schema, dialect=SQLGLOT[dialect], normalize=False),
                dialect=SQLGLOT[dialect],
                validate_qualify_columns=True,
                quote_identifiers=False,
                identify=False,
            )
        )
        return facts
    except RecursionError:
        raise AnalysisError(COMPLEXITY_MESSAGE) from None
    except (SqlError, SqlglotError) as e:
        raise AnalysisError(f"SQL could not be analyzed: {e}") from e


# What is known of rows ----------------------------------------------------------------------

_Origin = tuple[Read, str]
# The fields a column holds, one for each part of a UNION. None: something else than a field.
_Column = frozenset[_Origin | None]
_NOT_A_FIELD: _Column = frozenset({None})


@dataclass(eq=False)
class _Source:
    """An item of a FROM clause: a table, or a query with its columns."""

    read: Read | None = None
    columns: dict[str, _Column] = field(default_factory=dict)

    def column(self, name: str) -> _Column:
        if self.read is not None:
            return frozenset({(self.read, name.lower())})
        return self.columns.get(name, _NOT_A_FIELD)


class _Compared(NamedTuple):
    """A test of a column, as in `Comparison`."""

    column: _Column
    op: str
    operands: tuple[Operand, ...] = ()


class _Equal(NamedTuple):
    columns: frozenset[_Column]


# A `_Source` is the fact that the item had a row: an outer join may leave it without one.
_Fact = _Compared | _Equal | _Source


class _Part(NamedTuple):
    """What the rows of one part of a UNION come from."""

    made_of: frozenset[Read] = frozenset()
    shown: frozenset[Read] = frozenset()  # by the queries that give a value of the row
    deciding: frozenset[Read] = frozenset()  # which rows there are (a semijoin)

    def reads(self) -> frozenset[Read]:
        return self.made_of | self.shown | self.deciding

    def judged(self) -> frozenset[Read]:
        """The reads that must meet a condition: those that only decide speak for their table
        if the rows are not made of it."""
        tables = {read.table for read in self.made_of}
        return self.made_of | self.shown | {r for r in self.deciding if r.table not in tables}


class _Rows(NamedTuple):
    """What holds for each row at one point of a statement."""

    facts: frozenset[_Fact] = frozenset()
    tests: frozenset[_Compared] = frozenset()  # also those that do not hold for each row
    parts: frozenset[_Part] = frozenset({_Part()})

    def only_deciding(self) -> "_Rows":
        return self._replace(parts=frozenset(_Part(deciding=p.reads()) for p in self.parts))

    def left_out(self) -> "_Rows":
        """What these rows say of an answer without them: which fields decide that."""
        return _Rows(tests=frozenset(_Compared(test.column, "other") for test in self.tests))

    def judged(self) -> frozenset[Read]:
        """The reads that must meet a condition. Parts that read a table in common answer the
        same question: what only one of them reads is missing in the other."""
        parts = [part.judged() for part in self.parts]
        tables = {frozenset(read.table for read in part) for part in parts}
        missing = {table for a, b in permutations(tables, 2) if a & b for table in a - b}
        return frozenset().union(*parts, map(Read, missing))


def _both(a: _Rows, b: _Rows) -> _Rows:
    if len(a.parts) * len(b.parts) > _MAX_PARTS:
        raise AnalysisError(COMPLEXITY_MESSAGE)
    parts = frozenset(
        _Part(*(ours | theirs for ours, theirs in zip(p, q, strict=True)))
        for p in a.parts
        for q in b.parts
    )
    return _Rows(a.facts | b.facts, a.tests | b.tests, parts)


def _and(a: _Rows | bool, b: _Rows | bool) -> _Rows | bool:
    if isinstance(a, bool):
        return b if a else False
    if isinstance(b, bool):
        return a if b else False
    return _both(a, b)


def _or(a: _Rows | bool, b: _Rows | bool) -> _Rows | bool:
    """Rows of either side: only what both say holds."""
    if isinstance(a, bool):
        return True if a else b
    if isinstance(b, bool):
        return True if b else a
    facts, tests = a.facts & b.facts, a.tests | b.tests
    for side, other in ((a, b), (b, a)):
        for fact in side.facts:
            # `x <> 'A' OR x IS NULL` is `x IS DISTINCT FROM 'A'`.
            if isinstance(fact, _Compared) and fact.op in {"!=", "not in"}:
                if (null := _Compared(fact.column, "is null")) in other.facts:
                    facts, tests = facts | {fact}, tests - {null}
    return _Rows(facts, tests)


def _field(column: _Column | None) -> str | None:
    """The one field a column holds, if it does."""
    names = {f"{origin[0].table}.{origin[1]}" if origin else None for origin in column or ()}
    return names.pop() if len(names) == 1 else None


def _about(facts: frozenset[_Fact], reads: Iterable[Read]) -> frozenset[_Fact]:
    """The facts that speak only of these reads."""
    own = set(reads)

    def inside(column: _Column) -> bool:
        return all(origin is None or origin[0] in own for origin in column)

    return frozenset(
        fact
        for fact in facts
        if (isinstance(fact, _Compared) and inside(fact.column))
        or (isinstance(fact, _Equal) and all(inside(column) for column in fact.columns))
    )


# Reading a statement ------------------------------------------------------------------------


class _Names:
    """What a query can name: its FROM items and CTEs, then those of the queries around it."""

    def __init__(self, around: "_Names | None" = None) -> None:
        self.around = around
        self.sources: dict[str, _Source] = {}
        self.ctes: dict[str, tuple[exp.Query, list[str], _Names]] = {}
        self.wanted: dict[str, set[str]] = defaultdict(set)  # columns used of each item
        self.start: exp.Query | None = None  # the first part of a recursive query
        self.correlated = False  # a column of a query around this one was used

    def source(self, name: str) -> _Source | None:
        if name in self.sources:
            return self.sources[name]
        if self.around is None:
            return None
        self.correlated = True
        return self.around.source(name)

    def cte(self, name: str) -> "tuple[exp.Query, list[str], _Names] | None":
        if name in self.ctes:
            return self.ctes[name]
        return self.around.cte(name) if self.around is not None else None


class _OuterSide(NamedTuple):
    """The side of an outer join whose rows may be missing."""

    rows: _Rows
    sources: tuple[_Source, ...]
    on: _Rows


class _Joined(NamedTuple):
    """FROM items joined so far."""

    rows: _Rows = _Rows()
    sources: tuple[_Source, ...] = ()
    outer: tuple[_OuterSide, ...] = ()


class _Reader:
    def __init__(self, context: ContextDefinition, nulls: frozenset[str], outer_joins: bool):
        self.context, self.nulls, self.outer_joins = context, nulls, outer_joins
        self.facts = SqlFacts()
        self.reads: list[Read] = []
        self.queries = 0
        self.keys = set()
        for resource in context.resources:
            key = [f.name for f in resource.fields if f.primary_key]
            if len(key) == 1:
                self.keys.add((resource.name.lower(), key[0].lower()))

    def read(self, statement: exp.Query) -> None:
        rows, _ = self._query(statement, _Names())
        equal: dict[_Origin, set[_Origin]] = {}
        for fact in rows.facts:
            if isinstance(fact, _Equal) and all(
                len(c) == 1 and None not in c for c in fact.columns
            ):
                origins = [origin for column in fact.columns for origin in column]
                merged = set().union(*(equal.get(origin, {origin}) for origin in origins))
                equal.update(dict.fromkeys(merged, merged))

        def spread(facts: Iterable[_Fact]) -> Iterator[tuple[Read, Comparison]]:
            """Equal columns meet the same comparisons."""
            for fact in facts:
                for origin in fact.column if isinstance(fact, _Compared) else ():
                    for read, name in equal.get(origin, {origin}) if origin else ():
                        yield read, Comparison(f"{read.table}.{name}", fact.op, fact.operands)

        # Reads of one table with an equal primary key read the same row.
        same = {
            read: {other for other, key in origins if (other.table, key) == (read.table, name)}
            for (read, name), origins in equal.items()
            if (read.table, name) in self.keys
        }
        for read, comparison in spread(rows.facts):
            for row in same.get(read, {read}):
                row.comparisons.add(comparison)
        self.facts.reads = list(rows.judged())
        self.facts.tests = {comparison for _, comparison in spread(rows.tests)}
        self.facts.resources = {read.table for read in self.reads}

    # Queries

    def _query(
        self, query: exp.Query, names: _Names, needed: set[int] | None = None
    ) -> tuple[_Rows, list[_Column]]:
        """The rows of a query and its columns. `needed`: the columns its reader uses."""
        self.queries += 1
        if self.queries > _MAX_QUERIES:
            raise AnalysisError(COMPLEXITY_MESSAGE)
        with_ = query.args.get("with_")
        for cte in with_.expressions if with_ else ():
            body, columns, inner = cte.this, cte.alias_column_names, _Names(names)
            if with_.recursive and isinstance(body, exp.SetOperation):
                # Inside, the name stands for rows that all go back to the first part.
                inner.ctes[cte.alias] = (body.this, columns or _output_names(body), names)
                inner.start = body.this
            names = _Names(names)
            names.ctes[cte.alias] = (body, columns, inner)
        if isinstance(query, exp.Subquery):
            return self._query(query.this, names, needed)
        if isinstance(query, exp.SetOperation):
            return self._set_operation(query, names, needed)
        return self._select(query, names, needed)

    def _set_operation(
        self, query: exp.SetOperation, names: _Names, needed: set[int] | None
    ) -> tuple[_Rows, list[_Column]]:
        first = len(self.reads)
        left, columns = self._query(query.this, names, needed)
        second = len(self.reads)
        right, right_columns = self._query(query.expression, names, needed)
        if isinstance(query, exp.Except):
            return _both(left, right.left_out()), columns
        pairs = list(zip(columns, right_columns, strict=False))
        if isinstance(query, exp.Intersect):
            equal = _Rows(frozenset(_Equal(frozenset(pair)) for pair in pairs))
            return _both(_both(left, equal), right.only_deciding()), columns
        if names.start is query.this:
            rows = _both(left, right.only_deciding())
        else:
            rows = _Rows(tests=left.tests | right.tests, parts=left.parts | right.parts)
        # Each query speaks of its own rows; of the rows around them only what both say holds.
        facts = (
            left.facts & right.facts
            | _about(left.facts, self.reads[first:second])
            | _about(right.facts, self.reads[second:])
        )
        return rows._replace(facts=facts), [a | b for a, b in pairs]

    def _select(
        self, select: exp.Select, around: _Names, needed: set[int] | None
    ) -> tuple[_Rows, list[_Column]]:
        names = _Names(around)
        outputs = [e for i, e in enumerate(select.expressions) if needed is None or i in needed]
        clauses = [e for e in select.iter_expressions() if e.arg_key != "expressions"]
        for part in (*outputs, *clauses):
            for column in part.find_all(exp.Column):
                names.wanted[column.table].add(column.name)
        joined = _Joined()
        if from_ := select.args.get("from_"):
            joined = self._joined(from_.this, select.args.get("joins"), names)
        rows = joined.rows
        for filter_ in ("where", "having"):
            if condition := select.args.get(filter_):
                rows = _both(rows, self._kept(condition.this, names))
        used = {names.sources.get(c.table) for e in outputs for c in _own(e, exp.Column)}
        rows = self._with_outer_sides(rows, joined.outer, used)
        columns = []
        for index, output in enumerate(select.expressions):
            columns.append(self._column(output, names) or _NOT_A_FIELD)
            inside = self._queries_in(output, names)
            if needed is None or index in needed:
                rows = _both(rows, inside)
        for clause in clauses:
            if clause.arg_key not in {"with_", "from_", "joins", "where", "having"}:
                self._queries_in(clause, names)  # ORDER BY and others: no part of the answer
        self._describe(select, names)
        return rows, columns

    def _describe(self, select: exp.Select, names: _Names) -> None:
        """The facts of a SELECT that do not depend on what its rows are used for."""
        for part in select.iter_expressions():
            for column in _own(part, exp.Column):
                if ref := _field(self._column(column, names)):
                    self.facts.fields.add(ref)
        for aggregate in (a for e in select.expressions for a in _own(e, exp.Func)):
            if not is_aggregate(aggregate) or aggregate.find_ancestor(exp.Window) is not None:
                continue
            function, target = function_name(aggregate), aggregate.this
            distinct = isinstance(target, exp.Distinct)
            if distinct:
                target = target.expressions[0]
            ref = _field(self._column(target, names))
            if function == "count" and not distinct and self._counts_rows(target, ref):
                ref = "*"
            if ref:
                self.facts.aggregates.add((function, ref, distinct))
        if group := select.args.get("group"):
            for expression in group.expressions:
                if ref := _field(self._column(expression, names)):
                    self.facts.group_by.add(ref)

    def _counts_rows(self, target: exp.Expression, ref: str | None) -> bool:
        """COUNT of `*`, a literal or a field that is never null counts rows."""
        if isinstance(target, exp.Star | exp.Literal):
            return True
        if ref is None or self.outer_joins:
            return False
        table, name = ref.split(".")
        resource = self.context.find_resource(table)
        return resource is not None and any(
            f.name.lower() == name and (not f.nullable or f.primary_key) for f in resource.fields
        )

    # FROM

    def _joined(self, item: exp.Expression, joins: list[exp.Join] | None, names: _Names) -> _Joined:
        left = self._item(item, names)
        for join in joins or []:
            right = self._item(join.this, names)
            on = self._kept(join.args.get("on"), names)
            outer = left.outer + right.outer
            if join.side == "LEFT":
                left = left._replace(outer=(*outer, _OuterSide(right.rows, right.sources, on)))
            elif join.side == "RIGHT":
                left = right._replace(outer=(*outer, _OuterSide(left.rows, left.sources, on)))
            else:
                rows = _both(left.rows, right.rows)
                # FULL keeps the rows of both sides, whether they meet the condition or not.
                rows = _both(rows, _Rows(tests=on.tests) if join.side == "FULL" else on)
                left = _Joined(rows, left.sources + right.sources, outer)
        return left

    def _item(self, item: exp.Expression, names: _Names) -> _Joined:
        if isinstance(item, exp.Subquery) and not item.alias:
            return self._joined(item.this, item.this.args.get("joins"), names)
        query, columns, around = item.this, [], names
        if isinstance(item, exp.Table):
            cte = names.cte(item.name) if not item.db else None
            query, columns, around = cte or (query, columns, around)
        if isinstance(query, exp.Query):
            renamed = _renamed(_renamed(_output_names(query), columns), item.alias_column_names)
            wanted = names.wanted[item.alias_or_name]
            needed = {index for index, name in enumerate(renamed) if name in wanted}
            rows, values = self._query(query, around, needed)
            source = _Source(columns=dict(zip(renamed, values, strict=False)))
        elif isinstance(query, exp.Identifier):
            read = Read(item.name.lower())
            self.reads.append(read)
            # `orders AS o(a, b)` names the columns by position, which a Context does not have.
            source = _Source() if item.alias_column_names else _Source(read)
            rows = _Rows(parts=frozenset({_Part(frozenset({read}))}))
        else:
            rows, source = self._queries_in(item, names).only_deciding(), _Source()  # a function
        names.sources[item.alias_or_name] = source
        return _Joined(rows, (source,))

    def _with_outer_sides(
        self, rows: _Rows, waiting: tuple[_OuterSide, ...], used: set[_Source | None]
    ) -> _Rows:
        """Add the sides of outer joins that matter: a condition needs their row, or the
        SELECT list (`used`) reads them. Any other changes no value and leaves out no row."""
        certain = {fact for fact in rows.facts if isinstance(fact, _Source)}
        while taken := [side for side in waiting if (used | certain) & set(side.sources)]:
            for side in taken:
                needs = {fact for fact in side.on.facts if isinstance(fact, _Source)}
                if certain & set(side.sources):
                    # Without that row there is no result: the join is an inner join.
                    certain |= needs
                    on = side.on
                else:
                    # The other side keeps its rows, whatever the condition says of them.
                    used = used | needs
                    own = frozenset().union(*(part.reads() for part in side.rows.parts))
                    on = side.on._replace(facts=_about(side.on.facts, own))
                rows = _both(rows, _both(side.rows, on))
            waiting = tuple(side for side in waiting if side not in taken)
        return rows

    # Expressions

    def _column(self, node: exp.Expression, names: _Names) -> _Column | None:
        """Where a column comes from, also through a cast; None for any other expression."""
        node = _converted(node)
        if not isinstance(node, exp.Column) or node.is_star:
            return None
        source = names.source(node.table)
        return source.column(node.name) if source is not None else _NOT_A_FIELD

    def _queries_in(self, node: exp.Expression, names: _Names) -> _Rows:
        """The queries inside an expression. They give a value and leave out no row, so what
        they say of the rows around them does not hold."""
        rows = _Rows()
        for query in _own(node, exp.Query):
            first = len(self.reads)
            inner, _ = self._query(query, names)
            facts, part = _about(inner.facts, self.reads[first:]), _Part(shown=inner.judged())
            rows = _both(rows, _Rows(facts, inner.tests, frozenset({part})))
        return rows

    # Conditions

    def _kept(self, condition: exp.Expression | None, names: _Names) -> _Rows:
        """What a WHERE, HAVING or ON condition says of the rows it keeps."""
        rows = self._condition(condition, names) if condition is not None else True
        if isinstance(rows, bool):
            return _Rows()
        self._add_joins(rows.facts)
        return rows

    def _add_joins(self, facts: Iterable[_Fact]) -> None:
        for fact in facts:
            if isinstance(fact, _Equal):
                fields = frozenset(_field(column) for column in fact.columns)
                if None not in fields:
                    self.facts.joins.add(fields)

    def _condition(
        self, node: exp.Expression, names: _Names, negated: bool = False
    ) -> _Rows | bool:
        """What a condition says of the rows it keeps; a bool if it keeps all or none."""
        if isinstance(node, exp.Paren):
            return self._condition(node.this, names, negated)
        if isinstance(node, exp.Not):
            return self._condition(node.this, names, not negated)
        if isinstance(node, exp.And | exp.Or):
            left = self._condition(node.this, names, negated)
            right = self._condition(node.expression, names, negated)
            return _and(left, right) if isinstance(node, exp.And) != negated else _or(left, right)
        if isinstance(node, exp.Boolean):
            return node.this != negated
        if isinstance(node, exp.Column):  # a boolean field
            return self._compared(node, "!=" if negated else "=", exp.true(), names)
        if isinstance(node, exp.Exists):
            return self._partnered([], node.this, negated, names)
        if isinstance(node, exp.Is):
            return self._is(node, names, negated != bool(node.args.get("negate")))
        if isinstance(node, exp.Between) and not node.args.get("symmetric"):
            low, high = ("<", ">") if negated else (">=", "<=")
            sides = (
                self._compared(node.this, low, node.args["low"], names),
                self._compared(node.this, high, node.args["high"], names),
            )
            return _or(*sides) if negated else _and(*sides)
        if isinstance(node, exp.In):
            listed = node.args.get("query") or node.expressions
            return self._quantified(node.this, "=", False, listed, negated, names)
        if (op := _OPS.get(type(node))) is None:
            return self._unread(node, names)
        right = node.expression
        if isinstance(right, exp.Any | exp.All):
            every = isinstance(right, exp.All)
            return self._quantified(node.this, op, every, right.this, negated, names)
        op = NEGATED[op] if negated else op
        null_safe = isinstance(node, exp.NullSafeEQ | exp.NullSafeNEQ)
        return self._compared(node.this, op, right, names, keeps_null=null_safe and op == "!=")

    def _is(self, node: exp.Is, names: _Names, negated: bool) -> _Rows | bool:
        """IS [NOT] NULL, TRUE or FALSE."""
        if isinstance(node.expression, exp.Boolean):
            op = "!=" if negated else "="
            return self._compared(node.this, op, node.expression, names, keeps_null=negated)
        if not isinstance(node.expression, exp.Null):
            return self._unread(node, names)
        if isinstance(parameter := _operand(node.this), Parameter):
            return (parameter.name in self.nulls) != negated
        column = self._column(node.this, names)
        if column is None:
            return self._unread(node, names)
        test = frozenset({_Compared(column, "is not null" if negated else "is null")})
        return _Rows(test | self._row_of(node.this, names) if negated else test, test)

    def _quantified(
        self,
        left: exp.Expression,
        op: str,
        every: bool,
        right: exp.Expression | list[exp.Expression],
        negated: bool,
        names: _Names,
    ) -> _Rows | bool:
        """`left op ANY (right)`, or ALL if `every`. IN is `= ANY`, NOT IN is `<> ALL`."""
        if negated:
            op, every = NEGATED[op], not every
        if not isinstance(right, list):
            right = _converted(right)
            right = right.expressions if isinstance(right, exp.Array) else right
        membership = {("=", False): "in", ("!=", True): "not in"}.get((op, every))
        if isinstance(right, exp.Query):
            if membership is None:
                return _both(self._unread(left, names), self._unread(right, names))
            fields = left.expressions if isinstance(left, exp.Tuple) else [left]
            return self._partnered(fields, right, membership == "not in", names)
        if not isinstance(right, list):
            return self._tested(left, membership or "other", (_operand(right),), names)
        if membership == "in" and len(right) > 1:
            rows = self._tested(left, "in", tuple(map(_operand, right)), names)
            return reduce(_both, (self._unread(item, names) for item in right), rows)
        items = [self._compared(left, op, item, names) for item in right]
        return reduce(_and if every else _or, items) if items else every

    def _partnered(
        self, left: list[exp.Expression], query: exp.Expression, negated: bool, names: _Names
    ) -> _Rows:
        """A row needs (`negated`: must not have) a partner among the rows of a query: IN, or
        EXISTS without `left`."""
        inner = _Names(names)
        rows, columns = self._query(query, inner, None if left else set())
        facts, around = set(), _Rows()
        for node, partner in zip(left, columns, strict=False):
            if (column := self._column(node, names)) is None:
                around = _both(around, self._unread(node, names))
            else:
                facts |= {_Equal(frozenset({column, partner})), *self._row_of(node, names)}
        self._add_joins(facts)
        if negated or not (left or inner.correlated):  # or if all rows have the same partners
            return _both(around, rows.left_out())
        return _both(around, _both(rows.only_deciding(), _Rows(frozenset(facts))))

    def _compared(
        self,
        left: exp.Expression,
        op: str,
        right: exp.Expression,
        names: _Names,
        keeps_null: bool = False,
    ) -> _Rows:
        a, b = self._column(left, names), self._column(right, names)
        if a is not None and b is not None and op == "=":
            rows = self._row_of(left, names) | self._row_of(right, names)
            return _Rows(rows | {_Equal(frozenset({a, b}))})
        return _both(
            self._tested(left, op, (_operand(right),), names, keeps_null),
            self._tested(right, FLIPPED[op], (_operand(left),), names, keeps_null),
        )

    def _tested(
        self,
        node: exp.Expression,
        op: str,
        operands: tuple[Operand, ...],
        names: _Names,
        keeps_null: bool = False,
    ) -> _Rows:
        """`node op operands`, if `node` is a column."""
        column = self._column(node, names)
        if column is None:
            return self._unread(node, names)
        if op == "!=" and isinstance(operands[0], bool) and not keeps_null:
            op, operands = "=", (not operands[0],)
        test = frozenset({_Compared(column, op, operands)})
        return _Rows(test if keeps_null else test | self._row_of(node, names), test)

    def _row_of(self, node: exp.Expression, names: _Names) -> frozenset[_Fact]:
        """The FROM item of a column that is not null: it has a row."""
        source = names.source(_converted(node).table)
        return frozenset({source} if source is not None else ())

    def _unread(self, node: exp.Expression, names: _Names) -> _Rows:
        """A condition, or a part of one, that is not read: which fields it tests."""
        tests = frozenset(
            _Compared(self._column(column, names), "other")
            for column in _own(node, exp.Column)
            if not _measured(column)
        )
        return _both(_Rows(tests=tests), self._queries_in(node, names).only_deciding())


# Trees --------------------------------------------------------------------------------------


def _own(node: exp.Expression, kind: type[exp.Expression]) -> list[exp.Expression]:
    """The nodes of a kind in an expression, not the ones inside its queries."""
    nodes = node.walk(prune=lambda n: isinstance(n, exp.Query))
    return [n for n in nodes if isinstance(n, kind)]


def _output_names(query: exp.Query) -> list[str]:
    while not isinstance(query, exp.Select):
        query = query.this
    return [output.alias_or_name for output in query.expressions]


def _renamed(names: list[str], columns: list[str]) -> list[str]:
    """Names after a column list, which may be shorter: `t(a)`."""
    return [*columns, *names[len(columns) :]]


def _converted(node: exp.Expression) -> exp.Expression:
    """What a cast, also `date(x)`, a name or parentheses apply to."""
    while True:
        if isinstance(node, exp.Alias | exp.Paren | exp.Cast):
            node = node.this
        elif function_name(node) == "date" and node.expressions:
            node = node.expressions[0]
        else:
            return node


def _measured(column: exp.Expression) -> bool:
    """Whether a condition uses a field only through a SUM, AVG or COUNT of its values."""
    around = column.find_ancestor(exp.AggFunc, exp.Predicate)
    return around is not None and function_name(around) in {"sum", "avg", "count"}


def _operand(node: exp.Expression) -> Operand:
    while isinstance(node, exp.Cast | exp.Paren):
        node = node.this
    return Parameter(node.name) if isinstance(node, exp.Placeholder) else _literal(node)


def _literal(node: exp.Expression) -> str | bool | Decimal | None:
    """Numbers as Decimal, so scoring can tell `7` from the string '007'."""
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and node.this.is_number:
        number = _number(node.this.this)
        return number.copy_negate() if number is not None else f"-{node.this.this}"
    if isinstance(node, exp.Literal) and node.is_number:
        number = _number(node.this)
        return number if number is not None else node.this
    if isinstance(node, exp.Literal | exp.Boolean):
        return node.this
    return None


def _number(text: str) -> Decimal | None:
    try:
        number = Decimal(text)
    except InvalidOperation:  # an exponent out of its range
        return None
    return number if number.is_finite() else None
