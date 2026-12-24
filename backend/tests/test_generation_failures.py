"""What a failed or overtaken generation answers and leaves behind: no SQL in public
diagnostics, no draft from an old Context version, no provider call for an impossible request."""

import pytest

from tests.test_generate_api import ask, detail, not_ok, ok
from tests.test_generate_api import context as context
from tests.test_generate_api import fake as fake
from tests.test_metric_api import metric_context as metric_context
from tests.test_metric_contracts import plan as metric_plan
from tests.test_mixed_plan import mixed
from tests.test_tool_selection import choice, saved_tool

PRIVATE_VALUE = "REVIEW_PRIVATE_VALUE"
REJECTED_SQL = [
    f"SELECT id FROM customers WHERE region = '{PRIVATE_VALUE}' AND",
    f"SELECT CAST(lower('{PRIVATE_VALUE} now') AS timestamp)",
    f"SELECT DATE ':region {PRIVATE_VALUE}'",
    f'SELECT id FROM "SELECT {PRIVATE_VALUE}"',
    f"SELECT 1 WHERE '{PRIVATE_VALUE}' = '{PRIVATE_VALUE}'",
]


@pytest.mark.parametrize("route", ["sql", "repair", "fallback", "metric", "ambiguous"])
async def test_unpinned_generation_rejects_context_changed_while_waiting(
    client, context, metric_context, fake, route
):
    current = metric_context if route == "metric" else context
    output = ok("SELECT id FROM customers", [])
    if route == "metric":
        outputs = [metric_plan()]
    elif route == "repair":
        outputs = [ok("SELECT missing FROM customers", []), output]
    elif route == "fallback":
        await saved_tool(client, context)
        outputs = [choice("generate"), output]
    elif route == "ambiguous":
        outputs = [not_ok("ambiguous", "Choose a region.", ["Which region?"])]
    else:
        outputs = [output]
    provider = fake(*outputs)
    original = provider.generate_structured

    async def changed(*args):
        result = await original(*args)
        if len(provider.calls) == len(outputs):
            body = {
                k: current[k]
                for k in ("name", "dialect", "timezone", "allow_generated_sql", "definition")
            }
            body.update(name="changed-context", expected_version=current["version"])
            updated = await client.put(f"/api/v1/contexts/{current['id']}", json=body)
            assert updated.status_code == 200, updated.text
        return result

    provider.generate_structured = changed
    response = await ask(client, current)
    assert response.status_code == 409, response.text
    assert response.json()["error"] == "context_changed"
    record = await detail(client, response.json()["details"]["generation_id"])
    assert record["status"] == "failed"
    assert record["operation"] is record["operations"] is record["validation"] is None
    assert record["source"] is None
    draft = await client.post("/api/v1/tools/draft", json={"generation_id": record["id"]})
    assert draft.status_code == 409


@pytest.mark.parametrize("statement", REJECTED_SQL)
@pytest.mark.parametrize("mixed_plan", [False, True])
async def test_rejected_sql_stays_in_history_not_public_diagnostics(
    client, context, fake, statement, mixed_plan
):
    outputs = [ok(statement, []), ok(statement, [])]
    if mixed_plan:
        await saved_tool(client, context)
        outputs.insert(0, mixed())
    provider = fake(*outputs)
    response = await ask(client, context, question=f"List customers for {PRIVATE_VALUE}")
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["error"] == "generation_invalid"
    assert PRIVATE_VALUE not in response.text and "SELECT" not in response.text
    assert body["details"]["validation_errors"]
    if mixed_plan:
        assert body["details"]["step_id"] == "step_2"
    record = await detail(client, body["details"]["generation_id"])
    assert record["operation"]["statement"] == statement
    assert record["status"] == "failed"
    assert len(provider.calls) == len(outputs)


@pytest.mark.parametrize(
    "reference_time,timezone",
    [
        ("9999-12-31T23:59:59-01:00", "UTC"),
        ("0001-01-01T00:00:00+01:00", "UTC"),
        ("9999-12-31T23:59:59Z", "Asia/Seoul"),
        ("0001-01-01T00:00:00Z", "America/New_York"),
    ],
)
async def test_reference_time_conversion_overflow_is_rejected_before_provider(
    client, context, fake, reference_time, timezone
):
    provider = fake()
    body = {
        k: context[k] for k in ("name", "dialect", "timezone", "allow_generated_sql", "definition")
    }
    body.update(timezone=timezone, expected_version=context["version"])
    updated = await client.put(f"/api/v1/contexts/{context['id']}", json=body)
    assert updated.status_code == 200
    response = await ask(client, context, reference_time=reference_time)
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "invalid_reference_time"
    assert provider.calls == []
