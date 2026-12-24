"""Syntax, statement policy, resources, fields and relations."""

import re
from collections.abc import Collection, Iterator

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

from sidewit.domain.dialect import Dialect
from sidewit.domain.issue import Issue
from sidewit.domain.operation import MAX_STATEMENT_CHARACTERS
from sidewit.sql import (
    MultipleStatementsError,
    Query,
    SqlError,
    StatementNotAllowedError,
    UnsupportedStringError,
    parse_query,
    render_sql,
)
from sidewit.validation.checks.base import ValidatorBase
from sidewit.validation.functions import is_aggregate
from sidewit.validation.sql_analysis import OutputColumn


class StructureChecks(ValidatorBase):
    # syntax, statement_policy ---------------------------------------------------------

    def _parse(self) -> Query | None:
        self.checks.append("syntax")
        if len(self.statement) > MAX_STATEMENT_CHARACTERS:
            self._error("sql_parse_error", f"SQL exceeds {MAX_STATEMENT_CHARACTERS} characters.")
            return None
        try:
            query = parse_query(self.statement, self.dialect)
        except StatementNotAllowedError as e:
            self.checks.append("statement_policy")
            self._error("statement_not_allowed", str(e))
        except MultipleStatementsError as e:
            self._error("multiple_statements", str(e))
        except UnsupportedStringError as e:
            self._error("unsupported_string_literal", str(e))
        except SqlError as e:
            self._error("sql_parse_error", str(e))
        else:
            self.checks.append("statement_policy")
            return query
        return None

    # resources ------------------------------------------------------------------------

    def _check_resources(self, ast: exp.Expression) -> None:
        self.checks.append("resources")
        self.errors += resource_issues(ast, self.fields, self.dialect)

    # fields ---------------------------------------------------------------------------

    def _check_fields(self, scopes: list[Scope]) -> None:
        self.checks.append("fields")
        for scope in scopes:
            output_references = self._check_output_references(scope)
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
                if id(column) in output_references:
                    continue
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
                f"'{render_sql(column, self.dialect)}' is schema-qualified; refer to the "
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
        if (source := self.analysis.find_source(scope, name, column)) is not None:
            if self.analysis.only_column(source) is not None:
                return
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

    def _check_output_references(self, scope: Scope) -> set[int]:
        """ORDER BY, GROUP BY and DISTINCT ON items that PostgreSQL looks up in the select list
        (parse_clause.c, findTargetlistEntrySQL92): a constant is a position there, and a bare
        name an output column, in GROUP BY only if no column of FROM has it. Any other item is
        an expression on the columns of FROM. Returns the ids of the names of output columns."""
        outputs = self.analysis.outputs(scope)
        named = self.analysis.named_outputs(scope)
        in_set = isinstance(scope.expression, exp.SetOperation)
        references = set()
        for clause, item in _list_items(scope.expression):
            found: list[OutputColumn] = []
            if isinstance(item, exp.Column) and not item.table:
                if clause != "GROUP BY" or not self.analysis.candidates(scope, None, item.name)[0]:
                    found = [output for output in named if output.name == item.name]
                if len(found) > 1 and (in_set or not self.analysis.same_value(found)):
                    self._error(
                        "ambiguous_field",
                        f"{clause} '{item.name}' names more than one output column.",
                        item.name,
                    )
                if found:
                    references.add(id(item))
            elif (constant := _constant(item)) is not None:
                position = int(constant) if _WHOLE_NUMBER.fullmatch(constant) else 0
                if position > 0 and (outputs is None or position <= len(outputs)):
                    found = outputs[position - 1 : position] if outputs else []
                else:
                    self._error(
                        "sql_analysis_error",
                        f"{clause} position {constant} is not in the select list.",
                    )
                    continue
            if in_set and outputs is not None and not found:
                references |= {id(column) for column in item.find_all(exp.Column)}
                self._error(
                    "sql_analysis_error",
                    "ORDER BY of UNION/INTERSECT/EXCEPT takes only output column names or "
                    "positions.",
                )
            grouped = found[0].expression if found else item
            if clause == "GROUP BY" and grouped is not None and self._computes(scope, grouped):
                self._error(
                    "sql_analysis_error",
                    f"GROUP BY {render_sql(item, self.dialect)} has an aggregate or window "
                    "function, which is computed after grouping.",
                )
        return references

    def _computes(self, scope: Scope, expression: exp.Expression) -> bool:
        """With an aggregate or window function of this query, not of a subquery."""
        return any(
            self.analysis.scope_of(node) is scope
            for node in expression.walk()
            if isinstance(node, exp.Window) or is_aggregate(node)
        )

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
            name = render_sql(table, dialect)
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


def _list_items(query: exp.Expression) -> Iterator[tuple[str, exp.Expression]]:
    """(clause, item) of GROUP BY, DISTINCT ON and ORDER BY."""

    def grouped(item: exp.Expression) -> Iterator[exp.Expression]:
        item = item.unnest()
        if isinstance(item, exp.Tuple | exp.Rollup | exp.Cube | exp.GroupingSets):
            for part in item.expressions:
                yield from grouped(part)
        else:
            yield item

    if group := query.args.get("group"):
        for item in group.expressions:
            yield from (("GROUP BY", part) for part in grouped(item))
    distinct = query.args.get("distinct")  # of UNION: a boolean
    if isinstance(distinct, exp.Distinct) and (on := distinct.args.get("on")) is not None:
        yield from (("DISTINCT ON", item.unnest()) for item in on.expressions)
    if order := query.args.get("order"):
        yield from (("ORDER BY", item.this.unnest()) for item in order.expressions)


_WHOLE_NUMBER = re.compile(r"-?[0-9]+")


def _constant(item: exp.Expression) -> str | None:
    """The text of a constant. PostgreSQL's parser makes one of `- 1`, and of TRUE since 15."""
    if isinstance(item, exp.Neg):
        number = item.this.unnest()
        return f"-{number.this}" if number.is_number else None
    if isinstance(item, exp.Null):
        return "NULL"
    if isinstance(item, exp.Boolean):
        return "TRUE" if item.this else "FALSE"
    if not isinstance(item, exp.Literal):
        return None
    return f"'{item.this}'" if item.is_string else item.this


def _is_named_table(table: exp.Table) -> bool:
    """False for table functions such as generate_series(...)."""
    return isinstance(table.this, exp.Identifier)
