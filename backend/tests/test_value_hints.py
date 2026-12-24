"""Context known values and value aliases (SPEC §3.1, §7.3)."""

import copy
from datetime import UTC, datetime

import pytest

from sidewit.ddl.importer import import_ddl
from sidewit.domain.context import ContextDefinition, definition_issues
from sidewit.generation.dto import LLMParameter
from sidewit.generation.prompt import render_system_prompt
from sidewit.validation.model_values import settle_model_values
from sidewit.validation.sql_validator import validate_sql_operation
from tests.test_generate_api import DEFINITION, REFERENCE_TIME, ok
from tests.test_generate_api import fake as fake
from tests.test_tool_selection import choice
from tests.tool_urls import tool_path


def hinted_definition() -> dict:
    definition = copy.deepcopy(DEFINITION)
    customers, orders = definition["resources"]
    customers["fields"].append(
        {
            "name": "segment",
            "type": "text",
            "known_values": ["AI 입문", "데이터 분석"],
            "value_aliases": {"AI 입문 워크숍": "AI 입문"},
        }
    )
    region = customers["fields"][1]
    region["value_aliases"] = {"교토": "京都", "Kyoto": "京都"}
    status = orders["fields"][3]
    status["value_aliases"] = {"취소": "CANCELLED"}
    return definition


def issues_for(field_patch: dict, field_type: str = "text") -> list[str]:
    definition = ContextDefinition.model_validate(
        {"resources": [{"name": "w", "fields": [{"name": "f", "type": field_type, **field_patch}]}]}
    )
    return [issue.code for issue in definition_issues(definition)]


def test_hinted_definition_is_valid():
    assert definition_issues(ContextDefinition.model_validate(hinted_definition())) == []


@pytest.mark.parametrize(
    ("patch", "field_type", "code"),
    [
        ({"known_values": ["a"], "allowed_values": ["a"]}, "text", "invalid_known_values"),
        ({"known_values": ["a", " A "]}, "text", "invalid_known_values"),
        ({"known_values": [" "]}, "text", "invalid_known_values"),
        ({"known_values": ["1"]}, "integer", "invalid_value_hints"),
        ({"value_aliases": {"x": "y"}}, "boolean", "invalid_value_hints"),
        ({"known_values": ["a"], "value_aliases": {"b": "c"}}, "text", "invalid_value_aliases"),
        ({"allowed_values": ["A"], "value_aliases": {"b": "B"}}, "text", "invalid_value_aliases"),
        ({"known_values": ["a"], "value_aliases": {"A": "a"}}, "text", "invalid_value_aliases"),
        ({"value_aliases": {"x": "y", " X ": "z"}}, "text", "invalid_value_aliases"),
        ({"value_aliases": {"": "y"}}, "text", "invalid_value_aliases"),
    ],
)
def test_invalid_value_hints_are_rejected(patch, field_type, code):
    assert code in issues_for(patch, field_type)


def test_aliases_without_value_lists_may_target_any_text():
    assert issues_for({"value_aliases": {"교토": "京都"}}) == []


def test_prompt_shows_known_values_and_aliases_only_where_declared():
    definition = ContextDefinition.model_validate(hinted_definition())
    prompt = render_system_prompt(definition, "postgresql", "Asia/Seoul", datetime.now(UTC))
    assert (
        "Known stored values (exact spelling; others may exist): 'AI 입문', '데이터 분석'."
        in prompt
    )
    assert "User wording → stored value: '취소' → 'CANCELLED'." in prompt
    plain = render_system_prompt(
        ContextDefinition.model_validate(DEFINITION), "postgresql", "Asia/Seoul", datetime.now(UTC)
    )
    assert "Known stored values" not in plain and "User wording" not in plain


def validate(statement, parameters, types):
    definition = ContextDefinition.model_validate(hinted_definition())
    return validate_sql_operation(statement, "postgresql", definition, types, parameters)


def test_unknown_value_warns_with_close_known_values_but_stays_valid():
    result = validate(
        "SELECT COUNT(*) FROM customers WHERE segment = :s",
        {"s": "AI 입문 과정"},
        {"s": "string"},
    )
    assert result.valid
    assert [(w.code, w.ref) for w in result.warnings] == [("value_not_known", "customers.segment")]
    assert "Close known values: 'AI 입문'" in result.warnings[0].message


def test_known_values_and_arrays_are_checked_without_false_warnings():
    known = validate(
        "SELECT COUNT(*) FROM customers WHERE segment = :s", {"s": "AI 입문"}, {"s": "string"}
    )
    assert known.warnings == []
    array = validate(
        "SELECT COUNT(*) FROM customers WHERE segment = ANY(:s)",
        {"s": ["AI 입문", "기타"]},
        {"s": "string[]"},
    )
    assert [w.message.split(" is")[0] for w in array.warnings] == ["'기타'"]
    literal = validate("SELECT COUNT(*) FROM customers WHERE segment = '기타'", {}, {})
    assert [w.code for w in literal.warnings] == ["value_not_known"]


def aliased(statement, parameters, types, definition=None):
    """Aliases only: the request names every value (test_unrequested_values.py has the rest)."""
    definition = ContextDefinition.model_validate(definition or hinted_definition())
    request = str(list(parameters.values()))
    return settle_model_values(statement, "postgresql", definition, types, parameters, request)


def test_aliases_replace_values_case_width_and_space_insensitively():
    values, warnings = aliased(
        "SELECT COUNT(*) FROM customers WHERE region = :r AND segment = ANY(:s)",
        {"r": "ｋｙｏｔｏ", "s": ["ai  입문 워크숍", "데이터 분석"]},
        {"r": "string", "s": "string[]"},
    )
    assert values == {"r": "京都", "s": ["AI 입문", "데이터 분석"]}
    assert [w.code for w in warnings] == ["value_alias_applied", "value_alias_applied"]
    assert "'ｋｙｏｔｏ' was replaced with the stored value '京都'" in warnings[0].message


def test_aliases_need_a_comparison_and_agreement():
    untouched = {"r": "교토"}
    assert aliased("SELECT :r AS label FROM customers", untouched, {"r": "string"}) == (
        untouched,
        [],
    )
    # Compared with two fields whose aliases disagree: leave the value alone.
    values, warnings = aliased(
        "SELECT COUNT(*) FROM customers c JOIN orders o ON o.customer_id = c.id "
        "WHERE c.region = :v OR o.status = :v",
        {"v": "취소"},
        {"v": "string"},
    )
    assert values == {"v": "취소"} and warnings == []


@pytest.mark.parametrize("value", [None, 3, "somewhere"])
def test_a_value_without_an_alias_is_left_alone(value):
    sql = "SELECT id FROM customers WHERE CAST(:r AS text) IS NULL OR region = :r"
    assert aliased(sql, {"r": value}, {"r": "string"}) == ({"r": value}, [])


def test_a_statement_that_is_not_sql_changes_no_value():
    assert aliased("SELECT region = FROM", {"r": "교토"}, {"r": "string"}) == ({"r": "교토"}, [])


@pytest.fixture
async def hinted_context(client):
    res = await client.post(
        "/api/v1/contexts",
        json={
            "name": "hinted",
            "dialect": "postgresql",
            "timezone": "Asia/Seoul",
            "definition": hinted_definition(),
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


async def generate(client, context, question):
    return await client.post(
        "/api/v1/generate",
        json={"context_id": context["id"], "question": question, "reference_time": REFERENCE_TIME},
    )


async def test_generated_enum_alias_takes_the_allowed_value(client, hinted_context, fake):
    provider = fake(
        ok(
            "SELECT COUNT(*) FROM orders WHERE status = :status",
            [LLMParameter(name="status", type="string", value="취소")],
        )
    )
    response = await generate(client, hinted_context, "취소 주문 수")
    assert response.status_code == 200, response.text
    step = response.json()["operations"][0]
    assert step["operation"]["parameters"] == {"status": "CANCELLED"}
    assert step["validation"]["valid"]
    assert [w["code"] for w in step["validation"]["warnings"]] == ["value_alias_applied"]
    assert len(provider.calls) == 1  # no repair round for an alias


async def test_saved_tool_call_alias_applies_but_direct_invoke_binds_as_sent(
    client, hinted_context, fake
):
    res = await client.post(
        "/api/v1/tools",
        json={
            "context_id": hinted_context["id"],
            "name": "count_region",
            "description": "지역별 고객 수",
            "input_schema": {
                "type": "object",
                "properties": {"region": {"type": "string"}},
                "required": ["region"],
                "additionalProperties": False,
            },
            "operation": {
                "type": "sql",
                "statement": "SELECT COUNT(*) FROM customers WHERE region = :region",
            },
        },
    )
    assert res.status_code == 201, res.text
    fake(
        choice(
            name="count_region",
            parameters=[{"name": "region", "type": "string", "value": "교토"}],
        )
    )
    response = await generate(client, hinted_context, "교토 고객 수")
    assert response.status_code == 200, response.text
    step = response.json()["operations"][0]
    assert step["operation"]["parameters"] == {"region": "京都"}
    assert [w["code"] for w in step["validation"]["warnings"]] == ["value_alias_applied"]

    direct = await client.post(
        tool_path("count_region", "/invoke"), json={"arguments": {"region": "교토"}}
    )
    assert direct.status_code == 200, direct.text
    assert direct.json()["operation"]["parameters"] == {"region": "교토"}


def test_ddl_allowed_values_supersede_known_values():
    existing = ContextDefinition.model_validate(
        {
            "resources": [
                {
                    "name": "items",
                    "fields": [
                        {
                            "name": "state",
                            "type": "text",
                            "known_values": ["open"],
                            "value_aliases": {"열림": "open"},
                        }
                    ],
                }
            ]
        }
    )
    ddl = "CREATE TABLE items (state TEXT CHECK (state IN ('open', 'closed')));"
    merged = import_ddl(existing, ddl, "postgresql", "merge").definition
    field = merged.resources[0].fields[0]
    assert field.allowed_values == ["open", "closed"]
    assert field.known_values == []
    assert field.value_aliases == {"열림": "open"}
    assert definition_issues(merged) == []


@pytest.mark.parametrize(
    "statement",
    [
        # Also used in LIKE: the user's wording must stay.
        "SELECT COUNT(*) FROM customers WHERE segment = :s OR region LIKE '%' || :s || '%'",
        # Also compared with a field without aliases.
        "SELECT COUNT(*) FROM customers c JOIN orders o ON o.customer_id = c.id "
        "WHERE c.segment = :s OR o.status = :s",
        # Also projected as a label.
        "SELECT :s AS label, COUNT(*) FROM customers WHERE segment = :s",
    ],
)
def test_parameter_used_beyond_aliased_comparisons_keeps_its_value(statement):
    definition = hinted_definition()
    definition["resources"][1]["fields"][3].pop("value_aliases")  # orders.status: no aliases
    values, warnings = aliased(statement, {"s": "AI 입문 워크숍"}, {"s": "string"}, definition)
    assert values == {"s": "AI 입문 워크숍"} and warnings == []


def test_null_guard_does_not_block_aliases_on_optional_tool_inputs():
    values, warnings = aliased(
        "SELECT COUNT(*) FROM customers WHERE (CAST(:s AS text) IS NULL OR segment = :s)",
        {"s": "AI 입문 워크숍"},
        {"s": "string"},
    )
    assert values == {"s": "AI 입문"} and len(warnings) == 1


@pytest.mark.parametrize("aliases", [{"x": ""}, {"a": "b", "b": "c"}, {"a": "B", "b": "c"}])
def test_alias_targets_must_be_stored_values_not_blank_or_aliases(aliases):
    assert "invalid_value_aliases" in issues_for({"value_aliases": aliases})


def test_metric_inputs_take_alias_values():
    from sidewit.generation.metric_plan import LLMMetricPlan
    from sidewit.generation.planners import GenerationInput, MetricPlanner

    definition = hinted_definition()
    definition["metrics"] = [
        {
            "id": "regional_customers",
            "description": "Customers in a region",
            "resource": "customers",
            "aggregate": {"kind": "row_count"},
            "inputs": [{"name": "region", "type": "string", "field": "customers.region"}],
        }
    ]
    planner = MetricPlanner(
        ContextDefinition.model_validate(definition),
        "postgresql",
        "Asia/Seoul",
        GenerationInput(question="교토 고객 수", reference_time=datetime.now(UTC)),
    )
    plan = planner.plan(
        LLMMetricPlan(
            status="ok",
            reason=None,
            clarifications=[],
            metric_id="regional_customers",
            date_field=None,
            parameters=[LLMParameter(name="region", type="string", value="교토")],
            period=None,
            tool_suggestion=None,
        )
    )
    assert plan.kind == "ok", plan.validation
    assert plan.operation.parameters == {"region": "京都"}
    assert [w.code for w in plan.validation.warnings] == ["value_alias_applied"]


def merged(field: dict, ddl: str):
    existing = ContextDefinition.model_validate(
        {"resources": [{"name": "items", "fields": [{"name": "state", "type": "text", **field}]}]}
    )
    result = import_ddl(existing, ddl, "postgresql", "merge")
    return result.definition.resources[0].fields[0], [w.code for w in result.warning_details]


def test_ddl_merge_drops_aliases_whose_target_is_no_longer_stored():
    field, codes = merged(
        {"known_values": ["PAID", "CANCELLED"], "value_aliases": {"취소": "CANCELLED"}},
        "CREATE TABLE items (state TEXT CHECK (state IN ('PAID', 'REFUNDED')));",
    )
    assert (field.allowed_values, field.known_values, field.value_aliases) == (
        ["PAID", "REFUNDED"],
        [],
        {},
    )
    assert codes.count("value_hints_dropped") == 2


def test_ddl_merge_drops_aliases_that_are_stored_values_now():
    field, codes = merged(
        {"value_aliases": {"complete": "DONE", "끝": "DONE"}},
        "CREATE TABLE items (state TEXT CHECK (state IN ('DONE', 'COMPLETE')));",
    )
    assert field.value_aliases == {"끝": "DONE"}
    assert codes.count("value_hints_dropped") == 1


def test_ddl_merge_to_a_non_text_type_drops_hints():
    field, codes = merged(
        {"known_values": ["1"], "value_aliases": {"하나": "1"}},
        "CREATE TABLE items (state INTEGER);",
    )
    assert (field.known_values, field.value_aliases) == ([], {})
    assert "value_hints_dropped" in codes


def test_ddl_merge_keeps_known_values_when_the_ddl_list_is_rejected():
    # Numbers are not values of a text field, so the list is dropped (not applied).
    field, codes = merged(
        {"known_values": ["open"]},
        "CREATE TABLE items (state TEXT CHECK (state IN (1, 2)));",
    )
    assert "allowed_values_rejected" in codes
    assert field.allowed_values == [] and field.known_values == ["open"]
