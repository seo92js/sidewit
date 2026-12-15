"""Tool input contract (SPEC §4.1): the restricted JSON Schema subset and argument checks.

A flat object of scalar or scalar-array inputs. Inputs missing from `required` are optional:
they take their `default`, or bind null when they have none (the SQL must then guard them,
SPEC §7.5).
"""

import copy
from typing import Any, Literal

from sidewit.domain.issue import Issue
from sidewit.domain.params import (
    DATE_TYPES,
    PARAM_NAME_PATTERN,
    InputType,
    valid_json_unicode,
    value_matches_type,
)

_TOP_LEVEL_KEYS = {"type", "properties", "required", "additionalProperties"}
_SCALAR_KEYS = {"type", "format", "description", "enum", "default"}
_ARRAY_KEYS = {"type", "items", "minItems", "maxItems", "description", "default"}
_ITEM_KEYS = {"type", "format", "enum"}
_SCALAR_TYPES = {"string", "integer", "number", "boolean"}
MAX_ARRAY_ITEMS = 100

ArgumentSource = Literal["provided", "default", "omitted"]


def input_schema_issues(schema: Any) -> list[Issue]:
    issues: list[Issue] = []

    def bad(message: str, ref: str | None = None) -> None:
        issues.append(Issue(code="invalid_input_schema", message=message, ref=ref))

    if not isinstance(schema, dict):
        bad("input_schema must be a JSON object.")
        return issues
    if not valid_json_unicode(schema):
        bad("input_schema strings must contain valid Unicode.")
        return issues
    if _non_string_key(schema):
        # Only YAML can produce one (`no:` is false, `1:` an integer); JSON keys are strings.
        bad("input_schema keys must be strings; quote names such as 'no' or '1'.")
        return issues
    for key in sorted(schema.keys() - _TOP_LEVEL_KEYS):
        bad(f"Keyword '{key}' is not supported at the top level.", key)
    if schema.get("type") != "object":
        bad("input_schema type must be 'object'.", "type")
    if schema.get("additionalProperties") is not False:
        bad("additionalProperties must be false.", "additionalProperties")

    properties = schema.get("properties")
    if not isinstance(properties, dict):
        bad("properties must be an object.", "properties")
        properties = {}

    required = schema.get("required")
    if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
        bad("required must be a list of property names.", "required")
        required = None
    else:
        if len(required) != len(set(required)):
            bad("required must not repeat names.", "required")
        unknown = [n for n in required if n not in properties]
        if unknown:
            bad("required lists names that are not properties: " + ", ".join(unknown), "required")

    for name, prop in properties.items():
        _property_issues(name, prop, required, bad)
    return issues


def _non_string_key(value: Any) -> bool:
    pending = [value]  # iterative: input_schema nesting is bounded only by the body size
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if any(not isinstance(k, str) for k in item):
                return True
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def _property_issues(name: str, prop: Any, required: list[str] | None, bad) -> None:
    ref = f"properties.{name}"
    if not PARAM_NAME_PATTERN.match(name):
        bad(f"Input '{name}' must match {PARAM_NAME_PATTERN.pattern}.", ref)
    if not isinstance(prop, dict):
        bad(f"Input '{name}' must be an object.", ref)
        return
    json_type = prop.get("type")
    if json_type == "array":
        allowed_keys = _ARRAY_KEYS
    elif isinstance(json_type, str) and json_type in _SCALAR_TYPES:
        allowed_keys = _SCALAR_KEYS
    else:
        bad(
            f"Input '{name}' type must be one of {', '.join(sorted(_SCALAR_TYPES | {'array'}))}.",
            f"{ref}.type",
        )
        return
    for key in sorted(prop.keys() - allowed_keys):
        bad(f"Keyword '{key}' on input '{name}' is not supported.", f"{ref}.{key}")
    if "description" in prop and not isinstance(prop["description"], str):
        bad(f"Input '{name}' description must be a string.", f"{ref}.description")
    if json_type == "array":
        _array_issues(name, prop, ref, bad)
    else:
        _scalar_issues(f"Input '{name}'", prop, ref, bad)

    if "default" in prop:
        if required is not None and name in required:
            bad(
                f"Input '{name}' is required; only optional inputs take a default.",
                f"{ref}.default",
            )
        elif prop["default"] is None:
            bad(f"Input '{name}' default must not be null.", f"{ref}.default")
        elif not _shape_issues(name, prop) and _value_issues(name, prop, prop["default"]):
            bad(f"Input '{name}' default does not satisfy its own schema.", f"{ref}.default")


def _scalar_issues(label: str, prop: dict[str, Any], ref: str, bad) -> None:
    json_type = prop.get("type")
    if "format" in prop and (
        json_type != "string"
        or not isinstance(prop["format"], str)
        or prop["format"] not in DATE_TYPES
    ):
        bad(f"{label} format must be 'date' or 'date-time' on a string.", f"{ref}.format")
    if "enum" in prop:
        enum = prop["enum"]
        if (
            json_type != "string"
            or not isinstance(enum, list)
            or not enum
            or not all(isinstance(v, str) for v in enum)
            or len(enum) != len(set(enum))
        ):
            bad(
                f"{label} enum must be a non-empty list of unique strings on a string.",
                f"{ref}.enum",
            )


def _array_issues(name: str, prop: dict[str, Any], ref: str, bad) -> None:
    items = prop.get("items")
    if (
        not isinstance(items, dict)
        or not isinstance(items.get("type"), str)
        or items["type"] not in _SCALAR_TYPES
    ):
        bad(
            f"Input '{name}' items must be an object with a type of "
            f"{', '.join(sorted(_SCALAR_TYPES))}.",
            f"{ref}.items",
        )
    else:
        for key in sorted(items.keys() - _ITEM_KEYS):
            bad(f"Keyword '{key}' on input '{name}' items is not supported.", f"{ref}.items.{key}")
        _scalar_issues(f"Input '{name}' items", items, f"{ref}.items", bad)
    low, high = _bounds(prop)
    if low is None:
        bad(f"Input '{name}' minItems must be an integer of at least 1.", f"{ref}.minItems")
    if high is None:
        bad(
            f"Input '{name}' maxItems must be an integer of at most {MAX_ARRAY_ITEMS}.",
            f"{ref}.maxItems",
        )
    if low is not None and high is not None and low > high:
        bad(f"Input '{name}' minItems must not exceed maxItems.", f"{ref}.minItems")


def _bounds(prop: dict[str, Any]) -> tuple[int | None, int | None]:
    """(minItems, maxItems) with defaults 1 and MAX_ARRAY_ITEMS; None where invalid."""

    def bound(key: str, default: int) -> int | None:
        value = prop.get(key, default)
        if not isinstance(value, int) or isinstance(value, bool):
            return None
        return value if 1 <= value <= MAX_ARRAY_ITEMS else None

    return bound("minItems", 1), bound("maxItems", MAX_ARRAY_ITEMS)


def _shape_issues(name: str, prop: dict[str, Any]) -> list[str]:
    """Problems with the property itself, ignoring its default."""
    found: list[str] = []
    shape = {k: v for k, v in prop.items() if k != "default"}
    _property_issues(name, shape, None, lambda message, ref=None: found.append(message))
    return found


def parameter_types(schema: dict[str, Any]) -> dict[str, InputType]:
    """Maps each property with a recognizable type to its parameter type (`string[]` for an
    array of strings). Properties with an invalid type are omitted (input_schema_issues
    reports them)."""
    types: dict[str, InputType] = {}
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return types
    for name, prop in properties.items():
        if not isinstance(prop, dict):
            continue
        if prop.get("type") == "array":
            scalar = _scalar_type(prop.get("items"))
            if scalar is not None:
                types[name] = f"{scalar}[]"  # type: ignore[assignment]
        else:
            scalar = _scalar_type(prop)
            if scalar is not None:
                types[name] = scalar  # type: ignore[assignment]
    return types


def _scalar_type(prop: Any) -> str | None:
    if (
        not isinstance(prop, dict)
        or not isinstance(prop.get("type"), str)
        or prop["type"] not in _SCALAR_TYPES
    ):
        return None
    if prop["type"] == "string" and isinstance(prop.get("format"), str):
        if prop["format"] in DATE_TYPES:
            return prop["format"]
    return prop["type"]


def required_inputs(schema: dict[str, Any]) -> list[str]:
    required = schema.get("required") if isinstance(schema, dict) else None
    return list(required) if isinstance(required, list) else []


def input_order(schema: dict[str, Any]) -> list[str]:
    """Contractual parameter order: required inputs as listed, then optional inputs by name.
    Tool files sort object keys, so property order cannot be used."""
    required = required_inputs(schema)
    return required + sorted(n for n in schema["properties"] if n not in required)


def nullable_inputs(schema: dict[str, Any]) -> frozenset[str]:
    """Optional inputs without a default: omitting them binds null."""
    required = required_inputs(schema)
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return frozenset()
    return frozenset(
        name
        for name, prop in properties.items()
        if name not in required and not (isinstance(prop, dict) and "default" in prop)
    )


def input_schema_for(types: dict[str, InputType]) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    for name, param_type in types.items():
        if param_type in DATE_TYPES:
            properties[name] = {"type": "string", "format": param_type}
        else:
            properties[name] = {"type": param_type}
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def resolve_arguments(
    schema: dict[str, Any], arguments: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, ArgumentSource], list[Issue]]:
    """Values for every input of a valid input_schema, in contractual order. An omitted (or
    null) optional input takes its default, or null without one."""
    if not valid_json_unicode(arguments):
        return (
            {},
            {},
            [Issue(code="argument_type_mismatch", message="Arguments must contain valid Unicode.")],
        )
    properties: dict[str, Any] = schema["properties"]
    required = required_inputs(schema)
    issues: list[Issue] = [
        Issue(code="missing_argument", message=f"Argument '{name}' is required.", ref=name)
        for name in required
        if name not in arguments
    ]
    issues += [
        Issue(
            code="unexpected_argument",
            message=f"Argument '{name}' is not an input of this tool.",
            ref=name,
        )
        for name in arguments
        if name not in properties
    ]
    values: dict[str, Any] = {}
    sources: dict[str, ArgumentSource] = {}
    for name in input_order(schema):
        prop = properties[name]
        value = arguments.get(name)
        if value is None and name not in required:
            if "default" in prop:
                values[name], sources[name] = copy.deepcopy(prop["default"]), "default"
            else:
                values[name], sources[name] = None, "omitted"
            continue
        if name not in arguments:
            continue  # reported as missing_argument
        issues += _value_issues(name, prop, value)
        values[name], sources[name] = value, "provided"
    return values, sources, issues


def _value_issues(name: str, prop: dict[str, Any], value: Any) -> list[Issue]:
    if prop.get("type") != "array":
        return _scalar_value_issues(name, prop, value)
    scalar = _scalar_type(prop["items"])
    low, high = _bounds(prop)
    if not isinstance(value, list) or not (low or 1) <= len(value) <= (high or MAX_ARRAY_ITEMS):
        return [
            Issue(
                code="argument_type_mismatch",
                message=f"Argument '{name}' must be a list of {low}-{high} {scalar} values.",
                ref=name,
            )
        ]
    return [
        issue
        for index, item in enumerate(value)
        for issue in _scalar_value_issues(f"{name}[{index}]", prop["items"], item)
    ]


def _scalar_value_issues(ref: str, prop: dict[str, Any], value: Any) -> list[Issue]:
    kind = _scalar_type(prop)
    if kind is None or not value_matches_type(value, kind):  # type: ignore[arg-type]
        return [
            Issue(
                code="argument_type_mismatch",
                message=f"Argument '{ref}' must be a valid {kind}.",
                ref=ref,
            )
        ]
    if "enum" in prop and value not in prop["enum"]:
        return [
            Issue(
                code="argument_not_in_enum",
                message=f"Argument '{ref}' must be one of: " + ", ".join(prop["enum"]),
                ref=ref,
            )
        ]
    return []
