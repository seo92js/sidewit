"""Large Tool catalogs are shortlisted by deterministic relevance instead of failing."""

import json
import os
import uuid
from pathlib import Path

import pytest

from sidewit.eval.cases import load_suite
from sidewit.generation.tool_ranking import rank, terms
from sidewit.generation.tool_selection import _catalog_entry, _search_text
from sidewit.store import ContextRecord, ToolRecord
from tests.test_generate_api import DEFINITION, ask, detail, ok
from tests.test_generate_api import context as context
from tests.test_generate_api import fake as fake
from tests.test_tool_selection import choice

EVALS = Path(os.environ.get("SIDEWIT_EVALS_DIR", Path(__file__).parents[2] / "evals"))


def tool_body(context, name, description, statement, properties=None):
    properties = properties if properties is not None else {"region": {"type": "string"}}
    return {
        "context_id": context["id"],
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
        "operation": {"type": "sql", "statement": statement},
    }


async def save_catalog(client, context):
    bodies = [
        tool_body(
            context,
            "count_customers",
            "지역별 고객 수를 셉니다.",
            "SELECT COUNT(*) FROM customers WHERE region = :region",
        ),
        tool_body(
            context,
            "completed_order_total",
            "결제 완료된 주문 금액 합계입니다.",
            "SELECT SUM(amount) FROM orders WHERE status = 'COMPLETED'",
            {},
        ),
        tool_body(
            context,
            "cancelled_order_ids",
            "취소된 주문 ID 목록입니다.",
            "SELECT id FROM orders WHERE status = 'CANCELLED'",
            {},
        ),
    ]
    tools = []
    for body in bodies:
        res = await client.post("/api/v1/tools", json=body)
        assert res.status_code == 201, res.text
        tools.append(res.json())
    return tools


def entry_size(tool, context):
    record = ToolRecord(
        context_id=uuid.UUID(context["id"]),
        name=tool["name"],
        description=tool["description"],
        input_schema=tool["input_schema"],
        operation=tool["operation"],
        context_version=context["version"],
        status="valid",
    )
    local = ContextRecord(name="x", dialect="postgresql", definition=DEFINITION)
    return len(json.dumps(_catalog_entry(record, local), ensure_ascii=False))


async def test_small_catalog_is_sent_whole(client, context, fake):
    tools = await save_catalog(client, context)
    provider = fake(choice(parameters=[{"name": "region", "type": "string", "value": "서울"}]))
    response = await ask(client, context, question="서울 고객 수")
    assert response.status_code == 200, response.text
    prompt = provider.calls[0][0]
    assert all(tool["operation"]["statement"] in prompt for tool in tools)
    record = await detail(client, response.json()["generation_id"])
    assert record["tool_catalog"] == {
        "total": 3,
        "included": ["cancelled_order_ids", "completed_order_total", "count_customers"],
        "oversized": [],
    }


async def test_large_catalog_sends_the_most_relevant_tools_in_full(
    client, context, fake, monkeypatch
):
    tools = await save_catalog(client, context)
    by_name = {tool["name"]: tool for tool in tools}
    budget = 2 + entry_size(by_name["count_customers"], context)
    monkeypatch.setattr("sidewit.generation.tool_selection.MAX_CATALOG_CHARS", budget)
    provider = fake(choice(parameters=[{"name": "region", "type": "string", "value": "서울"}]))
    response = await ask(client, context, question="서울에 사는 고객은 몇 명이야?")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["operations"][0]["selected_tool"]["name"] == "count_customers"
    prompt = provider.calls[0][0]
    assert by_name["count_customers"]["operation"]["statement"] in prompt
    assert "completed_order_total" not in prompt and "cancelled_order_ids" not in prompt
    record = await detail(client, body["generation_id"])
    # Left out for relevance, not size: each would fit on its own.
    assert record["tool_catalog"] == {"total": 3, "included": ["count_customers"], "oversized": []}


async def test_tool_left_out_of_the_shortlist_cannot_be_selected(
    client, context, fake, monkeypatch
):
    tools = await save_catalog(client, context)
    by_name = {tool["name"]: tool for tool in tools}
    budget = 2 + entry_size(by_name["count_customers"], context)
    monkeypatch.setattr("sidewit.generation.tool_selection.MAX_CATALOG_CHARS", budget)
    fake(choice(name="cancelled_order_ids", parameters=[]))
    response = await ask(client, context, question="서울에 사는 고객은 몇 명이야?")
    assert response.status_code == 422
    assert response.json()["error"] == "invalid_tool_selection"


async def test_no_tool_within_budget_skips_selection(client, context, fake, monkeypatch):
    await save_catalog(client, context)
    monkeypatch.setattr("sidewit.generation.tool_selection.MAX_CATALOG_CHARS", 1)
    provider = fake(ok())
    response = await ask(client, context)
    assert response.status_code == 200, response.text
    assert response.json()["source"] == "generated_sql"
    assert len(provider.calls) == 1
    assert "Tool catalog" not in provider.calls[0][0]
    record = await detail(client, response.json()["generation_id"])
    # None can ever fit; the record names them instead of dropping them silently.
    assert record["tool_catalog"] == {
        "total": 3,
        "included": [],
        "oversized": ["cancelled_order_ids", "completed_order_total", "count_customers"],
    }
    assert not record["prompt_version"].startswith("tool_plan")


def test_terms_normalize_width_and_case_and_split_korean_into_bigrams():
    assert terms("ＣＯＤＩＮＧ 서울에") == [
        "coding",
        "co",
        "od",
        "di",
        "in",
        "ng",
        "서울에",
        "서울",
        "울에",
    ]
    assert terms("a_b") == ["a", "b"]


def test_rank_matches_korean_words_with_attached_particles():
    documents = ["주문 금액 합계", "지역별 고객 수", "취소된 주문 목록"]
    assert rank("서울에 사는 고객은 몇 명", documents)[0] == 1
    assert rank("취소된 주문", documents)[0] == 2


def test_rank_keeps_catalog_order_for_ties():
    assert rank("무관한 질문", ["a", "b", "c"]) == [0, 1, 2]
    assert rank("anything", []) == []


# Distractors written to compete with the tool-workshops Tools on shared words.
DISTRACTORS = [
    (
        "checkin_count_by_workshop",
        "워크숍별 체크인 수",
        "SELECT workshop_id, COUNT(*) FROM checkins",
    ),
    ("average_capacity_by_category", "카테고리별 평균 정원", "SELECT category, AVG(capacity)"),
    ("pending_booking_list", "결제 대기 중인 예약 목록", "SELECT id FROM bookings"),
    ("members_by_status", "상태별 회원 목록", "SELECT name, status FROM members"),
    ("revenue_by_workshop", "워크숍별 결제 완료 매출", "SELECT workshop_id, SUM(price)"),
    ("revenue_by_category", "카테고리별 결제 완료 매출", "SELECT category, SUM(price)"),
    ("upcoming_workshops", "다가오는 워크숍 일정과 제목", "SELECT title, starts_at FROM workshops"),
    ("member_booking_history", "회원별 예약 이력", "SELECT member_id, workshop_id FROM bookings"),
    ("unattended_paid_bookings", "체크인하지 않은 결제 완료 예약", "SELECT b.id FROM bookings b"),
    ("workshop_fill_rate", "워크숍별 정원 대비 예약 비율", "SELECT title, capacity FROM workshops"),
    ("daily_booking_count", "일별 예약 건수", "SELECT booked_at::date, COUNT(*) FROM bookings"),
    ("top_spending_members", "결제 금액이 많은 회원 순위", "SELECT member_id, SUM(price)"),
    ("members_joined_by_month", "월별 가입 회원 수", "SELECT date_trunc('month', joined_at)"),
    (
        "city_member_names",
        "특정 도시 회원 이름 목록",
        "SELECT name FROM members WHERE city = :city",
    ),
    ("cancelled_booking_amount", "취소된 예약 금액 합계", "SELECT SUM(price) FROM bookings"),
    ("workshop_titles_by_month", "월별 워크숍 제목", "SELECT title FROM workshops"),
    ("largest_workshops", "정원이 큰 워크숍 순위", "SELECT title, capacity FROM workshops"),
    ("inactive_member_count", "비활성 회원 수", "SELECT COUNT(*) FROM members"),
    ("checkin_rate_by_city", "도시별 체크인 비율", "SELECT city FROM members"),
    ("bookings_by_workshop", "워크숍별 예약 건수", "SELECT workshop_id, COUNT(*) FROM bookings"),
]


@pytest.fixture(scope="module")
def workshop_tools():
    suite = load_suite(EVALS / "tool-workshops")
    context_id = uuid.uuid4()

    def record(name, description, input_schema, statement):
        return ToolRecord(
            context_id=context_id,
            name=name,
            description=description,
            input_schema=input_schema,
            operation={"type": "sql", "statement": statement},
            context_version=1,
            status="valid",
        )

    empty = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    tools = [record(t.name, t.description, t.input_schema, t.statement) for t in suite.tools]
    tools += [record(name, text, empty, sql) for name, text, sql in DISTRACTORS]
    return suite, tools


def _expected_tool_cases():
    suite = load_suite(EVALS / "tool-workshops")
    for case in suite.cases:
        for step in case.expect.steps or [case.expect]:
            if step.tool:
                yield pytest.param(case.question, step.tool, id=f"{case.id}:{step.tool}")


@pytest.mark.parametrize(("question", "tool"), list(_expected_tool_cases()))
def test_expected_tool_survives_a_five_tool_shortlist(workshop_tools, question, tool):
    """Offline recall: with 25 Tools of which only 5 fit, each case's Tool is still sent."""
    _, tools = workshop_tools
    order = rank(question, [_search_text(t) for t in tools])
    assert tool in [tools[index].name for index in order[:5]]
