"""Value policies on compared fields: allowed values, known values and registered
constants, with value provenance and casts."""

import difflib
from collections.abc import Iterator
from typing import Any

from sqlglot import exp

from sidewit.domain.dialect import (
    cast_result_type,
    cast_value,
    postgres_bool,
    unbounded_text,
    user_type_identity,
)
from sidewit.domain.issue import Issue
from sidewit.domain.params import (
    element_type,
    exact_number,
    matches_allowed_value,
    sql_literal,
)
from sidewit.sql import render_sql
from sidewit.validation.checks.base import _MISSING, ValidatorBase
from sidewit.validation.comparisons import EQUALITY, FLIPPED
from sidewit.validation.sql_analysis import FieldRef
from sidewit.validation.sql_values import ValueOrigin

_FieldComparison = tuple[FieldRef, str, ValueOrigin]  # field, operator, value


class ValueChecks(ValidatorBase):
    # comparisons ----------------------------------------------------------------------

    def _field_comparisons(self) -> Iterator[_FieldComparison]:
        """Every comparison of a Context field, with the field on the left."""
        values = self.value_analysis
        for scope, c in self.comparisons:
            field = self.analysis.field(scope, c.left)
            op, value, column = c.op, c.right, c.column
            if field is None and c.right is not None and c.column is None:
                field = self.analysis.field(scope, c.right)
                op, value = FLIPPED[c.op], c.left
            if field is None:
                continue
            for origin in values.compared(scope, value, column):
                yield field, op, origin

    def _data_literals(self) -> list[tuple[exp.Expression, str]]:
        """Literals used as values (comparison operands, LIMIT/OFFSET), with their refs."""
        values = self.value_analysis
        found: dict[int, tuple[exp.Expression, str]] = {}

        def collect(origins: list[ValueOrigin], ref: str) -> None:
            for origin in origins:
                node = origin.expression
                if origin.kind == "expression" and isinstance(node, exp.Literal | exp.Neg):
                    found.setdefault(id(node), (node, ref))

        for scope, c in self.comparisons:
            collect(values.values(scope, c.left), self._compared_ref(c.right or c.node))
            if c.right is not None:
                collect(values.compared(scope, c.right, c.column), self._compared_ref(c.left))
        for scope in self.analysis.scopes:
            for clause in self.analysis.owned(scope, exp.Limit, exp.Offset, exp.Fetch):
                count = clause.args.get("expression") or clause.args.get("count")
                if isinstance(count, exp.Expression):
                    collect(values.values(scope, count), clause.key)
        return list(found.values())

    def _compared_text(self) -> Iterator[tuple[exp.Expression, str]]:
        """String constants and string placeholders compared with a text field, with the field.
        Either side may be computed (`lower(city) = lower(:city)`, `title LIKE '%' || :word ||
        '%'`): the text still has to match what the field holds. Two kinds of constants are not
        included: one inside a computed value, often a format or a separator (`to_char(:day,
        'YYYY')`), and one the field's side writes too, a label of the statement itself
        (`coalesce(city, 'none') = 'none'`)."""
        for scope, c in self.comparisons:
            if c.right is None:
                continue
            sides = [(c.left, c.right, c.column)]
            if c.column is None:
                sides.append((c.right, c.left, None))
            for stored, written, output in sides:
                columns = _outside_queries(stored, exp.Column)
                fields = {self.analysis.field(scope, column) for column in columns}
                refs = sorted(".".join(field) for field in fields if field in self.text_fields)
                if not refs:
                    continue
                origins = self.value_analysis.compared(scope, written, output)
                inside = _outside_queries(written, exp.Placeholder)
                nodes = {id(node): node for node in (*(o.expression for o in origins), *inside)}
                labels = set(_outside_queries(stored, exp.Literal))
                for node in nodes.values():
                    if node is not None and self._is_text(node) and node not in labels:
                        yield node, refs[0]

    def _is_text(self, node: exp.Expression) -> bool:
        if isinstance(node, exp.Placeholder):
            return element_type(self.declared.get(node.name, "unknown")) == "string"
        return isinstance(node, exp.Literal) and node.is_string

    def _compared_ref(self, other: exp.Expression) -> str:
        column = other.find(exp.Column)
        return render_sql(column if column is not None else other, self.dialect)

    # allowed values -------------------------------------------------------------------

    def _check_allowed_values(self, comparisons: list[_FieldComparison]) -> None:
        """Literals, and parameter values when given, compared with an enum-like field must be
        one of its allowed values, spelled exactly."""
        if not self.allowed:
            return
        self.checks.append("allowed_values")
        for field, op, other in comparisons:
            if field in self.allowed and op in EQUALITY:
                self._check_allowed_value(field, other)

    # known values ----------------------------------------------------------------------

    def _check_known_values(self, comparisons: list[_FieldComparison]) -> None:
        """Records which fields each parameter is compared with, and warns when a value
        compared with a field that lists known values is not one of them (others may exist,
        so this never fails validation)."""
        for field_ref, op, other in comparisons:
            if op not in EQUALITY or other.kind != "expression":
                continue
            value, placeholder, preserving = self._resolve(field_ref, other)
            if placeholder is not None and preserving:
                self.parameter_fields.setdefault(placeholder.name, set()).add(field_ref)
                self.parameter_nodes.setdefault(placeholder.name, set()).add(id(placeholder))
            known = self.known.get(field_ref)
            if not known or value is _MISSING or value is None:
                continue
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, str) and item not in known:
                    close = difflib.get_close_matches(item, known, n=3, cutoff=0.5)
                    hint = (
                        " Close known values: " + ", ".join(repr(v) for v in close) + "."
                        if close
                        else ""
                    )
                    self.warnings.append(
                        Issue(
                            code="value_not_known",
                            message=f"{item!r} is not a known value of "
                            f"{'.'.join(field_ref)}.{hint}",
                            ref=".".join(field_ref),
                        )
                    )

    # registered constants --------------------------------------------------------------

    def _check_constants(self, comparisons: list[_FieldComparison]) -> None:
        """A parameter bound to a registered constant's field and value makes a business
        definition caller-controlled. Checked by field and value, not by rule text; an
        undeterminable value fails closed."""
        if not self.constants:
            return
        self.checks.append("constants")
        enforce = not self.policy.allow_constant_parameters
        for field, op, other in comparisons:
            ref = ".".join(field)
            matches = [c for c in self.constants if c.field == ref and c.op == op]
            if not matches or other.kind == "database":
                continue
            if other.kind == "unknown":
                if enforce:
                    self._unverifiable(field, other)
                continue
            value, placeholder, _ = self._resolve(field, other)
            if placeholder is None:
                if value is not _MISSING and any(
                    matches_allowed_value(value, c.value) for c in matches
                ):
                    # request_literal_issues looks at Literal nodes, also inside -n or casts.
                    if (literal := other.expression.find(exp.Literal)) is not None:
                        self.constant_literals.add(id(literal))
                continue
            if not enforce:
                continue
            if value is _MISSING:
                if self.values is not None or not self._supported_casts(field, other):
                    self._unverifiable(field)
                continue
            constant = next((c for c in matches if matches_allowed_value(value, c.value)), None)
            if constant is not None:
                self._error(
                    "constant_as_parameter",
                    f"Parameter :{placeholder.name} binds {ref} {op} "
                    f"{sql_literal(constant.value)}, a registered constant ({constant.source}). "
                    "Write it as a SQL literal; it is not a caller input.",
                    placeholder.name,
                )

    def _check_allowed_value(self, field: FieldRef, node: ValueOrigin) -> None:
        if node.kind == "database":
            return
        if node.kind == "unknown":
            self._unverifiable(field, node)
            return
        value, placeholder, preserving = self._resolve(field, node)
        if placeholder is not None and preserving:
            # The parameter's value reaches the field unchanged: it takes the field's values.
            allowed = self.allowed[field]
            previous = self.parameter_allowed.get(placeholder.name)
            self.parameter_allowed[placeholder.name] = (
                list(allowed)
                if previous is None
                else [v for v in previous if any(matches_allowed_value(v, a) for a in allowed)]
            )
        if value is _MISSING:
            if (
                placeholder is None
                or self.values is not None
                or not self._supported_casts(field, node)
            ):
                self._unverifiable(field)
            return
        if value is None:
            return  # An omitted optional input: NULL asserts no membership.
        for item in value if isinstance(value, list) else [value]:
            self._report_disallowed(field, item)

    def _report_disallowed(self, field: FieldRef, value: Any) -> None:
        allowed = self.allowed[field]
        if any(matches_allowed_value(value, a) for a in allowed):
            return
        ref = ".".join(field)
        listed = ", ".join(sql_literal(a) for a in allowed[:30])
        listed += ", ..." if len(allowed) > 30 else ""
        # A numeric literal arrives as its text; against numbers, show it as written (3, not '3').
        numeric = all(isinstance(a, int | float) and not isinstance(a, bool) for a in allowed)
        shown = (
            value
            if numeric and isinstance(value, str) and exact_number(value) is not None
            else sql_literal(value)
        )
        self._error(
            "value_not_allowed",
            f"{shown} is not an allowed value of {ref}. Use one of these exactly: {listed}.",
            ref,
        )

    def _unverifiable(self, field: FieldRef, origin: ValueOrigin | None = None) -> None:
        ref = ".".join(field)
        if origin is not None and origin.kind == "unknown" and origin.expression is not None:
            message = (
                f"Array text {render_sql(origin.expression, self.dialect)} compared with {ref} "
                "is not decoded; list the values with ARRAY[...] or use an array parameter."
            )
        else:
            message = (
                f"Cannot determine the value compared with {ref}; "
                "use a direct parameter or a supported literal cast."
            )
        self._error("value_unverifiable", message, ref)

    def _own_enum_cast(self, field: FieldRef, target: exp.DataType) -> bool:
        own = self.user_types.get(field)
        return own in self.enum_labels and user_type_identity(target) == own

    def _supported_casts(self, field: FieldRef, origin: ValueOrigin) -> bool:
        node = origin.expression
        if isinstance(node, exp.Placeholder):
            # An array input reaches the comparison element by element (`= ANY(:xs)`).
            source = element_type(self.declared.get(node.name, "unknown"))
        elif isinstance(node, exp.Boolean):
            source = "boolean"
        elif isinstance(node, exp.Literal) and node.is_string:
            source = "string"
        else:
            source = "number"
        for target in origin.casts:
            if self._own_enum_cast(field, target):
                source = "enum" if source in {"string", "enum"} else None
            elif source == "enum":
                # Enums convert to text/varchar, not directly to numeric/boolean.
                source = (
                    cast_result_type("string", target)
                    if target.is_type(exp.DataType.Type.TEXT, exp.DataType.Type.VARCHAR)
                    else None
                )
            else:
                source = cast_result_type(source, target)
            if source is None:
                return False
        return True

    def _resolve(
        self, field: FieldRef, origin: ValueOrigin
    ) -> tuple[Any, exp.Placeholder | None, bool]:
        """Of an "expression": the value it gives `field`, its parameter, and whether that
        reaches the field unchanged."""
        node = origin.expression
        casts = origin.casts
        placeholder = node if isinstance(node, exp.Placeholder) else None
        string_input = placeholder is not None and (
            element_type(self.declared.get(placeholder.name) or "") == "string"
            or (
                placeholder.name not in self.declared
                and any(self._own_enum_cast(field, to) for to in casts)
            )
        )
        preserving = all(
            (unbounded_text(to) or self._own_enum_cast(field, to)) and string_input for to in casts
        )
        if not self._supported_casts(field, origin):
            return _MISSING, placeholder, preserving
        if placeholder is not None:
            value = (self.values or {}).get(placeholder.name, _MISSING)
            if value is None:
                return None, placeholder, preserving
            if isinstance(value, list):
                items = [self._cast_chain(field, item, casts) for item in value]
                if any(item is _MISSING for item in items):
                    return _MISSING, placeholder, preserving
                return items, placeholder, preserving
        elif casts:
            value = _literal_value(node)
            if isinstance(node, exp.Literal) and node.is_number or isinstance(node, exp.Neg):
                parsed = exact_number(value) if isinstance(value, str) else None
                value = _MISSING if parsed is None else parsed
        else:
            value = self._literal_for(field, node)
        return self._cast_chain(field, value, casts), placeholder, preserving

    def _cast_chain(self, field: FieldRef, value: Any, casts: tuple[exp.DataType, ...]) -> Any:
        for to in casts:
            if value is _MISSING:
                break
            if self._own_enum_cast(field, to):
                # Validate each intermediate enum label before any later truncation.
                labels = self.enum_labels[self.user_types[field]]
                cast = value if isinstance(value, str) and value in labels else None
            else:
                cast = cast_value(value, to)
            value = _MISSING if cast is None else cast
        return value

    def _literal_for(self, field: FieldRef, node: exp.Expression) -> Any:
        """The value a SQL literal gives `field`. PostgreSQL reads a quoted literal compared
        with a boolean column as a boolean ('true', 't', 'yes', 'on', '1', ...)."""
        value = _literal_value(node)
        if field in self.boolean_fields and isinstance(value, str):
            # Rejected input stays text and matches no allowed value.
            parsed = postgres_bool(value)
            return value if parsed is None else parsed
        return value


def _outside_queries(node: exp.Expression, type_: type[exp.Expression]) -> Iterator[exp.Expression]:
    """Nodes of a type in `node`, not in its subqueries: their comparisons are their own."""
    for found in node.walk(prune=lambda n: isinstance(n, exp.Query)):
        if isinstance(found, type_):
            yield found


def _literal_value(node: exp.Expression) -> Any:
    """The scalar a SQL literal writes (numbers as their text), or _MISSING."""
    if isinstance(node, exp.Literal | exp.Boolean):
        return node.this
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and node.this.is_number:
        return "-" + node.this.this
    return _MISSING
