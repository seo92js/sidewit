"""Free-text request fields are bounded like the rest of the API (422 before any work)."""

import pytest

from sidewit.bundle.files import BundleContext, BundleTool
from sidewit.domain.context import MAX_CONTEXT_NAME, MAX_FIELD_REF
from sidewit.domain.tool import MAX_TOOL_DESCRIPTION
from tests.test_generate_api import ask
from tests.test_generate_api import context as context
from tests.test_generate_api import fake as fake
from tests.test_tool_catalog_shortlist import tool_body


@pytest.mark.parametrize(
    ("length", "status"), [(MAX_CONTEXT_NAME, 201), (MAX_CONTEXT_NAME + 1, 422)]
)
async def test_context_name_is_bounded(client, length, status):
    res = await client.post(
        "/api/v1/contexts", json={"name": "c" * length, "dialect": "postgresql"}
    )
    assert res.status_code == status, res.text


@pytest.mark.parametrize(
    ("length", "status"), [(MAX_TOOL_DESCRIPTION, 201), (MAX_TOOL_DESCRIPTION + 1, 422)]
)
async def test_tool_description_is_bounded(client, context, length, status):
    body = tool_body(context, "count_customers", "d" * length, "SELECT COUNT(*) FROM customers", {})
    res = await client.post("/api/v1/tools", json=body)
    assert res.status_code == status, res.text


@pytest.mark.parametrize(
    "options",
    [
        {"metric_id": "m" * 65},
        {"metric_id": "orders_count", "date_field": "f" * (MAX_FIELD_REF + 1)},
    ],
)
async def test_metric_options_are_bounded_before_any_llm_call(client, context, fake, options):
    provider = fake()
    res = await ask(client, context, **options)
    assert res.status_code == 422 and res.json()["error"] == "invalid_request"
    assert not provider.calls


def test_bundle_files_use_the_same_bounds():
    with pytest.raises(ValueError):
        BundleContext(name="c" * (MAX_CONTEXT_NAME + 1), dialect="postgresql")
    with pytest.raises(ValueError):
        BundleTool(
            name="t",
            description="d" * (MAX_TOOL_DESCRIPTION + 1),
            input_schema={},
            statement="SELECT 1",
        )
