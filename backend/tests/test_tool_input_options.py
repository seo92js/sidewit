"""Optional, defaulted and array Tool inputs (SPEC §4.1, §5.4, §7.5)."""

import pytest

from sidewit.generation.tool_plan import ToolPlanSelection
from tests.test_generate_api import ask, detail
from tests.test_generate_api import fake as fake

DEFINITION = {
    "resources": [
        {
            "name": "members",
            "fields": [
                {"name": "id", "type": "bigint", "primary_key": True, "nullable": False},
                {"name": "city", "type": "text"},
                {"name": "status", "type": "text", "allowed_values": ["ACTIVE", "INACTIVE"]},
                {"name": "joined_at", "type": "timestamptz"},
            ],
        }
    ],
    "relations": [],
    "rules": [],
}


@pytest.fixture
async def context(client):
    res = await client.post(
        "/api/v1/contexts",
        json={
            "name": "members",
            "dialect": "postgresql",
            "timezone": "Asia/Seoul",
            "definition": DEFINITION,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


def schema(required=(), **properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


CITY = {"type": "string"}
CITIES = {"type": "array", "items": {"type": "string"}}


async def check(client, context, statement, input_schema):
    res = await client.post(
        "/api/v1/validate",
        json={
            "context_id": context["id"],
            "operation": {"type": "sql", "statement": statement},
            "input_schema": input_schema,
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    return [e["code"] for e in body["errors"]], [w["code"] for w in body["warnings"]]


# null guards ------------------------------------------------------------------------------

GUARDED = [
    "SELECT COUNT(*) FROM members m WHERE (CAST(:city AS text) IS NULL OR m.city = :city)",
    "SELECT COUNT(*) FROM members m WHERE m.status = 'ACTIVE' "
    "AND (:city::text IS NULL OR m.city = :city)",
    "SELECT COUNT(*) FROM members m WHERE (m.city = :city OR CAST(:city AS text) IS NULL)",
    "SELECT COUNT(*) FROM members m "
    "WHERE (CAST(:city AS text) IS NULL OR (m.city = :city OR m.city = lower(:city)))",
    "SELECT COUNT(*) FROM members m "
    "WHERE (CAST(:city AS text) IS NULL OR m.city = :city OR m.status = :city)",
    "SELECT COUNT(*) FROM members m "
    "WHERE m.city = :city OR (m.status = :city OR CAST(:city AS text) IS NULL)",
    "SELECT COUNT(*) FILTER (WHERE CAST(:city AS text) IS NULL OR m.city = :city) FROM members m",
    "SELECT COUNT(*) FROM members m JOIN members n "
    "ON n.id = m.id AND (CAST(:city AS text) IS NULL OR n.city = :city)",
    "SELECT m.city FROM members m GROUP BY m.city "
    "HAVING (CAST(:city AS text) IS NULL OR m.city = :city)",
]


@pytest.mark.parametrize("statement", GUARDED)
async def test_guarded_optional_input_is_valid(client, context, statement):
    errors, warnings = await check(client, context, statement, schema(city=CITY))
    assert errors == []
    assert "untyped_null_guard" not in warnings


UNGUARDED = [
    "SELECT COUNT(*) FROM members m WHERE m.city = :city",
    "SELECT COUNT(*) FROM members m WHERE NOT (CAST(:city AS text) IS NULL OR m.city = :city)",
    "SELECT COUNT(*) FROM members m "
    "WHERE m.id > 0 OR (CAST(:city AS text) IS NULL OR m.city = :city)",
    "SELECT COUNT(*) FROM members m WHERE CAST(:city AS text) IS NOT NULL AND m.city = :city",
    "SELECT COUNT(*) FROM members m WHERE (CAST(:city AS text) IS NOT NULL OR m.city = :city)",
    "SELECT COUNT(*) FROM members m "
    "WHERE (CAST(:city AS text) IS NULL AND m.id > 0) OR m.city = :city",
    "SELECT COUNT(*) FROM members m WHERE (CAST(:city AS text) IS NULL OR m.id > 0 OR m.id < 0)",
    "SELECT CASE WHEN CAST(:city AS text) IS NULL THEN 1 ELSE 0 END FROM members m",
    "SELECT COUNT(*) FROM members m "
    "WHERE (CAST(:city AS text) IS NULL OR m.id > 0) AND m.city = :city",
    "SELECT COUNT(*) FROM members m WHERE (CAST(:city AS text) IS NULL OR m.id > 0)",
    "SELECT COUNT(*) FROM members m "
    "WHERE (CAST(:city AS text) IS NULL OR m.city = :city) AND m.city <> :city",
]


@pytest.mark.parametrize("statement", UNGUARDED)
async def test_unguarded_optional_input_is_rejected(client, context, statement):
    errors, _ = await check(client, context, statement, schema(city=CITY))
    assert errors == ["optional_input_unguarded"]


async def test_one_guard_may_cover_several_inputs(client, context):
    statement = (
        "SELECT COUNT(*) FROM members m WHERE (CAST(:a AS text) IS NULL "
        "OR CAST(:b AS text) IS NULL OR m.city BETWEEN :a AND :b)"
    )
    assert (await check(client, context, statement, schema(a=CITY, b=CITY)))[0] == []


async def test_uncast_null_guard_only_warns(client, context):
    statement = "SELECT COUNT(*) FROM members m WHERE (:city IS NULL OR m.city = :city)"
    errors, warnings = await check(client, context, statement, schema(city=CITY))
    assert errors == []
    assert "untyped_null_guard" in warnings


async def test_required_and_defaulted_inputs_need_no_guard(client, context):
    statement = "SELECT COUNT(*) FROM members m WHERE m.city = :city"
    assert (await check(client, context, statement, schema(["city"], city=CITY)))[0] == []
    defaulted = schema(city=CITY | {"default": "서울"})
    assert (await check(client, context, statement, defaulted))[0] == []


# arrays -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT COUNT(*) FROM members m WHERE m.city = ANY(:cities)",
        "SELECT COUNT(*) FROM members m WHERE m.city = ANY(CAST(:cities AS text[]))",
        "SELECT COUNT(*) FROM members m WHERE m.city = SOME(:cities::text[])",
        "SELECT COUNT(*) FROM members m WHERE m.city <> ALL(:cities)",
    ],
)
async def test_array_input_compared_element_wise_is_valid(client, context, statement):
    errors, _ = await check(client, context, statement, schema(["cities"], cities=CITIES))
    assert errors == []


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT COUNT(*) FROM members m WHERE m.city IN (:cities)",
        "SELECT COUNT(*) FROM members m WHERE m.city = :cities",
        "SELECT COUNT(*) FROM members m WHERE m.city <> ANY(:cities)",
        "SELECT COUNT(*) FROM members m WHERE m.city = ALL(:cities)",
        "SELECT COUNT(*) FROM members m WHERE m.city = ANY(CAST(:cities AS text))",
        "SELECT :cities FROM members m",
    ],
)
async def test_misused_array_input_is_rejected(client, context, statement):
    errors, _ = await check(client, context, statement, schema(["cities"], cities=CITIES))
    assert "array_input_misused" in errors


async def test_in_list_misuse_suggests_any(client, context):
    res = await client.post(
        "/api/v1/validate",
        json={
            "context_id": context["id"],
            "operation": {
                "type": "sql",
                "statement": "SELECT COUNT(*) FROM members m WHERE m.city IN (:cities)",
            },
            "input_schema": schema(["cities"], cities=CITIES),
        },
    )
    [error] = [e for e in res.json()["errors"] if e["code"] == "array_input_misused"]
    assert "= ANY(:cities)" in error["message"]


async def test_optional_array_guard(client, context):
    statement = (
        "SELECT COUNT(*) FROM members m "
        "WHERE (CAST(:cities AS text[]) IS NULL OR m.city = ANY(:cities))"
    )
    assert (await check(client, context, statement, schema(cities=CITIES)))[0] == []


# allowed values ---------------------------------------------------------------------------

STATUS_SQL = "SELECT COUNT(*) FROM members m WHERE m.status = ANY(:statuses)"


async def test_array_item_enum_must_fit_allowed_values(client, context):
    statuses = {"type": "array", "items": {"type": "string", "enum": ["ACTIVE", "GONE"]}}
    errors, _ = await check(client, context, STATUS_SQL, schema(["statuses"], statuses=statuses))
    assert errors == ["input_enum_conflict"]


@pytest.mark.parametrize(
    ("statement", "prop", "valid"),
    [
        ("SELECT COUNT(*) FROM members m WHERE m.status = :status", {"default": "GONE"}, False),
        ("SELECT COUNT(*) FROM members m WHERE m.status = :status", {"default": "ACTIVE"}, True),
    ],
)
async def test_default_must_be_an_allowed_value(client, context, statement, prop, valid):
    errors, _ = await check(client, context, statement, schema(status={"type": "string"} | prop))
    assert errors == ([] if valid else ["value_not_allowed"])


async def test_array_default_items_must_be_allowed_values(client, context):
    statuses = CITIES | {"default": ["ACTIVE", "GONE"]}
    errors, _ = await check(client, context, STATUS_SQL, schema(statuses=statuses))
    assert errors == ["value_not_allowed"]


# invoke -----------------------------------------------------------------------------------

TOOL_SQL = (
    "SELECT COUNT(*) FROM members m "
    "WHERE (CAST(:city AS text) IS NULL OR m.city = :city) AND m.status = ANY(:statuses)"
)
TOOL_SCHEMA = schema(
    city=CITY | {"description": "도시. 생략하면 전체"},
    statuses={"type": "array", "items": {"type": "string"}, "default": ["ACTIVE"]},
)


@pytest.fixture
async def tool(client, context):
    res = await client.post(
        "/api/v1/tools",
        json={
            "context_id": context["id"],
            "name": "member_count",
            "description": "Count members, optionally by city and statuses.",
            "input_schema": TOOL_SCHEMA,
            "operation": {"type": "sql", "statement": TOOL_SQL},
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


async def invoke(client, tool, arguments):
    return await client.post(f"/api/v1/tools/{tool['id']}/invoke", json={"arguments": arguments})


async def test_invoke_binds_null_and_defaults_and_reports_sources(client, tool):
    res = await invoke(client, tool, {})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["operation"]["statement"] == TOOL_SQL
    assert body["operation"]["parameters"] == {"city": None, "statuses": ["ACTIVE"]}
    assert body["operation"]["parameter_types"] == {"city": "string", "statuses": "string[]"}
    assert body["argument_sources"] == {"city": "omitted", "statuses": "default"}


async def test_invoke_with_provided_optional_and_array_inputs(client, tool):
    res = await invoke(client, tool, {"city": "서울", "statuses": ["ACTIVE", "INACTIVE"]})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["operation"]["parameters"] == {"city": "서울", "statuses": ["ACTIVE", "INACTIVE"]}
    assert body["argument_sources"] == {"city": "provided", "statuses": "provided"}


@pytest.mark.parametrize(
    ("arguments", "code", "ref"),
    [
        ({"statuses": ["ACTIVE", "GONE"]}, "value_not_allowed", "members.status"),
        ({"statuses": []}, "argument_type_mismatch", "statuses"),
        ({"statuses": "ACTIVE"}, "argument_type_mismatch", "statuses"),
        ({"city": 1}, "argument_type_mismatch", "city"),
    ],
)
async def test_invoke_rejects_invalid_values(client, tool, arguments, code, ref):
    res = await invoke(client, tool, arguments)
    assert res.status_code == 422, res.text
    assert [(e["code"], e["ref"]) for e in res.json()["details"]["errors"]] == [(code, ref)]


# Generate plans ---------------------------------------------------------------------------


def plan(parameters, periods=()):
    return ToolPlanSelection(
        generated_tasks=[],
        route="plan",
        calls=[{"tool_name": "member_count", "parameters": parameters, "periods": list(periods)}],
        reason=None,
        clarifications=[],
    )


async def test_plan_collects_repeated_array_parameters_and_omits_optional(
    client, context, tool, fake
):
    fake(
        plan(
            [
                {"name": "statuses", "type": "string", "value": "ACTIVE"},
                {"name": "statuses", "type": "string", "value": "INACTIVE"},
            ]
        )
    )
    response = await ask(client, context, question="활성과 비활성 회원 수")
    assert response.status_code == 200, response.text
    [step] = response.json()["operations"]
    assert step["operation"]["parameters"] == {"city": None, "statuses": ["ACTIVE", "INACTIVE"]}
    assert step["argument_sources"] == {"city": "omitted", "statuses": "provided"}
    record = await detail(client, response.json()["generation_id"])
    assert record["operations"][0]["argument_sources"] == step["argument_sources"]


@pytest.mark.parametrize(
    "parameters",
    [
        [{"name": "city", "type": "string", "value": "서울"}] * 2,
        [{"name": "statuses", "type": "integer", "value": "1"}],
    ],
)
async def test_plan_rejects_repeated_scalars_and_wrong_item_types(
    client, context, tool, fake, parameters
):
    fake(plan(parameters))
    response = await ask(client, context)
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "invalid_tool_arguments"


async def test_optional_date_inputs_are_not_server_period_bounds(client, context, fake):
    statement = (
        "SELECT COUNT(*) FROM members m "
        "WHERE (CAST(:start_at AS timestamptz) IS NULL OR m.joined_at >= :start_at) "
        "AND (CAST(:end_at AS timestamptz) IS NULL OR m.joined_at < :end_at)"
    )
    at = {"type": "string", "format": "date-time"}
    res = await client.post(
        "/api/v1/tools",
        json={
            "context_id": context["id"],
            "name": "member_count",
            "description": "Count members who joined in an optional range.",
            "input_schema": schema(start_at=at, end_at=at),
            "operation": {"type": "sql", "statement": statement},
        },
    )
    assert res.status_code == 201, res.text
    period = {"kind": "rolling_days", "days": 7, "start": "start_at", "end": "end_at"}
    fake(plan([], periods=[period]))
    response = await ask(client, context, question="최근 7일 가입 회원 수")
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "invalid_tool_arguments"
    # Rejected as period bounds, not later by the SQL period-usage check.
    assert [e["code"] for e in response.json()["details"]["errors"]] == ["period_invalid"]


# PostgreSQL -------------------------------------------------------------------------------


async def test_invoked_operations_run_on_postgres_with_null_and_array_bindings(
    client, tool, database_url
):
    """The calling application binds null and Python lists as the driver's NULL and arrays."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    rows = [(1, "서울", "ACTIVE"), (2, "서울", "INACTIVE"), (3, "부산", "ACTIVE")]
    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS members"))
            await conn.execute(text("CREATE TABLE members (id bigint, city text, status text)"))
            for row in rows:
                await conn.execute(
                    text("INSERT INTO members VALUES (:id, :city, :status)"),
                    dict(zip(("id", "city", "status"), row, strict=True)),
                )
        cases = [
            ({}, 2),
            ({"city": "서울"}, 1),
            ({"statuses": ["ACTIVE", "INACTIVE"]}, 3),
            ({"city": "부산", "statuses": ["INACTIVE"]}, 0),
        ]
        for arguments, expected in cases:
            operation = (await invoke(client, tool, arguments)).json()["operation"]
            async with engine.connect() as conn:
                count = await conn.scalar(text(operation["statement"]), operation["parameters"])
            assert count == expected, arguments
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS members"))
        await engine.dispose()
