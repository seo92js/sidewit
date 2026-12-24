"""Relative periods resolved by the server, never by the model."""

from datetime import datetime, timedelta
from typing import Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, StrictInt, model_validator

from sidewit.domain.params import ParamType


def is_timezone(name: str) -> bool:
    """An IANA zone name the system knows. ZoneInfo reads it as a file path, so a name too
    long for one raises OSError instead of ZoneInfoNotFoundError."""
    if not name or len(name) > 255:
        return False
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


PeriodKind = Literal[
    "rolling_days",
    "current_day",
    "previous_day",
    "day_to_date",
    "current_week",
    "previous_week",
    "week_to_date",
    "current_month",
    "previous_month",
    "month_to_date",
    "current_quarter",
    "previous_quarter",
    "quarter_to_date",
    "current_year",
    "previous_year",
    "year_to_date",
]
CalendarUnit = Literal["day", "week", "month", "quarter", "year"]
# Whole calendar periods: the unit and its offset from the current one.
_WHOLE: dict[PeriodKind, tuple[CalendarUnit, int]] = {
    "current_day": ("day", 0),
    "previous_day": ("day", -1),
    "current_week": ("week", 0),
    "previous_week": ("week", -1),
    "current_month": ("month", 0),
    "previous_month": ("month", -1),
    "current_quarter": ("quarter", 0),
    "previous_quarter": ("quarter", -1),
    "current_year": ("year", 0),
    "previous_year": ("year", -1),
}
# The current unit from its start only up to the reference time.
_TO_DATE: dict[PeriodKind, CalendarUnit] = {
    "day_to_date": "day",
    "week_to_date": "week",
    "month_to_date": "month",
    "quarter_to_date": "quarter",
    "year_to_date": "year",
}
MAX_ROLLING_DAYS = 3660
PERIOD_RULE = f"rolling_days takes days from 1 to {MAX_ROLLING_DAYS}; other kinds take null."


class Period(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: PeriodKind
    days: StrictInt | None = None

    @model_validator(mode="after")
    def _days_match_kind(self) -> Self:
        if self.kind == "rolling_days":
            valid = self.days is not None and 1 <= self.days <= MAX_ROLLING_DAYS
        else:
            valid = self.days is None
        if not valid:
            raise ValueError(PERIOD_RULE)
        return self


def period_bounds(
    period: Period, reference_time: datetime, timezone: str, param_type: ParamType
) -> tuple[str, str]:
    """Half-open [start, end) in the Context timezone. A current_* period is the whole one, also
    after the reference time; a *_to_date period stops there (a date column includes today)."""
    if reference_time.utcoffset() is None:
        raise ValueError("reference_time must be timezone aware.")
    now = reference_time.astimezone(ZoneInfo(timezone))
    # fold=0: where DST ends at midnight (America/Havana), 00:00 occurs twice and the day
    # starts at the first one; keeping a reference time's fold=1 would move it an hour late.
    # A skipped midnight with fold=0 resolves to the instant the day actually starts.
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    if period.kind == "rolling_days":
        start, end = now - timedelta(days=period.days), now
    elif period.kind in _TO_DATE:
        start = _unit_start(midnight, _TO_DATE[period.kind], 0)
        end = _unit_start(midnight, "day", 1) if param_type == "date" else now
    else:
        unit, offset = _WHOLE[period.kind]
        start, end = (_unit_start(midnight, unit, n) for n in (offset, offset + 1))
    if param_type == "date":
        return start.date().isoformat(), end.date().isoformat()
    return start.isoformat(), end.isoformat()


def _unit_start(midnight: datetime, unit: CalendarUnit, offset: int) -> datetime:
    """First midnight of the unit `offset` units away from the one containing `midnight`.
    Weeks start on Monday; quarters start in January, April, July and October."""
    if unit == "day":
        return midnight + timedelta(days=offset)
    if unit == "week":
        return midnight + timedelta(days=7 * offset - midnight.weekday())
    size = {"month": 1, "quarter": 3, "year": 12}[unit]
    months = midnight.year * 12 + midnight.month - 1
    months += offset * size - months % size
    return midnight.replace(year=months // 12, month=months % 12 + 1, day=1)
