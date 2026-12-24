"""Text the model wrote that is neither in the request nor in the Context (SPEC §7.3)."""

import copy
from datetime import UTC, datetime

import pytest

from sidewit.domain.context import ContextDefinition
from sidewit.generation.clarification import ClarificationAnswer
from sidewit.generation.dto import LLMParameter
from sidewit.generation.metric_plan import LLMMetricPlan
from sidewit.generation.planners import GenerationInput, MetricPlanner
from sidewit.validation.model_values import settle_model_values
from tests.test_generate_api import REFERENCE_TIME, ok
from tests.test_generate_api import fake as fake
from tests.test_tool_selection import choice
from tests.tool_urls import tool_path

DEFINITION = {
    "resources": [
        {
            "name": "members",
            "description": "회원. 우수 회원의 grade는 GOLD",
            "fields": [
                {"name": "id", "type": "bigint"},
                {"name": "city", "type": "text", "description": "거주 도시 (예: 札幌)"},
                {"name": "grade", "type": "text"},
                {"name": "title", "type": "varchar(50)", "known_values": ["AI 입문"]},
                {"name": "state", "type": "text", "allowed_values": ["ACTIVE", "LEFT"]},
                {"name": "channel", "type": "text", "value_aliases": {"인스타": "INSTAGRAM"}},
                {"name": "kind", "type": "member_kind"},
                {"name": "tags", "type": "text[]"},
                {"name": "joined_at", "type": "timestamptz"},
            ],
        }
    ],
    "relations": [],
    "rules": [
        {"id": "trial", "text": "체험 회원은 source가 trial_app인 회원"},
        {
            "id": "real",
            "text": "테스트 계정 제외",
            "condition": {"field": "members.grade", "op": "!=", "value": "INTERNAL"},
        },
    ],
    "metrics": [
        {
            "id": "members_by_city",
            "description": "Members in a city, 비회원(GUEST) 포함",
            "resource": "members",
            "aggregate": {"kind": "row_count"},
            "inputs": [{"name": "city", "type": "string", "field": "members.city"}],
        }
    ],
}


def unrequested(where, value=None, request="질문", kind="string", **options):
    """The refs of the warnings on `SELECT ... WHERE <where>` with `:v` bound to `value`."""
    has_value = value is not None
    _, warnings = settle_model_values(
        f"SELECT COUNT(*) FROM members m WHERE {where}",
        "postgresql",
        ContextDefinition.model_validate(DEFINITION),
        {"v": kind} if has_value else {},
        {"v": value} if has_value else {},
        request,
        **{"wrote_statement": True, **options},
    )
    assert {w.code for w in warnings} <= {"value_not_in_request"}
    return [w.ref for w in warnings]


@pytest.mark.parametrize(
    "where",
    [
        "m.city = :v",
        "m.city <> CAST(:v AS text)",
        "lower(m.city) = lower(:v)",
        "m.city ILIKE '%' || :v || '%'",
        "(:v IS NULL OR m.city = :v)",
        "m.city IN (:v)",
        "m.city = (SELECT :v)",
        ":v = ANY(m.tags)",
        "m.kind = :v",
        "m.city IN (SELECT :v)",
        "(m.id, m.city) IN (SELECT o.id, :v FROM members o)",
        "m.id IN (SELECT o.id FROM members o WHERE o.city = :v)",
        "EXISTS (WITH input AS (SELECT :v AS city) SELECT 1 FROM input i WHERE i.city = m.city)",
    ],
)
def test_a_translated_value_is_reported_wherever_text_is_compared(where):
    assert unrequested(where, "교토", "京都 회원 수") == ["v"]
    assert unrequested(where, "京都", "京都 회원 수") == []


def test_the_message_names_the_parameter_and_the_value():
    _, [warning] = settle_model_values(
        "SELECT id FROM members WHERE city = :v",
        "postgresql",
        ContextDefinition.model_validate(DEFINITION),
        {"v": "string"},
        {"v": "교토"},
        "京都 회원",
    )
    assert warning.message.startswith("Parameter 'v': '교토' is neither in the request nor")


def test_each_array_item_is_judged():
    where = "m.city = ANY(:v)"
    assert unrequested(where, ["서울", "교토"], "서울과 京都 회원", "string[]") == ["v"]


def test_a_guessed_constant_of_the_statement_is_reported_once():
    where = "m.city = 'Kyoto' OR m.city = 'Kyoto'"
    assert unrequested(where) == ["members.city"]
    # A saved Tool's constants are its author's, a metric's are the contract's.
    where += " OR m.city = :v"
    assert unrequested(where, "서울", "서울 회원", wrote_statement=False) == []


@pytest.mark.parametrize(
    ("value", "request_text"),
    [
        ("Seoul", "customers in SEOUL"),
        ("ＡＩ 입문", "ai  입문 회원"),
        ("서울", "서울지역 회원"),
        ("%AI%기초%", "AI 기초 과정"),
        ("%기초%", "AI-기초 과정"),
        ("VIP", "non-VIP 회원"),
        (r"%user\_a%", "아이디에 user_a가 들어간 회원"),
        ('{서울,"부산"}', "부산과 서울 회원"),  # array text
        ("{%서울%}", "서울 회원"),
        ("2026-03", "3월 회원"),  # another notation of a number or a date
        ("010-1234", "전화번호"),
    ],
)
def test_a_value_in_the_request_is_not_reported(value, request_text):
    assert unrequested("m.city LIKE :v", value, request_text) == []


@pytest.mark.parametrize(
    ("value", "request_text"),
    [("US", "USER 수"), ("%AI%심화%", "AI 과정"), ("{서울,교토}", "서울 회원")],
)
def test_part_of_a_word_or_of_a_pattern_is_not_enough(value, request_text):
    assert unrequested("m.city LIKE :v", value, request_text) == ["v"]


@pytest.mark.parametrize(
    ("where", "value"),
    [
        ("m.state = :v", "ACTIVE"),  # allowed value
        ("m.title = :v", "AI 입문"),  # known value
        ("m.channel = :v", "INSTAGRAM"),  # the stored value of an alias
        ("m.grade <> :v", "INTERNAL"),  # a Rule's condition
        ("m.grade = :v", "trial_app"),  # a Rule's text
        ("m.grade = :v", "GOLD"),  # a resource's description
        ("m.city = :v", "札幌"),  # a field's description
        ("m.grade = :v", "GUEST"),  # a metric's description
    ],
)
def test_a_value_from_the_context_is_not_reported(where, value):
    assert unrequested(where, value) == []
    assert unrequested(where.replace(":v", f"'{value}'")) == []


@pytest.mark.parametrize(
    "where",
    [
        "m.joined_at >= '2026-03-01T00:00:00Z'",
        "m.joined_at >= TIMESTAMPTZ '2026-03-01T00:00:00Z' - INTERVAL '7 days'",
        "to_char(m.joined_at, 'FMDay') = 'Monday'",
        "date_trunc('month', m.joined_at) = date_trunc('month', m.joined_at)",
        "m.id > 100 AND m.city IS NOT NULL",
        "length(m.city) < 1e3",
        "m.title = to_char(m.joined_at, 'Month')",
        "m.city = (SELECT o.city FROM members o WHERE to_char(o.joined_at, 'Dy') = 'Mon' LIMIT 1)",
        "CASE WHEN m.id > 10 THEN 'large' ELSE 'small' END IS NOT NULL",
    ],
)
def test_text_that_is_not_compared_with_a_text_field_is_not_judged(where):
    assert unrequested(where) == []


def test_a_label_the_statement_gives_itself_is_not_judged():
    assert unrequested("coalesce(m.city, 'none') = 'none'") == []
    assert unrequested("CASE WHEN m.id > 1 THEN m.city ELSE 'etc' END NOT IN ('etc')") == []
    assert unrequested("coalesce(m.city, 'none') = 'Kyoto'") == ["members.city"]
    # An input keeps being judged: the model chose its value.
    assert unrequested("coalesce(m.city, :v) = :v", "none") == ["v"]


def test_parameters_that_are_not_text_are_not_judged():
    assert unrequested("m.joined_at >= :v", "2026-03-01T00:00:00Z", kind="date-time") == []
    assert unrequested("m.joined_at >= CAST(:v AS timestamptz)", "2026-03-01T00:00:00Z") == []
    assert unrequested("m.id = :v", 7, kind="integer") == []
    first = "SELECT o.city FROM members o WHERE o.joined_at >= CAST(:v AS timestamptz) LIMIT 1"
    assert unrequested(f"m.city = ({first})", "2026-03-01T00:00:00Z") == []
    month = "m.title = to_char(:v, 'Month')"
    assert unrequested(month, "2026-03-01T00:00:00Z", kind="date-time") == []


def test_an_alias_is_applied_before_the_value_is_judged():
    values, warnings = settle_model_values(
        "SELECT id FROM members WHERE channel = :v",
        "postgresql",
        ContextDefinition.model_validate(DEFINITION),
        {"v": "string"},
        {"v": "인스타"},
        "Instagram 회원",
    )
    assert values == {"v": "INSTAGRAM"}
    assert [w.code for w in warnings] == ["value_alias_applied"]


def test_metric_inputs_are_judged_against_question_and_answers():
    def codes(*answers):
        request = GenerationInput(
            question="京都 회원 수",
            reference_time=datetime.now(UTC),
            clarification_answers=tuple(
                ClarificationAnswer(id="city", question="교토를 말하나요?", answer=a)
                for a in answers
            ),
        )
        planner = MetricPlanner(
            ContextDefinition.model_validate(DEFINITION), "postgresql", "Asia/Seoul", request
        )
        plan = planner.plan(
            LLMMetricPlan(
                status="ok",
                reason=None,
                clarifications=[],
                metric_id="members_by_city",
                date_field=None,
                parameters=[LLMParameter(name="city", type="string", value="교토")],
                period=None,
                tool_suggestion=None,
            )
        )
        assert plan.kind == "ok", plan.validation
        return [w.code for w in plan.validation.warnings]

    assert codes() == ["value_not_in_request"]
    # The model wrote the question of an exchange, so only the answer counts.
    assert codes("네") == ["value_not_in_request"]
    assert codes("교토로 해줘") == []


@pytest.fixture
async def members(client):
    definition = {**copy.deepcopy(DEFINITION), "metrics": []}
    res = await client.post(
        "/api/v1/contexts",
        json={
            "name": "members",
            "dialect": "postgresql",
            "timezone": "Asia/Seoul",
            "definition": definition,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


async def generate(client, context, question):
    res = await client.post(
        "/api/v1/generate",
        json={"context_id": context["id"], "question": question, "reference_time": REFERENCE_TIME},
    )
    assert res.status_code == 200, res.text
    [step] = res.json()["operations"]
    assert step["validation"]["valid"]
    return step["operation"]["parameters"], [w["code"] for w in step["validation"]["warnings"]]


async def test_generated_sql_warns_without_a_repair(client, members, fake):
    provider = fake(
        ok(
            "SELECT COUNT(*) FROM members WHERE city = :city AND grade <> 'INTERNAL' "
            "AND kind = 'staff'",
            [LLMParameter(name="city", type="string", value="교토")],
        )
    )
    parameters, codes = await generate(client, members, "京都 직원 수")
    assert parameters == {"city": "교토"}
    assert codes == ["value_not_in_request"] * 2  # 교토 and the guessed 'staff'
    assert len(provider.calls) == 1


async def test_a_saved_tool_warns_only_for_what_the_model_bound(client, members, fake):
    properties = {
        "city": {"type": "string", "description": "도시. 본점은 HQ"},
        "grade": {"type": "string", "enum": ["GOLD", "SILVER"]},
        "kind": {"type": "string", "default": "regular"},
    }
    res = await client.post(
        "/api/v1/tools",
        json={
            "context_id": members["id"],
            "name": "count_members",
            "description": "도시와 등급별 회원 수",
            "input_schema": {
                "type": "object",
                "properties": properties,
                "required": ["city", "grade"],
                "additionalProperties": False,
            },
            "operation": {
                "type": "sql",
                "statement": "SELECT COUNT(*) FROM members WHERE city = :city AND grade = :grade "
                "AND kind = :kind AND kind <> 'draft'",
            },
        },
    )
    assert res.status_code == 201, res.text

    async def call(**values):
        parameters = [{"name": n, "type": "string", "value": v} for n, v in values.items()]
        fake(choice(name="count_members", parameters=parameters))
        return await generate(client, members, "京都 우수 회원 수")

    # Values the Tool itself spells: a description, an enum and a default.
    assert (await call(city="HQ", grade="SILVER"))[1] == []
    assert (await call(city="京都", grade="GOLD", kind="regular"))[1] == []
    assert (await call(city="교토", grade="GOLD"))[1] == ["value_not_in_request"]

    direct = await client.post(
        tool_path("count_members", "/invoke"), json={"arguments": {"city": "교토", "grade": "GOLD"}}
    )
    assert direct.status_code == 200, direct.text
    assert direct.json()["validation"]["warnings"] == []
