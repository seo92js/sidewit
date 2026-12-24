"""Golden suites with saved Tools: registration, Tool-step expectations and plan scoring."""

import copy
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from sidewit.domain.context import ContextDefinition
from sidewit.domain.operation import SqlOperation
from sidewit.eval.analysis import Parameter, analyze
from sidewit.eval.cases import GoldenCase, load_suite
from sidewit.eval.runner import EvalSetupError, _sync_context, _sync_tools, run_suite
from sidewit.eval.scoring import score_operation
from sidewit.generation.tool_plan import ToolPlanSelection
from tests.test_eval_api import eval_client as eval_client
from tests.test_eval_api import install_provider as install_provider

EVALS = Path(os.environ.get("SIDEWIT_EVALS_DIR", Path(__file__).parents[2] / "evals"))


@pytest.fixture(scope="module")
def tool_suite():
    return load_suite(EVALS / "tool-workshops")


def call(tool_name, **arguments):
    parameters = []
    for name, value in arguments.items():
        for item in value if isinstance(value, list) else [value]:
            parameters.append({"name": name, "type": "string", "value": item})
    return {"tool_name": tool_name, "parameters": parameters, "periods": []}


def selection(*calls, generated_tasks=()):
    return ToolPlanSelection(
        route="plan",
        calls=list(calls),
        generated_tasks=list(generated_tasks),
        reason=None,
        clarifications=[],
    )


def test_tool_suite_shares_the_execution_data_and_covers_every_input_kind(tool_suite):
    execution = load_suite(EVALS / "execution-workshops")
    # The eval database is loaded from execution-workshops/init.sql for both suites.
    assert tool_suite.context.definition == execution.context.definition
    assert tool_suite.context.name != execution.context.name
    assert execution.tools is None
    schemas = {tool.name: tool.input_schema for tool in tool_suite.tools}
    properties = [p for schema in schemas.values() for p in schema["properties"].values()]
    assert any(p["type"] == "array" for p in properties)
    assert any("default" in p for p in properties)
    assert any(not schema["required"] for schema in schemas.values())
    assert all(case.reference_answers() for case in tool_suite.cases if case.expect.status == "ok")


async def test_suite_tools_are_registered_and_kept_exactly_in_sync(eval_client, tool_suite):
    context = await _sync_context(eval_client, tool_suite)
    await _sync_tools(eval_client, context["id"], tool_suite.tools)
    items = (await eval_client.get("/tools")).json()["items"]
    assert sorted(t["name"] for t in items) == sorted(t.name for t in tool_suite.tools)
    assert all(t["status"] == "valid" and t["enabled"] and t["version"] == 1 for t in items)

    # Unchanged fixtures leave versions alone; drift is repaired with optimistic versions.
    by_name = {t["name"]: t for t in items}
    target = by_name["member_count_by_city"]
    res = await eval_client.patch(
        f"/tools/{target['id']}", json={"enabled": False, "expected_version": 1}
    )
    assert res.status_code == 200
    extra = await eval_client.post(
        "/tools",
        json={
            "context_id": context["id"],
            "name": "extra_tool",
            "description": "Not in the fixture",
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
            "operation": {"type": "sql", "statement": "SELECT COUNT(*) FROM members"},
        },
    )
    assert extra.status_code == 201
    changed = copy.deepcopy(tool_suite.tools)
    changed[1].description = "Changed description"
    await _sync_tools(eval_client, context["id"], changed)
    after = {t["name"]: t for t in (await eval_client.get("/tools")).json()["items"]}
    assert "extra_tool" not in after
    assert after["member_count_by_city"]["enabled"]
    assert after[changed[1].name]["description"] == "Changed description"
    assert after[changed[1].name]["version"] == 2
    untouched = [t.name for t in changed[2:]]
    assert all(after[name]["version"] == 1 for name in untouched)


async def test_tool_name_owned_by_another_context_is_a_setup_error(eval_client, tool_suite):
    context = await _sync_context(eval_client, tool_suite)
    await _sync_tools(eval_client, context["id"], tool_suite.tools)
    other = tool_suite.model_copy(deep=True)
    other.context.name = "another-context"
    other_context = await _sync_context(eval_client, other)
    with pytest.raises(EvalSetupError, match="is used by another context"):
        await _sync_tools(eval_client, other_context["id"], tool_suite.tools)


async def test_tool_plans_are_scored_by_tool_inputs_and_sources(
    eval_client, tool_suite, install_provider
):
    install_provider(
        selection(
            call("member_count_by_city", city="부산"), call("member_count_by_city", city="서울")
        ),
        selection(call("paid_revenue")),
        selection(call("workshop_titles_by_categories", categories=["art", "coding"])),
        selection(call("booking_count_by_state", state="CANCELLED")),
    )
    report = await run_suite(
        eval_client,
        tool_suite,
        [
            "tool_same_tool_twice",
            "tool_optional_input_omitted",
            "tool_array_input_two_values",
            "tool_stated_value_overrides_default",
        ],
    )
    assert [(c.id, c.failures) for c in report.cases if not c.passed] == []
    assert report.tools == [t.name for t in tool_suite.tools]
    assert report.cases[0].actual_steps == ["tool:member_count_by_city"] * 2
    assert report.cases[1].actual_steps == ["tool:paid_revenue"]


async def test_wrong_tool_or_wrong_input_source_fails_the_case(
    eval_client, tool_suite, install_provider
):
    install_provider(
        selection(call("paid_revenue", city="서울")),
        selection(call("paid_revenue", city="서울")),
    )
    report = await run_suite(
        eval_client, tool_suite, ["tool_seoul_member_count", "tool_optional_input_omitted"]
    )
    wrong_tool, filled_optional = report.cases
    assert (
        "steps[0].tool",
        "step_1: expected member_count_by_city, got saved Tool paid_revenue",
    ) in [(f.expectation, f.detail) for f in wrong_tool.failures]
    assert ("steps[0].argument_sources", "step_1: city: expected omitted, got provided") in [
        (f.expectation, f.detail) for f in filled_optional.failures
    ]


def test_generated_step_cannot_satisfy_a_tool_expectation(tool_suite):
    case = next(c for c in tool_suite.cases if c.id == "tool_seoul_member_count")
    op = SqlOperation(dialect="postgresql", **case.reference.model_dump())
    failures = score_operation(
        case.expect, op, tool_suite.context.definition, "Asia/Seoul", "generated_sql"
    )
    assert [f.expectation for f in failures] == ["tool"]


def test_origin_is_checked_for_generated_steps(tool_suite):
    case = next(c for c in tool_suite.cases if c.id == "no_tool_fits")
    op = SqlOperation(dialect="postgresql", **case.reference.model_dump())
    definition = tool_suite.context.definition
    assert score_operation(case.expect, op, definition, "Asia/Seoul", "generated_sql") == []
    failures = score_operation(case.expect, op, definition, "Asia/Seoul", "tool", "paid_revenue")
    assert [(f.expectation, f.detail) for f in failures] == [
        ("origin", "expected generated_sql, got tool")
    ]


def test_tool_step_omitted_input_must_stay_guarded(tool_suite):
    definition = tool_suite.context.definition
    expect = GoldenCase.model_validate(
        {"id": "x", "question": "q", "category": "c", "expect": {"status": "ok"}}
    ).expect
    unguarded = SqlOperation(
        dialect="postgresql",
        statement="SELECT COUNT(*) FROM members WHERE city = :city",
        parameters={"city": None},
        parameter_types={"city": "string"},
    )
    failures = score_operation(expect, unguarded, definition, "Asia/Seoul", "tool", "t")
    assert any("optional_input_unguarded" in f.detail for f in failures)


@pytest.mark.parametrize(
    ("statement", "op"),
    [
        ("SELECT title FROM workshops WHERE category = ANY(:xs)", "in"),
        ("SELECT title FROM workshops WHERE category = SOME(CAST(:xs AS text[]))", "in"),
        ("SELECT title FROM workshops WHERE category <> ALL(:xs)", "not in"),
        ("SELECT title FROM workshops WHERE NOT category = ANY(:xs)", "not in"),
        ("SELECT title FROM workshops WHERE NOT category <> ALL(:xs)", "in"),
    ],
)
def test_array_input_comparisons_are_membership_constraints(tool_suite, statement, op):
    definition: ContextDefinition = tool_suite.context.definition
    facts = analyze(statement, "postgresql", definition)
    assert [read.comparisons for read in facts.reads] == [
        {("workshops.category", op, (Parameter("xs"),))}
    ]


def test_array_parameter_expectation_ignores_element_order(tool_suite):
    case = next(c for c in tool_suite.cases if c.id == "tool_array_input_two_values")
    reversed_op = SqlOperation(
        dialect="postgresql",
        statement="SELECT title FROM workshops WHERE category = ANY(:categories)",
        parameters={"categories": ["art", "coding"]},
        parameter_types={"categories": "string[]"},
    )
    definition = tool_suite.context.definition
    args = ("tool", "workshop_titles_by_categories")
    assert score_operation(case.expect, reversed_op, definition, "Asia/Seoul", *args) == []
    fewer = reversed_op.model_copy(update={"parameters": {"categories": ["art"]}})
    assert score_operation(case.expect, fewer, definition, "Asia/Seoul", *args) != []


@pytest.mark.parametrize(
    "expect",
    [
        {"status": "ok", "tool": "t", "origin": "generated_sql"},
        {"status": "ok", "argument_sources": {"x": "provided"}},
    ],
)
def test_inconsistent_provenance_expectations_are_rejected(expect):
    with pytest.raises(ValidationError):
        GoldenCase.model_validate({"id": "x", "question": "q", "category": "c", "expect": expect})


def test_references_need_one_step_each():
    reference = {"statement": "SELECT 1"}
    base = {"id": "x", "question": "q", "category": "c"}
    with pytest.raises(ValidationError, match="one expect.steps entry each"):
        GoldenCase.model_validate(
            base | {"expect": {"status": "ok"}, "references": [reference, reference]}
        )
    with pytest.raises(ValidationError, match="not both"):
        GoldenCase.model_validate(
            base
            | {
                "expect": {"status": "ok", "source": "plan", "steps": [{}, {}]},
                "reference": reference,
                "references": [reference, reference],
            }
        )


def test_invalid_or_repeated_suite_tools_are_rejected(tmp_path, tool_suite):
    import json

    import yaml

    (tmp_path / "context.json").write_text(
        json.dumps(tool_suite.context.model_dump(mode="json", by_alias=True))
    )
    (tmp_path / "cases.yaml").write_text((EVALS / "tool-workshops/cases.yaml").read_text())
    tool = tool_suite.tools[0].model_dump()
    # Two copies: dumping one object twice would write a YAML alias, which suites reject.
    copies = json.loads(json.dumps([tool, tool]))
    (tmp_path / "tools.yaml").write_text(yaml.safe_dump({"tools": copies}))
    with pytest.raises(ValueError, match="Duplicate tool names: member_count_by_city"):
        load_suite(tmp_path)
    bad = tool | {"input_schema": {"type": "object"}}
    (tmp_path / "tools.yaml").write_text(yaml.safe_dump({"tools": [bad]}))
    with pytest.raises(ValidationError, match="member_count_by_city"):
        load_suite(tmp_path)


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT title FROM workshops WHERE NOT category = ALL(:xs)",
        "SELECT title FROM workshops WHERE NOT category <> ANY(:xs)",
        "SELECT title FROM workshops WHERE category <> ANY(:xs)",
    ],
)
def test_other_quantified_comparisons_are_not_membership(tool_suite, statement):
    facts = analyze(statement, "postgresql", tool_suite.context.definition)
    assert facts.tests == {("workshops.category", "other", (Parameter("xs"),))}


def test_forbidden_parameter_values_are_found_inside_arrays(tool_suite):
    expect = GoldenCase.model_validate(
        {
            "id": "x",
            "question": "q",
            "category": "c",
            "expect": {"status": "ok", "forbidden_parameter_values": ["art"]},
        }
    ).expect
    op = SqlOperation(
        dialect="postgresql",
        statement="SELECT title FROM workshops WHERE category = ANY(:xs)",
        parameters={"xs": ["coding", "art"]},
        parameter_types={"xs": "string[]"},
    )
    failures = score_operation(expect, op, tool_suite.context.definition, "Asia/Seoul", "tool", "t")
    assert [f.expectation for f in failures] == ["forbidden_parameter_values"]


def test_cases_cannot_expect_tools_the_suite_does_not_register(tmp_path, tool_suite):
    import json

    import yaml

    (tmp_path / "context.json").write_text(
        json.dumps(tool_suite.context.model_dump(mode="json", by_alias=True))
    )
    (tmp_path / "cases.yaml").write_text((EVALS / "tool-workshops/cases.yaml").read_text())
    with pytest.raises(ValueError, match="missing from tools.yaml: booking_count_by_state, "):
        load_suite(tmp_path)  # no tools.yaml at all
    tools = [t.model_dump() for t in tool_suite.tools if t.name != "joined_member_count"]
    (tmp_path / "tools.yaml").write_text(yaml.safe_dump({"tools": tools}))
    with pytest.raises(ValueError, match="missing from tools.yaml: joined_member_count$"):
        load_suite(tmp_path)
