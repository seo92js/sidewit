import copy

import pytest

from sidewit.domain.params import value_matches_type
from sidewit.validation.input_schema import (
    input_order,
    input_schema_for,
    input_schema_issues,
    nullable_inputs,
    parameter_types,
    resolve_arguments,
)

SCHEMA = {
    "type": "object",
    "properties": {
        "region": {"type": "string", "description": "지역", "enum": ["서울", "부산"]},
        "start_date": {"type": "string", "format": "date"},
        "since": {"type": "string", "format": "date-time"},
        "days": {"type": "integer"},
        "min_amount": {"type": "number"},
        "completed_only": {"type": "boolean"},
    },
    "required": ["region", "start_date", "since", "days", "min_amount", "completed_only"],
    "additionalProperties": False,
}


def mutate(fn):
    schema = copy.deepcopy(SCHEMA)
    fn(schema)
    return schema


def refs(schema):
    issues = input_schema_issues(schema)
    assert all(i.code == "invalid_input_schema" for i in issues)
    return [i.ref for i in issues]


def test_valid_schema_has_no_issues():
    assert input_schema_issues(SCHEMA) == []


def test_empty_inputs_are_allowed():
    schema = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    assert input_schema_issues(schema) == []


@pytest.mark.parametrize(
    ("change", "expected_ref"),
    [
        (lambda s: s.update(type="array"), "type"),
        (lambda s: s.pop("additionalProperties"), "additionalProperties"),
        (lambda s: s.update(additionalProperties=True), "additionalProperties"),
        (lambda s: s.update(**{"$schema": "x"}), "$schema"),
        (lambda s: s.update(properties=[]), "properties"),
        (lambda s: s["required"].append("ghost"), "required"),
        (lambda s: s["required"].append("days"), "required"),
        (lambda s: s.update(required="days"), "required"),
        (lambda s: s["properties"]["days"].update(default=30), "properties.days.default"),
        (lambda s: s["properties"]["days"].update(minimum=1), "properties.days.minimum"),
        (lambda s: s["properties"]["days"].update(type="array"), "properties.days.items"),
        (lambda s: s["properties"]["days"].update(type="null"), "properties.days.type"),
        (lambda s: s["properties"]["days"].update(format="date"), "properties.days.format"),
        (
            lambda s: s["properties"]["start_date"].update(format="email"),
            "properties.start_date.format",
        ),
        (lambda s: s["properties"]["days"].update(enum=[1, 2]), "properties.days.enum"),
        (lambda s: s["properties"]["region"].update(enum=[]), "properties.region.enum"),
        (lambda s: s["properties"]["region"].update(enum=["a", "a"]), "properties.region.enum"),
        (
            lambda s: s["properties"]["region"].update(description=1),
            "properties.region.description",
        ),
    ],
)
def test_invalid_input_schema(change, expected_ref):
    assert expected_ref in refs(mutate(change))


@pytest.mark.parametrize("name", ["Region", "start-date", "1days", "_x", "a" * 65])
def test_input_names_must_be_canonical_parameter_names(name):
    schema = {
        "type": "object",
        "properties": {name: {"type": "string"}},
        "required": [name],
        "additionalProperties": False,
    }
    assert f"properties.{name}" in refs(schema)


def test_non_object_schema():
    assert input_schema_issues(["not", "a", "schema"])[0].code == "invalid_input_schema"


def test_parameter_types_and_round_trip():
    types = parameter_types(SCHEMA)
    assert types == {
        "region": "string",
        "start_date": "date",
        "since": "date-time",
        "days": "integer",
        "min_amount": "number",
        "completed_only": "boolean",
    }
    generated = input_schema_for(types)
    assert input_schema_issues(generated) == []
    assert parameter_types(generated) == types
    assert generated["required"] == list(types)


GOOD_ARGS = {
    "region": "서울",
    "start_date": "2026-09-01",
    "since": "2026-09-01T00:00:00+09:00",
    "days": 30,
    "min_amount": 9.5,
    "completed_only": True,
}


def codes(arguments, schema=SCHEMA):
    return [(i.code, i.ref) for i in resolve_arguments(schema, arguments)[2]]


def test_valid_arguments():
    assert codes(GOOD_ARGS) == []


def test_missing_and_unexpected_arguments():
    arguments = {k: v for k, v in GOOD_ARGS.items() if k != "days"} | {"extra": 1}
    assert codes(arguments) == [("missing_argument", "days"), ("unexpected_argument", "extra")]


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        ("region", 1),
        ("start_date", "2026/09/01"),
        ("start_date", "2026-09-01T00:00:00+09:00"),
        ("since", "2026-09-01T00:00:00"),
        ("days", "30"),
        ("days", True),
        ("days", 1.5),
        ("min_amount", "9.5"),
        ("completed_only", "true"),
        ("region", None),
        # PostgreSQL limits: bigint, and a UTC offset below 16 hours.
        ("days", 2**63),
        ("days", -(2**63) - 1),
        ("since", "2026-09-01T00:00:00+16:00"),
        ("since", "2026-09-01T00:00:00-23:59"),
    ],
)
def test_argument_type_mismatch(name, bad):
    assert codes(GOOD_ARGS | {name: bad}) == [("argument_type_mismatch", name)]


@pytest.mark.parametrize(
    "value",
    [
        "2024-W01-1T10:00+09:00",
        "2024-01-01T10+09:00",
        "20240101T100000+0900",
        "2024-01-01T10:00:00",
        "2024-01-01 10:00:00+09:00",
        "2024-01-01T10:00:00.1234567+09:00",
    ],
)
def test_date_time_rejects_forms_outside_the_documented_grammar(value):
    assert not value_matches_type(value, "date-time")


@pytest.mark.parametrize(
    "value",
    [
        "2024-01-01T10:00:00+09:00",
        "2024-01-01T10:00+09:00",
        "2024-01-01T10:00:00Z",
        "2024-01-01T10:00:00.123456-05:30",
        "2024-01-01t10:00:00z",
        "1890-01-01T10:00:00+08:27:52",
    ],
)
def test_date_time_accepts_absolute_iso_forms(value):
    assert value_matches_type(value, "date-time")


def test_argument_not_in_enum():
    assert codes(GOOD_ARGS | {"region": "대구"}) == [("argument_not_in_enum", "region")]


# optional inputs and defaults -------------------------------------------------------------

OPTIONAL = {
    "type": "object",
    "properties": {
        "region": {"type": "string", "enum": ["서울", "부산"]},
        "days": {"type": "integer", "default": 30},
        "status": {"type": "string"},
        "cities": {
            "type": "array",
            "items": {"type": "string", "enum": ["서울", "부산", "대구"]},
            "minItems": 1,
            "maxItems": 2,
        },
        "since": {"type": "array", "items": {"type": "string", "format": "date"}},
    },
    "required": ["region"],
    "additionalProperties": False,
}


def test_optional_defaulted_and_array_inputs_are_valid():
    assert input_schema_issues(OPTIONAL) == []
    assert parameter_types(OPTIONAL) == {
        "region": "string",
        "days": "integer",
        "status": "string",
        "cities": "string[]",
        "since": "date[]",
    }
    # Required inputs as listed, then optional inputs by name.
    assert input_order(OPTIONAL) == ["region", "cities", "days", "since", "status"]
    assert nullable_inputs(OPTIONAL) == {"status", "cities", "since"}


def optional(fn):
    schema = copy.deepcopy(OPTIONAL)
    fn(schema)
    return schema


@pytest.mark.parametrize(
    ("change", "expected_ref"),
    [
        (lambda s: s["properties"]["region"].update(default="서울"), "properties.region.default"),
        (lambda s: s["properties"]["days"].update(default="30"), "properties.days.default"),
        (lambda s: s["properties"]["days"].update(default=None), "properties.days.default"),
        (
            lambda s: s["properties"]["status"].update(enum=["A"], default="B"),
            "properties.status.default",
        ),
        (lambda s: s["properties"]["cities"].update(default=[]), "properties.cities.default"),
        (lambda s: s["properties"]["cities"].update(default=["제주"]), "properties.cities.default"),
        (lambda s: s["properties"]["cities"].pop("items"), "properties.cities.items"),
        (
            lambda s: s["properties"]["cities"].update(items={"type": "array"}),
            "properties.cities.items",
        ),
        (
            lambda s: s["properties"]["cities"]["items"].update(minLength=1),
            "properties.cities.items.minLength",
        ),
        (
            lambda s: s["properties"]["cities"]["items"].update(enum=[1]),
            "properties.cities.items.enum",
        ),
        (lambda s: s["properties"]["cities"].update(minItems=0), "properties.cities.minItems"),
        (lambda s: s["properties"]["cities"].update(maxItems=101), "properties.cities.maxItems"),
        (lambda s: s["properties"]["cities"].update(maxItems=True), "properties.cities.maxItems"),
        (lambda s: s["properties"]["cities"].update(minItems=3), "properties.cities.minItems"),
        (lambda s: s["properties"]["cities"].update(enum=["서울"]), "properties.cities.enum"),
        (lambda s: s["properties"]["cities"].update(format="date"), "properties.cities.format"),
        (
            lambda s: s["properties"]["days"].update(items={"type": "string"}),
            "properties.days.items",
        ),
    ],
)
def test_invalid_optional_and_array_inputs(change, expected_ref):
    assert expected_ref in refs(optional(change))


def resolved(arguments):
    values, sources, issues = resolve_arguments(OPTIONAL, arguments)
    assert issues == []
    return values, sources


def test_omitted_inputs_take_defaults_or_null_in_order():
    values, sources = resolved({"region": "서울"})
    assert list(values) == ["region", "cities", "days", "since", "status"]
    assert values == {"region": "서울", "cities": None, "days": 30, "since": None, "status": None}
    assert sources == {
        "region": "provided",
        "cities": "omitted",
        "days": "default",
        "since": "omitted",
        "status": "omitted",
    }


def test_explicit_null_means_omitted_for_optional_inputs_only():
    values, sources = resolved({"region": "서울", "days": None, "status": None})
    assert (values["days"], sources["days"]) == (30, "default")
    assert (values["status"], sources["status"]) == (None, "omitted")
    assert codes({"region": None}, OPTIONAL) == [("argument_type_mismatch", "region")]


def test_default_is_copied_per_invocation():
    schema = optional(lambda s: s["properties"]["cities"].update(default=["서울"]))
    first = resolve_arguments(schema, {"region": "서울"})[0]
    first["cities"].append("부산")
    assert resolve_arguments(schema, {"region": "서울"})[0]["cities"] == ["서울"]


def test_array_arguments():
    values, sources = resolved(
        {"region": "서울", "cities": ["서울", "부산"], "since": ["2026-09-01"]}
    )
    assert values["cities"] == ["서울", "부산"]
    assert sources["cities"] == "provided"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ([], [("argument_type_mismatch", "cities")]),
        (["서울", "부산", "대구"], [("argument_type_mismatch", "cities")]),
        ("서울", [("argument_type_mismatch", "cities")]),
        (["서울", 1], [("argument_type_mismatch", "cities[1]")]),
        (["제주"], [("argument_not_in_enum", "cities[0]")]),
    ],
)
def test_invalid_array_arguments(value, expected):
    assert codes({"region": "서울", "cities": value}, OPTIONAL) == expected


def test_array_items_check_their_format():
    assert codes({"region": "서울", "since": ["2026/09/01"]}, OPTIONAL) == [
        ("argument_type_mismatch", "since[0]")
    ]


@pytest.mark.parametrize(
    ("name", "edge"),
    [
        ("days", 2**63 - 1),
        ("days", -(2**63)),
        ("since", "2026-09-01T00:00:00+15:59:59"),
        ("since", "2026-09-01T00:00:00-15:59"),
    ],
)
def test_arguments_at_postgresql_limits_are_accepted(name, edge):
    assert codes(GOOD_ARGS | {name: edge}) == []
