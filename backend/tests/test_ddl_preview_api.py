"""import-ddl previews a definition for one version of a Context, and saves nothing."""

import pytest

from sidewit.domain.context import ContextDefinition
from tests.test_contexts_api import create, update_body


async def test_ddl_preview_version_prevents_lost_update(client):
    context = await create(client)
    path = f"/api/v1/contexts/{context['id']}"
    request = {"ddl": "CREATE TABLE added (id int)", "expected_version": 1}
    preview = (await client.post(path + "/import-ddl", json=request)).json()
    assert preview["context_version"] == 1
    updated = await client.put(path, json=update_body(context, name="remote"))
    assert updated.status_code == 200
    stale_preview = await client.post(path + "/import-ddl", json=request)
    assert stale_preview.status_code == 409
    stale_save = await client.put(
        path,
        json=update_body(
            context, definition=preview["definition"], expected_version=preview["context_version"]
        ),
    )
    assert stale_save.status_code == 409
    assert (await client.get(path)).json() == updated.json()["context"]
    request["expected_version"] = 2
    fresh = (await client.post(path + "/import-ddl", json=request)).json()
    assert fresh["context_version"] == 2
    saved = await client.put(
        path,
        json=update_body(
            updated.json()["context"],
            definition=fresh["definition"],
            expected_version=fresh["context_version"],
        ),
    )
    assert saved.status_code == 200


async def test_sequential_ddl_uses_unsaved_base_and_resolves_pending_relations(client):
    context = await create(client)
    path = f"/api/v1/contexts/{context['id']}"
    base = ContextDefinition().model_dump(mode="json")
    first = await client.post(
        path + "/import-ddl",
        json={
            "ddl": "CREATE TABLE orders (id int PRIMARY KEY, user_id int REFERENCES users(id))",
            "expected_version": 1,
            "base_definition": base,
        },
    )
    assert first.status_code == 200
    first = first.json()
    assert len(first["pending_foreign_keys"]) == 1
    draft = first["definition"]
    draft["resources"][0]["description"] = "User-written description, not saved"
    second = await client.post(
        path + "/import-ddl",
        json={
            "ddl": "CREATE TABLE users (id int PRIMARY KEY)",
            "expected_version": 1,
            "base_definition": draft,
            "pending_foreign_keys": first["pending_foreign_keys"],
        },
    )
    assert second.status_code == 200
    second = second.json()
    assert [r["name"] for r in second["definition"]["resources"]] == ["orders", "users"]
    assert (
        second["definition"]["resources"][0]["description"] == draft["resources"][0]["description"]
    )
    assert second["definition"]["relations"] == [{"from": "orders.user_id", "to": "users.id"}]
    assert second["pending_foreign_keys"] == []
    # Preview never writes; one final save persists the combined draft.
    assert (await client.get(path)).json() == context
    saved = await client.put(path, json=update_body(context, definition=second["definition"]))
    assert saved.status_code == 200
    repeated = await client.post(
        path + "/import-ddl",
        json={
            "ddl": "CREATE TABLE users (id int PRIMARY KEY)",
            "expected_version": 2,
            "base_definition": second["definition"],
        },
    )
    assert repeated.json()["definition"] == second["definition"]
    stale = await client.post(
        path + "/import-ddl",
        json={
            "ddl": "CREATE TABLE other (id int)",
            "expected_version": 1,
            "base_definition": second["definition"],
        },
    )
    assert stale.status_code == 409


async def test_draft_preview_requires_version_and_bounds_combined_schema(client):
    context = await create(client)
    path = f"/api/v1/contexts/{context['id']}/import-ddl"
    base = ContextDefinition().model_dump(mode="json")
    response = await client.post(
        path, json={"ddl": "CREATE TABLE t (id int)", "base_definition": base}
    )
    assert response.status_code == 422
    base["resources"] = [{"name": f"t{i}", "fields": []} for i in range(100)]
    response = await client.post(
        path,
        json={
            "ddl": "CREATE TABLE extra (id int)",
            "base_definition": base,
            "expected_version": 1,
        },
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("closing", "status", "found"),
    [
        (50, 200, "unsupported_check"),  # only this CHECK is beyond the SQL limits
        (49, 422, "ddl_parse_error"),
    ],
)
async def test_nested_ddl_is_answered_without_changing_context(client, closing, status, found):
    context = await create(client)
    path = f"/api/v1/contexts/{context['id']}"
    ddl = "CREATE TABLE t (id int CHECK (" + "(" * 50 + "id > 0" + ")" * closing + "))"
    response = await client.post(path + "/import-ddl", json={"ddl": ddl})
    assert response.status_code == status
    body = response.json()
    assert found in {body.get("error"), *(w["code"] for w in body.get("warning_details", []))}
    assert (await client.get(path)).json() == context
