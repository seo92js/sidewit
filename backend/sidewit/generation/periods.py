"""The periods a model can name, and their server-computed bounds (SPEC §6.2)."""

from dataclasses import dataclass, field
from datetime import datetime

from sidewit.domain.issue import Issue
from sidewit.domain.params import DATE_TYPES, ParamType
from sidewit.domain.period import PERIOD_RULE, period_bounds
from sidewit.generation.dto import LLMPeriodBounds

# One wording for every planner prompt: a kind a prompt does not name is never chosen.
PERIOD_KINDS = (
    "the last N days (`rolling_days`), a whole calendar period (today: `current_day`, "
    "yesterday: `previous_day`, this week: `current_week`, last week: `previous_week`, "
    "this month: `current_month`, last month: `previous_month`, "
    "this quarter: `current_quarter`, last quarter: `previous_quarter`, "
    "this year: `current_year`, last year: `previous_year`) or the current one only up to now "
    "(today so far: `day_to_date`, this week so far: `week_to_date`, "
    "this month so far: `month_to_date`, this quarter so far: `quarter_to_date`, "
    "this year so far: `year_to_date`)"
)
# The server knows only the calendar: January-December dates for a fiscal year would validate.
# Each prompt says where a period outside the kinds goes.
PERIOD_LIMITS = (
    "A whole period includes its part after the reference time. Weeks start on Monday, months on "
    "the 1st and years on January 1: none of these fits a period the context defines differently, "
    "such as a fiscal year or a month closed on the 25th. Such a definition covers only the period "
    "it names: with a fiscal year defined, `this year` is still the calendar year."
)


@dataclass
class BoundPeriods:
    values: dict[str, str] = field(default_factory=dict)
    parameters: tuple[tuple[str, str], ...] = ()  # (start, end) names
    errors: list[Issue] = field(default_factory=list)


def bind_periods(
    periods: list[LLMPeriodBounds],
    types: dict[str, ParamType],
    reference_time: datetime,
    timezone: str,
) -> BoundPeriods:
    """Server values replace whatever the model wrote for these parameters."""
    result = BoundPeriods()
    seen: set[str] = set()

    def error(message: str, ref: str) -> None:
        result.errors.append(Issue(code="period_invalid", message=message, ref=ref))

    for item in periods:
        names = (item.start, item.end)
        if item.start == item.end or seen.intersection(names):
            error("Each period needs its own two distinct parameters.", item.start)
            continue
        seen.update(names)
        kinds = {types.get(name) for name in names}
        if len(kinds) != 1 or not kinds <= DATE_TYPES:
            error(
                f"Period parameters '{item.start}' and '{item.end}' must both be declared, "
                "with the same type: date or date-time.",
                item.start,
            )
            continue
        try:
            start, end = period_bounds(item.period(), reference_time, timezone, kinds.pop())
        except (ValueError, OverflowError):  # includes pydantic.ValidationError
            error(PERIOD_RULE, item.start)
            continue
        result.values[item.start], result.values[item.end] = start, end
        result.parameters += (names,)
    return result
