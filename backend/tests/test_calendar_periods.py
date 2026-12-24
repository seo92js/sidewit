"""Calendar periods: the bounds of every kind, the prompts offering them, the routes using them."""

from bisect import bisect_right
from datetime import UTC, date, datetime, time, timedelta
from typing import get_args
from zoneinfo import ZoneInfo

import pytest

from sidewit.domain.period import Period, PeriodKind, period_bounds
from sidewit.generation.dto import LLMParameter, LLMPeriod
from sidewit.generation.metric_plan import metric_prompt
from sidewit.generation.periods import PERIOD_LIMITS
from sidewit.generation.prompt import render_hybrid_prompt, render_system_prompt
from tests.test_generate_api import ask, ok
from tests.test_generate_api import context as context
from tests.test_generate_api import fake as fake
from tests.test_hybrid_api import hybrid
from tests.test_hybrid_api import hybrid_context as hybrid_context
from tests.test_metric_api import ask as ask_metric
from tests.test_metric_api import install
from tests.test_metric_api import metric_context as metric_context
from tests.test_metric_contracts import definition, plan
from tests.test_server_periods import (
    COUNT_SQL,
    REFERENCE,
    WRONG_DATES,
    saved_range_tool,
    tool_plan,
    week,
)

KINDS = get_args(PeriodKind)
# Around Wednesday 2026-05-20: mid-week, and neither the first nor the last month of a quarter.
BOUNDS = {
    "current_day": ("2026-05-20", "2026-05-21"),
    "previous_day": ("2026-05-19", "2026-05-20"),
    "current_week": ("2026-05-18", "2026-05-25"),
    "previous_week": ("2026-05-11", "2026-05-18"),
    "current_month": ("2026-05-01", "2026-06-01"),
    "previous_month": ("2026-04-01", "2026-05-01"),
    "current_quarter": ("2026-04-01", "2026-07-01"),
    "previous_quarter": ("2026-01-01", "2026-04-01"),
    "current_year": ("2026-01-01", "2027-01-01"),
    "previous_year": ("2025-01-01", "2026-01-01"),
}
TO_DATE_STARTS = {
    "day_to_date": "2026-05-20",
    "week_to_date": "2026-05-18",
    "month_to_date": "2026-05-01",
    "quarter_to_date": "2026-04-01",
    "year_to_date": "2026-01-01",
}
FIRST_DAY = {
    "day": lambda d: True,
    "week": lambda d: d.weekday() == 0,
    "month": lambda d: d.day == 1,
    "quarter": lambda d: d.day == 1 and d.month in (1, 4, 7, 10),
    "year": lambda d: (d.month, d.day) == (1, 1),
}


def bounds(kind, reference, zone="Asia/Seoul", param_type="date-time"):
    if isinstance(reference, str):
        reference = datetime.fromisoformat(reference)
    return period_bounds(Period(kind=kind), reference, zone, param_type)


def test_every_calendar_kind_has_its_own_bounds():
    # A kind added without bounds must fail here, not borrow another kind's dates.
    assert BOUNDS.keys() | TO_DATE_STARTS.keys() | {"rolling_days"} == set(KINDS)
    reference = "2026-05-20T15:00:00+09:00"
    for kind, (start, end) in BOUNDS.items():
        assert bounds(kind, reference, param_type="date") == (start, end), kind
        midnights = (f"{start}T00:00:00+09:00", f"{end}T00:00:00+09:00")
        assert bounds(kind, reference) == midnights, kind
    for kind, start in TO_DATE_STARTS.items():
        # A timestamp stops at the reference time; a date can only include all of today.
        assert bounds(kind, reference) == (f"{start}T00:00:00+09:00", reference), kind
        assert bounds(kind, reference, param_type="date") == (start, "2026-05-21"), kind


@pytest.mark.parametrize("unit", FIRST_DAY)
def test_bounds_match_a_calendar_walked_day_by_day(unit):
    days = [date(2025, 1, 1) + timedelta(days=n) for n in range(5 * 366)]
    starts = [day for day in days if FIRST_DAY[unit](day)]
    for day in days:
        if day.year not in (2027, 2028):  # 2028 is a leap year
            continue
        # 08:00 in Seoul is still the previous day in UTC.
        reference = datetime.combine(day, time(8), ZoneInfo("Asia/Seoul")).astimezone(UTC)
        i = bisect_right(starts, day)
        before, start, end = (d.isoformat() for d in starts[i - 2 : i + 1])
        assert bounds(f"current_{unit}", reference, param_type="date") == (start, end)
        assert bounds(f"previous_{unit}", reference, param_type="date") == (before, start)
        tomorrow = (day + timedelta(days=1)).isoformat()
        assert bounds(f"{unit}_to_date", reference, param_type="date") == (start, tomorrow)


@pytest.mark.parametrize(
    ("zone", "start"),
    [
        ("Asia/Seoul", "2027-01-01T00:00:00+09:00"),
        ("UTC", "2026-01-01T00:00:00+00:00"),
        ("America/New_York", "2026-01-01T00:00:00-05:00"),
    ],
)
def test_context_timezone_decides_the_current_year(zone, start):
    assert bounds("current_year", "2026-12-31T23:30:00+00:00", zone)[0] == start


@pytest.mark.parametrize(
    ("kind", "zone", "reference", "start", "end"),
    [
        # Past dates: a country can still change its clocks for the coming ones.
        # Each bound has the offset of its own date.
        (
            "current_quarter",
            "America/New_York",
            "2020-03-20T12:00:00-04:00",
            "2020-01-01T00:00:00-05:00",
            "2020-04-01T00:00:00-04:00",
        ),
        # 00:00-00:59 occurs twice in Havana on 2020-11-01: the month starts at the first one.
        (
            "current_month",
            "America/Havana",
            "2020-11-20T12:00:00-05:00",
            "2020-11-01T00:00:00-04:00",
            "2020-12-01T00:00:00-05:00",
        ),
        # The same when the reference time is the second 00:30 of that day (fold=1).
        (
            "current_month",
            "America/Havana",
            "2020-11-01T05:30:00+00:00",
            "2020-11-01T00:00:00-04:00",
            "2020-12-01T00:00:00-05:00",
        ),
        (
            "current_day",
            "America/Havana",
            "2020-11-01T05:30:00+00:00",
            "2020-11-01T00:00:00-04:00",
            "2020-11-02T00:00:00-05:00",
        ),
        # Midnight is skipped on 2020-03-08: the day starts at 05:00Z (01:00-04:00).
        (
            "current_day",
            "America/Havana",
            "2020-03-08T12:00:00+00:00",
            "2020-03-08T00:00:00-05:00",
            "2020-03-09T00:00:00-04:00",
        ),
    ],
)
def test_calendar_bounds_across_dst_changes(kind, zone, reference, start, end):
    assert bounds(kind, reference, zone) == (start, end)


@pytest.mark.parametrize("kind", [*BOUNDS, *TO_DATE_STARTS])
def test_calendar_kinds_take_no_days(kind):
    with pytest.raises(ValueError, match="other kinds take null"):
        Period(kind=kind, days=1)


def assert_offers_every_kind(prompt):
    # Exactly once: a second list would drift from the shared one (generation/periods.py).
    assert {kind: prompt.count(f"`{kind}`") for kind in KINDS} == dict.fromkeys(KINDS, 1)


def test_generation_prompts_offer_every_kind():
    context = definition()
    sql = render_system_prompt(context, "postgresql", "Asia/Seoul", REFERENCE)
    hybrid_prompt = render_hybrid_prompt(context, "postgresql", "Asia/Seoul", REFERENCE)
    metric = metric_prompt(context, "Asia/Seoul", REFERENCE, None, None)
    assert_offers_every_kind(sql)
    assert_offers_every_kind(hybrid_prompt.removeprefix(sql))
    assert_offers_every_kind(metric)
    # What the kinds do not cover; the hybrid part refers to the SQL rule.
    assert PERIOD_LIMITS in sql and PERIOD_LIMITS in metric
    assert "5. Never compute relative dates" in sql
    assert "within the limits of SQL rule 5" in hybrid_prompt


async def test_tool_plan_prompt_offers_every_kind(client, context, fake):
    await saved_range_tool(client, context, COUNT_SQL)
    provider = fake(tool_plan([week(kind="current_month")]))
    await ask(client, context, question="이번 달 주문 건수")
    assert_offers_every_kind(provider.calls[0][0])
    assert PERIOD_LIMITS in provider.calls[0][0]


# REFERENCE is Friday 2026-10-02 09:00 in Seoul.
ROUTE_BOUNDS = [
    ("current_day", "2026-10-02T00:00:00+09:00", "2026-10-03T00:00:00+09:00"),
    ("current_month", "2026-10-01T00:00:00+09:00", "2026-11-01T00:00:00+09:00"),
    ("previous_quarter", "2026-07-01T00:00:00+09:00", "2026-10-01T00:00:00+09:00"),
    ("current_year", "2026-01-01T00:00:00+09:00", "2027-01-01T00:00:00+09:00"),
    ("year_to_date", "2026-01-01T00:00:00+09:00", "2026-10-02T09:00:00+09:00"),
]


def only_parameters(response):
    assert response.status_code == 200, response.text
    [step] = response.json()["operations"]
    return step["source"], step["operation"]["parameters"]


@pytest.mark.parametrize(("kind", "start", "end"), ROUTE_BOUNDS)
async def test_model_written_sql_gets_server_bounds(client, context, fake, kind, start, end):
    fake(ok(COUNT_SQL, WRONG_DATES).model_copy(update={"periods": [week(kind=kind)]}))
    res = await ask(client, context, question="기간별 주문 건수")
    assert only_parameters(res) == ("generated_sql", {"start_at": start, "end_at": end})


@pytest.mark.parametrize(("kind", "start", "end"), ROUTE_BOUNDS)
async def test_saved_tool_call_gets_server_bounds(client, context, fake, kind, start, end):
    await saved_range_tool(client, context, COUNT_SQL)
    fake(tool_plan([week(kind=kind)]))
    res = await ask(client, context, question="기간별 주문 건수")
    assert only_parameters(res) == ("tool", {"start_at": start, "end_at": end})


def repeated_calls(*kinds):
    calls = [call for kind in kinds for call in tool_plan([week(kind=kind)]).calls]
    return tool_plan([]).model_copy(update={"calls": calls})


async def test_different_periods_with_the_same_dates_are_not_duplicate_calls(client, context, fake):
    await saved_range_tool(client, context, COUNT_SQL)
    fake(repeated_calls("month_to_date", "quarter_to_date", "year_to_date"))
    res = await ask(
        client,
        context,
        question="이번 달, 이번 분기, 올해 누적 주문 건수를 각각",
        reference_time="2026-01-15T09:00:00+09:00",
    )
    assert res.status_code == 200, res.text
    january = {"start_at": "2026-01-01T00:00:00+09:00", "end_at": "2026-01-15T09:00:00+09:00"}
    assert [step["operation"]["parameters"] for step in res.json()["operations"]] == [january] * 3


async def test_the_same_period_twice_is_a_duplicate_call(client, context, fake):
    await saved_range_tool(client, context, COUNT_SQL)
    fake(repeated_calls("month_to_date", "month_to_date"))
    res = await ask(client, context, question="이번 달 누적 주문 건수")
    assert res.status_code == 422
    assert res.json()["message"] == "Duplicate Tool calls in plan."


@pytest.mark.parametrize(("kind", "start", "end"), ROUTE_BOUNDS)
async def test_hybrid_metric_gets_server_bounds(client, hybrid_context, kind, start, end):
    install(
        hybrid(
            "metric",
            metric_id="regional_revenue",
            date_field="orders.paid_at",
            period=LLMPeriod(kind=kind, days=None),
            parameters=[LLMParameter(name="region", type="string", value="서울")],
        )
    )
    res = await ask_metric(client, hybrid_context, question="기간별 서울 매출")
    assert only_parameters(res) == ("metric", {"region": "서울", "start_at": start, "end_at": end})


@pytest.mark.parametrize(("kind", "start", "end"), ROUTE_BOUNDS)
async def test_period_option_gets_server_bounds(client, metric_context, kind, start, end):
    install(plan(date_field="orders.paid_at"))
    res = await ask_metric(client, metric_context, metric_id="orders_count", period={"kind": kind})
    assert only_parameters(res) == ("metric", {"start_at": start, "end_at": end})
