"""Golden suites reject misspelled expectation keys and names the suite does not define:
a misspelled forbidden field or key would otherwise pass every run."""

import os
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from sidewit.eval.cases import load_suite

EVALS = Path(os.environ.get("SIDEWIT_EVALS_DIR", Path(__file__).parents[2] / "evals"))
REFERENCE_TIME = "2026-10-02T09:00:00+09:00"


def write_suite(directory: Path, source: str, cases: list[dict], tools: bool = False) -> Path:
    (directory / "context.json").write_text((EVALS / source / "context.json").read_text())
    (directory / "cases.yaml").write_text(
        yaml.safe_dump({"reference_time": REFERENCE_TIME, "cases": cases}, allow_unicode=True)
    )
    if tools:
        (directory / "tools.yaml").write_text((EVALS / source / "tools.yaml").read_text())
    return directory


def case(expect: dict, **extra) -> dict:
    return {"id": "fixture", "question": "q", "category": "c", "expect": expect} | extra


@pytest.mark.parametrize(
    "item",
    [
        case({"status": "ok", "forbiden_fields": ["orders.ordered_at"]}),
        case({"status": "ok", "constraints": [{"field": "orders.status", "op": "=", "valeu": 1}]}),
        case({"status": "ok", "aggregates": [{"function": "sum", "feild": "orders.amount"}]}),
        case({"status": "ok", "parameters": [{"value": 1, "typ": "integer"}]}),
        case({"status": "ok", "source": "plan", "steps": [{"group_bye": ["orders.status"]}]}),
        case({"status": "ok"}, reference={"statement": "SELECT 1", "orderd": True}),
        case({"status": "ok"}, refrence={"statement": "SELECT 1"}),
    ],
)
def test_misspelled_expectation_keys_are_rejected(tmp_path, item):
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        load_suite(write_suite(tmp_path, "commerce", [item]))


@pytest.mark.parametrize(
    ("expect", "name"),
    [
        ({"forbidden_fields": ["orders.orderd_at"]}, "field orders.orderd_at"),
        ({"fields": ["order.amount"]}, "field order.amount"),
        ({"group_by": ["customers.regoin"]}, "field customers.regoin"),
        ({"joins": [["orders.customer_id", "customers.ids"]]}, "field customers.ids"),
        ({"constraints": [{"field": "orders.state", "op": "="}]}, "field orders.state"),
        ({"aggregates": [{"function": "sum", "field": "orders.amout"}]}, "field orders.amout"),
        ({"resources": ["order"]}, "resource order"),
        (
            {"source": "plan", "steps": [{"fields": ["orders.amount"]}, {"fields": ["x.y"]}]},
            "field x.y",
        ),
    ],
)
def test_unknown_resources_and_fields_are_rejected(tmp_path, expect, name):
    item = case({"status": "ok"} | expect)
    with pytest.raises(ValueError, match=f"Unknown names in expectations: fixture: {name}$"):
        load_suite(write_suite(tmp_path, "commerce", [item]))


def test_field_names_match_case_insensitively_and_count_star_is_allowed(tmp_path):
    item = case(
        {
            "status": "ok",
            "fields": ["Orders.Amount"],
            "aggregates": [{"function": "count", "field": "*"}],
        }
    )
    assert load_suite(write_suite(tmp_path, "commerce", [item])).cases[0].id == "fixture"


@pytest.mark.parametrize(
    ("step", "name"),
    [
        ({"argument_sources": {"citi": "provided"}}, "input citi of member_count_by_city"),
        ({"parameters": [{"value": "서울", "name": "citi"}]}, "input citi of member_count_by_city"),
    ],
)
def test_unknown_tool_inputs_are_rejected(tmp_path, step, name):
    item = case(
        {"status": "ok", "source": "plan", "steps": [{"tool": "member_count_by_city"} | step]}
    )
    with pytest.raises(ValueError, match=name):
        load_suite(write_suite(tmp_path, "tool-workshops", [item], tools=True))


def test_tools_yaml_keys_are_strict(tmp_path):
    item = case({"status": "unanswerable"})
    directory = write_suite(tmp_path, "tool-workshops", [item], tools=True)
    tool = yaml.safe_load((directory / "tools.yaml").read_text())["tools"][0]
    tool["statment"] = tool.pop("statement")
    (directory / "tools.yaml").write_text(yaml.safe_dump({"tools": [tool]}, allow_unicode=True))
    with pytest.raises(ValidationError, match="statment"):
        load_suite(directory)


@pytest.mark.parametrize(
    "suite", sorted(p.name for p in EVALS.iterdir() if (p / "cases.yaml").exists())
)
def test_published_suites_name_only_defined_fields(suite):
    assert load_suite(EVALS / suite).cases
