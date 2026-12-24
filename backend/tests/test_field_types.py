"""A column's scalar type decides which inputs, constants and periods it accepts. It follows
PostgreSQL's own reading of the type name, whatever spelling the Context or the DDL uses."""

import json
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from sidewit.ddl.importer import import_ddl
from sidewit.domain.context import ContextDefinition, definition_issues
from sidewit.domain.dialect import scalar_type

# The web UI's tests read this list too (frontend/tests/scalars.test.ts).
SPELLINGS = json.loads((Path(__file__).parent / "data" / "field_types.json").read_text())
UNKNOWN = SPELLINGS.pop("unknown")
KNOWN = [(name, kind) for kind, names in SPELLINGS.items() for name in names]


@pytest.mark.parametrize(("name", "kind"), KNOWN)
def test_every_spelling_of_a_type_has_the_same_kind(name, kind):
    assert scalar_type(name) == kind


@pytest.mark.parametrize("name", UNKNOWN)
def test_other_types_are_unknown_and_fail_closed(name):
    assert scalar_type(name) is None


async def test_kinds_agree_with_postgres(database_url):
    kinds = {
        **dict.fromkeys(("int2", "int4", "int8"), "integer"),
        **dict.fromkeys(("numeric", "float4", "float8"), "number"),
        "bool": "boolean",
        **dict.fromkeys(("text", "varchar", "bpchar", "uuid"), "string"),
        "date": "date",
        **dict.fromkeys(("timestamp", "timestamptz"), "date-time"),
    }
    engine = create_async_engine(database_url, poolclass=NullPool)
    async with engine.connect() as connection:
        columns = ", ".join(f"c{i} {name}" for i, (name, _) in enumerate(KNOWN))
        await connection.execute(text(f"CREATE TEMP TABLE spellings ({columns})"))
        stored = await connection.execute(
            text(
                "SELECT t.typname FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid "
                "WHERE a.attrelid = 'spellings'::regclass AND a.attnum > 0 ORDER BY a.attnum"
            )
        )
        assert [kinds[name] for name in stored.scalars()] == [kind for _, kind in KNOWN]
    await engine.dispose()


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("numeric(10, -2)", "number"),
        ("foo(10, -2)", None),
        ("a.b.c(1)", None),
        ("x" * 200 + "(" * 200, None),
    ],
)
def test_an_unusual_type_name_is_no_reason_to_fail(name, kind):
    assert scalar_type(name) == kind
    definition = ContextDefinition.model_validate(
        {"resources": [{"name": "t", "fields": [{"name": "a", "type": name}]}]}
    )
    assert definition_issues(definition) == []


@pytest.mark.parametrize("key", ["serial", "smallserial", "serial8", "int8"])
def test_an_imported_integer_key_can_be_a_metric_input(key):
    ddl = f"CREATE TABLE stores (id {key}, fee numeric);"
    imported = import_ddl(ContextDefinition(), ddl, "postgresql", "replace").definition
    raw = imported.to_json()
    raw["metrics"] = [
        {
            "id": "store_fees",
            "description": "Fees of one store",
            "resource": "stores",
            "aggregate": {"kind": "sum", "field": "stores.fee"},
            "inputs": [{"name": "store_id", "type": "integer", "field": "stores.id"}],
        }
    ]
    assert not definition_issues(ContextDefinition.model_validate(raw))


@pytest.mark.parametrize("name", ["uuid", " UUID", '"uuid"', "pg_catalog.uuid"])
def test_postgres_has_no_smallest_uuid(name):
    fields = [{"name": "key", "type": name}, {"name": "code", "type": "text"}]
    for field, valid in [("key", False), ("code", True)]:
        metric = {
            "id": "first",
            "description": "The first one",
            "resource": "stores",
            "aggregate": {"kind": "min", "field": f"stores.{field}"},
        }
        definition = ContextDefinition.model_validate(
            {"resources": [{"name": "stores", "fields": fields}], "metrics": [metric]}
        )
        assert (definition_issues(definition) == []) is valid
