"""Text that cannot be encoded (lone surrogates) is refused with 4xx and never written."""

import copy
import json

import pytest

from sidewit.validation.input_schema import input_schema_for
from tests.test_generate_api import context as context
from tests.test_tool_selection import saved_tool


@pytest.mark.parametrize("value", ["\ud800", "\udfff", {"nested": ["\ud800"]}])
async def test_invalid_unicode_tool_arguments_are_client_errors(client, context, value):
    tool = await saved_tool(client, context)
    response = await client.post(
        f"/api/v1/tools/{tool['id']}/invoke",
        content=json.dumps({"arguments": {"region": value}}),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "invalid_arguments"
    valid = await client.post(
        f"/api/v1/tools/{tool['id']}/invoke", json={"arguments": {"region": "서울 🔑"}}
    )
    assert valid.status_code == 200
    assert valid.json()["operation"]["parameters"] == {"region": "서울 🔑"}


@pytest.mark.parametrize("part", ["description", "enum", "keyword", "input_name", "required"])
async def test_invalid_unicode_input_schema_does_not_write_a_tool(client, context, store, part):
    schema = input_schema_for({"region": "string"})
    if part == "description":
        schema["properties"]["region"]["description"] = "\ud800"
    elif part == "enum":
        schema["properties"]["region"]["enum"] = ["\ud800"]
    elif part == "keyword":
        schema["properties"]["region"]["\ud800"] = "ignored"
    elif part == "input_name":
        schema["properties"]["\ud800"] = {"type": "string"}
    else:
        schema["required"].append("\ud800")
    body = {
        "context_id": context["id"],
        "name": "bad_unicode",
        "description": "Review",
        "operation": {"statement": "SELECT id FROM customers WHERE region = :region"},
        "input_schema": schema,
    }
    response = await client.post(
        "/api/v1/tools", content=json.dumps(body), headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "tool_validation_failed"
    assert store.tools == {}
    assert list((store.root / "tools").iterdir()) == []


async def test_invalid_unicode_schema_update_keeps_saved_contract(client, context, store):
    tool = await saved_tool(client, context)
    schema = copy.deepcopy(tool["input_schema"])
    schema["properties"]["region"]["description"] = "\ud800"
    response = await client.put(
        f"/api/v1/tools/{tool['id']}",
        content=json.dumps(
            {
                "expected_version": tool["version"],
                "description": tool["description"],
                "operation": tool["operation"],
                "input_schema": schema,
            }
        ),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    current = await client.get(f"/api/v1/tools/{tool['id']}")
    assert current.json() == tool
    assert store.healthy()


@pytest.mark.parametrize("surrogate", ["\ud800", "\udfff"])
@pytest.mark.parametrize(
    "location",
    ["declared_name", "declared_name_only", "value_name", "value", "nested_name", "nested_value"],
)
async def test_validate_rejects_malformed_unicode_parameter_without_500(
    client, context, surrogate, location
):
    operation = {
        "statement": "SELECT id FROM customers WHERE region = :region",
        "parameter_types": {"region": "string"},
        "parameters": {"region": "서울"},
    }
    if location in {"declared_name", "declared_name_only"}:
        operation["parameter_types"][surrogate] = "string"
        if location == "declared_name_only":
            operation.pop("parameters")
    elif location == "value_name":
        operation["parameters"][surrogate] = "ignored"
    elif location == "value":
        operation["parameters"]["region"] = surrogate
    elif location == "nested_name":
        operation["parameters"]["region"] = {"nested": [{surrogate: "ignored"}]}
    else:
        operation["parameters"]["region"] = {"nested": [surrogate]}
    response = await client.post(
        "/api/v1/validate",
        content=json.dumps({"context_id": context["id"], "operation": operation}),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 200
    assert not response.json()["valid"]
    assert response.json()["errors"][0]["code"] == "parameter_type_mismatch"
    # Error messages and references must not echo strings that cannot be serialized.
    assert surrogate not in response.text and "\\ud" not in response.text


async def test_validate_accepts_valid_non_ascii_parameter_values(client, context):
    response = await client.post(
        "/api/v1/validate",
        json={
            "context_id": context["id"],
            "operation": {
                "statement": "SELECT id FROM customers WHERE region = :region",
                "parameter_types": {"region": "string"},
                "parameters": {"region": "서울 🔑"},
            },
        },
    )
    assert response.status_code == 200
    assert response.json()["valid"]
