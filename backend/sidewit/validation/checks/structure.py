"""Syntax, statement policy, resources, fields and relations."""

import re
from collections.abc import Collection, Iterator

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.tokens import TokenType

from sidewit.domain.dialect import (
    Dialect,
    reserved_keyword,
    to_sqlglot,
)
from sidewit.domain.issue import Issue
from sidewit.sql import COMMA_JOIN, parse_sql
from sidewit.validation.checks.base import ValidatorBase

_FORBIDDEN_NODES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.TruncateTable,
    exp.Command,
)


class StructureChecks(ValidatorBase):
    # syntax ---------------------------------------------------------------------------

    def _parse(self) -> exp.Expression | None:
        self.checks.append("syntax")
        if len(self.statement) > 64000:
            self._error("sql_parse_error", "SQL exceeds 64000 characters.")
            return None
        try:
            statements = [s for s in parse_sql(self.statement, self.dialect) if s]
        except SqlglotError as e:
            self._error("sql_parse_error", f"SQL could not be parsed: {e}")
            return None
        if not statements:
            self._error("sql_parse_error", "SQL statement is empty.")
            return None
        if len(statements) > 1:
            self._error(
                "multiple_statements",
                f"Exactly one statement is allowed; found {len(statements)}.",
            )
            return None
        # Dollar strings have literal contents. Escape/Unicode strings require a complete
        # PostgreSQL decoder; fail closed instead of letting them bypass value policies.
        for node in list(statements[0].walk()):
            if isinstance(node, exp.RawString):
                node.replace(exp.Literal.string(node.this))
            elif isinstance(node, (exp.ByteString, exp.UnicodeString)):
                self._error(
                    "unsupported_string_literal",
                    "Escape and Unicode SQL strings are unsupported; use a bound parameter "
                    "or an ordinary quoted string.",
                )
        if (problem := _grammar_problem(statements[0], self.statement, self.dialect)) is not None:
            self._error("sql_parse_error", problem)
            return None
        # 'to'<newline>'day' is one constant to PostgreSQL ('today'); SQLGlot keeps the parts
        # in a Concat (CONCAT() is marked safe). Every value check must see the whole text.
        for node in list(statements[0].find_all(exp.Concat)):
            parts = node.expressions
            if (
                not node.args.get("safe")
                and parts
                and all(isinstance(p, exp.Literal) and p.is_string for p in parts)
            ):
                node.replace(exp.Literal.string("".join(p.this for p in parts)))
        # Fold unquoted identifiers as PostgreSQL does; every later check (and error refs)
        # sees the names the database would resolve.
        ast = normalize_identifiers(statements[0], dialect=self.dialect)
        # SQLGlot misreads unsupported syntax such as `TABLE t` as names; PostgreSQL never
        # accepts an unquoted reserved keyword as a table, column or FROM alias.
        for name in _leading_names(ast):
            if not name.quoted and reserved_keyword(name.name, self.sidewit_dialect):
                self._error(
                    "sql_parse_error",
                    f"'{name.name.upper()}' is a reserved keyword here; this syntax is not "
                    "supported. Quote the name if it is a column or table.",
                    name.name,
                )
                return None
        return ast

    # statement_policy -----------------------------------------------------------------

    def _check_statement_policy(self, ast: exp.Expression) -> bool:
        """Returns False when the top-level statement is not a query at all, in which case
        the remaining checks are meaningless."""
        self.checks.append("statement_policy")
        root = ast.unnest() if isinstance(ast, exp.Subquery) else ast
        if not isinstance(root, (exp.Select, exp.SetOperation)):
            self._error(
                "statement_not_allowed",
                f"Only SELECT queries are allowed; got {root.key.upper()}.",
            )
            return False

        for node in ast.find_all(*_FORBIDDEN_NODES):
            self._error(
                "statement_not_allowed",
                f"{node.key.upper()} is not allowed inside a query.",
            )
        for select in ast.find_all(exp.Select):
            if select.args.get("into"):
                self._error("statement_not_allowed", "SELECT INTO is not allowed.")
            if select.args.get("locks"):
                self._error(
                    "statement_not_allowed", "Locking clauses (FOR UPDATE/SHARE) are not allowed."
                )
        return True

    # resources ------------------------------------------------------------------------

    def _check_resources(self, ast: exp.Expression) -> None:
        self.checks.append("resources")
        self.errors += resource_issues(ast, self.fields, self.sidewit_dialect)

    # fields ---------------------------------------------------------------------------

    def _check_fields(self, scopes: list[Scope]) -> None:
        self.checks.append("fields")
        for scope in scopes:
            if isinstance(scope.expression, exp.SetOperation):
                self._check_set_order(scope.expression)
            for problem in self.analysis.using_problems(scope):
                if problem.ambiguous:
                    code, issue = "ambiguous_field", "appears more than once"
                else:
                    code, issue = "unknown_field", "does not exist"
                self._error(
                    code,
                    f"USING column '{problem.name}' {issue} on the {problem.side} side of the "
                    "join.",
                    problem.name,
                )
            for column in self.analysis.owned(scope, exp.Column):
                if column.is_star:
                    if (
                        column.table
                        and self.analysis.find_source(scope, column.table, column) is None
                    ):
                        self._error(
                            "unknown_resource",
                            f"'{column.table}.*' names no table or alias available here.",
                            column.table,
                        )
                elif column.table:
                    self._check_qualified_column(scope, column)
                else:
                    self._check_unqualified_column(scope, column)

    def _check_qualified_column(self, scope: Scope, column: exp.Column) -> None:
        if column.args.get("db") or column.args.get("catalog"):
            # `schema.table.column`: schema-qualified names are outside the Context policy.
            self._error(
                "unknown_resource",
                f"'{column.sql(dialect=self.dialect)}' is schema-qualified; refer to the "
                "column through its table or alias.",
                column.table,
            )
            return
        source = self.analysis.find_source(scope, column.table, column)
        name = column.name
        ref = f"{column.table}.{name}"
        if source is None:
            self._error(
                "unknown_resource",
                f"'{column.table}' is not a table or alias available at this point of the query.",
                column.table,
            )
            return
        names = self.analysis.source_names(source)
        if names is None:
            return  # opaque source: its columns cannot be checked
        if name not in names:
            if isinstance(source, exp.Table) and names == self.fields.get(source.name):
                # A Context table under its own column names: report the resource field.
                message, ref = (
                    f"Field '{name}' does not exist on '{source.name}'.",
                    (f"{source.name}.{name}"),
                )
            else:
                message = f"'{column.table}' has no column '{name}'."
            self._error("unknown_field", message, ref)
        elif names.count(name) > 1:
            self._error("ambiguous_field", f"'{column.table}' has more than one '{name}'.", ref)

    def _check_unqualified_column(self, scope: Scope, column: exp.Column) -> None:
        """Resolves a bare name as PostgreSQL does: against the FROM columns (JOIN USING
        columns count once) visible at its position, then of each enclosing query it may
        see."""
        name = column.name
        for current, env in self.analysis.reachable(scope, column):
            columns, opaque = self.analysis.candidates(current, env, name)
            matches = [c.aliases[0] if c.aliases else f"USING ({name})" for c in columns]
            if len(matches) > 1:
                where = (
                    f"'{matches[0]}' has more than one '{name}'."
                    if len(set(matches)) == 1
                    else f"Field '{name}' exists in {', '.join(matches)}; qualify it."
                )
                self._error("ambiguous_field", where, name)
                return
            if matches or opaque:
                return
            if current is scope and self._is_output_reference(scope, column):
                return
        if self.analysis.find_source(scope, name, column) is not None:
            # PostgreSQL reads a bare table alias as the whole row (every column). Value
            # policies cannot follow a row value, so it is not accepted.
            self._error(
                "unknown_field",
                f"'{name}' is a table or alias, not a column; whole-row references are not "
                f"supported. Select {name}.* or name the columns.",
                name,
            )
            return
        self._error(
            "unknown_field",
            f"Field '{column.name}' does not exist on any resource in this query.",
            column.name,
        )

    def _check_set_order(self, query: exp.SetOperation) -> None:
        """PostgreSQL sorts a UNION/INTERSECT/EXCEPT only by output names or positions."""
        order = query.args.get("order")
        for ordered in order.expressions if order else []:
            item = ordered.this.unnest()
            if not (
                isinstance(item, exp.Column) or (isinstance(item, exp.Literal) and item.is_int)
            ):
                self._error(
                    "sql_analysis_error",
                    "ORDER BY of UNION/INTERSECT/EXCEPT takes only output column names or "
                    "positions.",
                )

    def _is_output_reference(self, scope: Scope, column: exp.Column) -> bool:
        """PostgreSQL resolves an output column name only as a whole GROUP BY / ORDER BY /
        DISTINCT ON item of the same query (not inside an expression such as `a + 1`)."""
        query = scope.expression
        if column.table:
            return False
        item: exp.Expression = column
        while isinstance(item.parent, exp.Paren):
            item = item.parent
        holder = item.parent
        if isinstance(holder, exp.Ordered):
            order = holder.parent
            clause = order if holder.this is item and isinstance(order, exp.Order) else None
        elif isinstance(holder, exp.Distinct) or (
            isinstance(holder, exp.Tuple) and isinstance(holder.parent, exp.Distinct)
        ):
            # DISTINCT ON (a, b): sqlglot keeps the list in a Tuple under Distinct's `on`.
            distinct = holder.parent if isinstance(holder, exp.Tuple) else holder
            target = holder if isinstance(holder, exp.Tuple) else item
            clause = (
                distinct
                if isinstance(distinct, exp.Distinct) and distinct.args.get("on") is target
                else None
            )
        else:
            # GROUP BY a, ROLLUP (a), CUBE (a), GROUPING SETS ((a), (a, b))
            while isinstance(
                holder, exp.Tuple | exp.Paren | exp.Rollup | exp.Cube | exp.GroupingSets
            ):
                holder = holder.parent
            clause = holder if isinstance(holder, exp.Group) else None
        if clause is None or clause.parent is not query:
            return False
        outputs = self.analysis.outputs(scope)
        if not isinstance(query, exp.Select):
            return outputs is None or column.name in {c.name for c in outputs}
        if outputs is None:  # unknown star expansion: explicit aliases only
            return column.name in {e.alias for e in query.expressions if e.alias}
        named = [c for c in outputs if c.name == column.name]
        if len(named) != 1:  # PostgreSQL: absent, or ambiguous
            return False
        target = named[0].expression
        if (
            isinstance(clause, exp.Group)
            and target is not None
            and target.find(exp.AggFunc, exp.Window)
        ):
            self._error(
                "sql_analysis_error",
                f"GROUP BY '{column.name}' refers to an output with an aggregate or window "
                "function.",
                column.name,
            )
        return True

    # relations (warning) --------------------------------------------------------------

    def _check_relations(self, scopes: list[Scope]) -> None:
        self.checks.append("relations")
        for scope in scopes:
            if not isinstance(scope.expression, exp.Select):
                continue
            for join in scope.expression.args.get("joins") or []:
                condition = join.args.get("on")
                if condition is None:
                    continue
                for eq in condition.find_all(exp.EQ):
                    left = self.analysis.field(scope, eq.this)
                    right = self.analysis.field(scope, eq.expression)
                    if left is None or right is None or left[0] == right[0]:
                        continue
                    pair = (f"{left[0]}.{left[1]}", f"{right[0]}.{right[1]}")
                    if pair not in self.relations:
                        self.warnings.append(
                            Issue(
                                code="undeclared_relation",
                                message=f"Join '{pair[0]} = {pair[1]}' is not a declared "
                                "relation in the context.",
                                ref=f"{pair[0]} = {pair[1]}",
                            )
                        )


def resource_issues(
    ast: exp.Expression, resources: Collection[str], dialect: Dialect
) -> list[Issue]:
    """Tables the statement reads that are not Context resources. This is Context policy,
    separate from whether PostgreSQL accepts the SQL: `pg_roles` or `pg_settings` resolve in
    any database but are not part of the Context. `ast` has normalized identifiers. Every
    table reference counts (not just scope sources, which miss e.g. the first table of an
    aliased parenthesized join); CTE names are not tables."""
    # Resolve each reference in its own lexical scope. A nested WITH must never exempt
    # an unrelated table of the same name elsewhere in the statement.
    cte_references = {
        id(table)
        for scope in traverse_scope(ast)
        for table in scope.tables
        if isinstance(scope.sources.get(table.alias_or_name), Scope)
    }
    issues = []
    for table in ast.find_all(exp.Table):
        if not _is_named_table(table):
            continue
        if table.args.get("db") is not None or table.args.get("catalog") is not None:
            name = table.sql(dialect=to_sqlglot(dialect))
            issues.append(
                Issue(
                    code="unknown_resource",
                    message=f"Schema-qualified table '{name}' is not supported; use the "
                    "resource name only.",
                    ref=name,
                )
            )
        elif table.name not in resources and id(table) not in cte_references:
            issues.append(
                Issue(
                    code="unknown_resource",
                    message=f"Resource '{table.name}' does not exist in the context.",
                    ref=table.name,
                )
            )
    return issues


def _grammar_problem(ast: exp.Expression, statement: str, dialect: str) -> str | None:
    """Syntax SQLGlot accepts but PostgreSQL rejects, so a Tool would fail when executed."""
    for join in ast.find_all(exp.Join):
        if join.meta.get(COMMA_JOIN):
            if not isinstance(join.parent, exp.Select):
                # `(a, b)` or `a JOIN b, c ON ...`: commas separate top-level FROM items only.
                return "A comma may separate only top-level FROM items, not join operands."
            continue
        qualified = bool(join.args.get("on") or join.args.get("using"))
        if join.kind == "CROSS" or join.method == "NATURAL":
            if qualified:
                kind = "CROSS" if join.kind == "CROSS" else "NATURAL"
                return f"{kind} JOIN takes no ON or USING clause."
        elif not qualified:
            return "JOIN requires an ON or USING clause (use CROSS JOIN for a cross product)."
    for subquery in ast.find_all(exp.Subquery):
        if _bad_parentheses(subquery):
            return "Parentheses in FROM may only enclose a JOIN or a subquery."
    # PostgreSQL joins adjacent string constants only across a newline; `'a' 'b'` on one line
    # is a syntax error that SQLGlot reads as a concatenation.
    tokens = sqlglot.tokenize(statement, read=dialect)
    for first, second in zip(tokens, tokens[1:], strict=False):
        if first.token_type == second.token_type == TokenType.STRING:
            # `--` comments count as whitespace here; block comments do not.
            gap = re.sub(r"--[^\n\r]*", "", statement[first.end + 1 : second.start])
            if gap.strip() or not any(c in gap for c in "\n\r"):
                return (
                    "Adjacent string constants must be separated by a newline; use || to "
                    "concatenate on one line."
                )
    return None


def _bad_parentheses(node: exp.Subquery) -> bool:
    """`FROM (t)`, `FROM ((SELECT 1) q)` and `FROM (f(x))`: PostgreSQL parenthesizes only a
    join or a query, which SQLGlot does not enforce."""
    inner = node.this
    if isinstance(inner, exp.Subquery):
        return bool(inner.alias) or _bad_parentheses(inner)
    if isinstance(inner, exp.Table):
        return not inner.args.get("joins")
    return False


def _leading_names(ast: exp.Expression) -> Iterator[exp.Identifier]:
    """The first identifier of each column, table and FROM-alias name. Names after a dot and
    output labels may be keywords."""
    for node in ast.find_all(exp.Column, exp.Table, exp.TableAlias):
        if isinstance(node, exp.Column | exp.Table):
            # `ROWS FROM (...)` parses as a Table with no name parts.
            first = node.parts[0] if node.parts else None
        else:
            first = node.this
        if isinstance(first, exp.Identifier):
            yield first


def _is_named_table(table: exp.Table) -> bool:
    """False for table functions such as generate_series(...)."""
    return isinstance(table.this, exp.Identifier)
