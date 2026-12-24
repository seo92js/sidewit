"""Relative time: SQL that depends on the database clock instead of reference_time."""

from sqlglot import exp

from sidewit.sql import render_sql
from sidewit.validation.checks.base import ValidatorBase
from sidewit.validation.sql_kinds import KindAnalysis
from sidewit.validation.sql_time import (
    DateInput,
    DateInputs,
    is_current_time,
    special_time_literal,
)


class RelativeTimeChecks(ValidatorBase):
    # relative_time (policy) -----------------------------------------------------------

    def _check_relative_time(self, ast: exp.Expression, analyzed: bool) -> None:
        self.checks.append("relative_time")
        for node in ast.walk():
            if is_current_time(node):
                self._clock_error(node)
        if not analyzed:
            return
        types = {(r.name, f.name): f.type for r in self.context.resources for f in r.fields}
        kinds = KindAnalysis(self.analysis, types, set(self.enum_labels), self.declared)
        inputs = DateInputs(self.analysis, kinds, self.values)
        for found in inputs.all(self.comparisons):
            for texts in map(inputs.texts, found.values):
                self._check_date_texts(found, texts)

    def _check_date_texts(self, found: DateInput, texts: list[str] | None) -> None:
        special = texts is not None and any(map(special_time_literal, texts))
        if special and found.certain:
            self._clock_error(found.node)
        elif special:
            expression = render_sql(found.node, self.dialect)
            self._error(
                "relative_time_unverifiable",
                f"'{expression}' may read a date that depends on the database clock: Sidewit "
                "does not know the type of the value there. If it is no date, list the field's "
                "allowed_values in the Context.",
                expression,
            )
        elif texts is None and found.certain:
            self._error(
                "relative_time_unverifiable",
                "Date input cannot be verified as independent of the database clock; "
                "use an absolute date/date-time parameter instead.",
                render_sql(found.node, self.dialect),
            )

    def _clock_error(self, node: exp.Expression) -> None:
        expression = render_sql(node, self.dialect)
        self._error(
            "relative_time_function",
            f"'{expression}' depends on the database clock; resolve the period from "
            "reference_time into a parameter instead.",
            expression,
        )
