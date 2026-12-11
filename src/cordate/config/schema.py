"""The deliberately small JSON Schema dialect shared by tools and configuration."""

from __future__ import annotations

import math
from typing import Any

from cordate.errors import ResearchError

SCHEMA_KEYS = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "uniqueItems",
        "description",
    }
)
JSON_TYPES = frozenset(
    {"object", "array", "string", "integer", "number", "boolean", "null"}
)


def _bad(message: str, path: str, code: str = "invalid_schema") -> None:
    raise ResearchError(code, message, {"path": path})


def check_json(
    value: Any, path: str = "$", depth: int = 0, *, code: str = "invalid_arguments"
) -> None:
    """Reject non-JSON data (including non-finite numbers and recursive results)."""
    if depth > 64:
        _bad("JSON nesting exceeds 64 levels", path, code)
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float:
        if not math.isfinite(value):
            _bad("Numbers must be finite", path, code)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                _bad("Object keys must be strings", path, code)
            check_json(item, f"{path}.{key}", depth + 1, code=code)
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            check_json(item, f"{path}[{index}]", depth + 1, code=code)
        return
    _bad("Value is not JSON serializable", path, code)


def json_value_key(value):
    """JSON equality for enums: numeric equivalents match, booleans remain distinct."""
    if isinstance(value, dict):
        return ("object", frozenset((key, json_value_key(item)) for key, item in value.items()))
    if isinstance(value, (list, tuple)):
        return ("array", tuple(json_value_key(item) for item in value))
    if isinstance(value, bool):
        return ("boolean", value)
    return value


def validate_json_schema(schema: Any, path: str = "$", depth: int = 0) -> None:
    if depth > 64 or not isinstance(schema, dict):
        _bad("Schema must be a bounded object", path)
    unknown = set(schema) - SCHEMA_KEYS
    if unknown:
        _bad("Unsupported schema keywords: " + ", ".join(sorted(unknown)), path)
    kind = schema.get("type")
    if not isinstance(kind, str) or kind not in JSON_TYPES:
        _bad("Schema requires one supported type", path)
    if "description" in schema and not isinstance(schema["description"], str):
        _bad("description must be text", path)
    if "uniqueItems" in schema and type(schema["uniqueItems"]) is not bool:
        _bad("uniqueItems must be a boolean", path)
    if "enum" in schema:
        if not isinstance(schema["enum"], list) or not schema["enum"]:
            _bad("enum must be a nonempty list", path)
        check_json(schema["enum"], path + ".enum")
        if len({json_value_key(item) for item in schema["enum"]}) != len(schema["enum"]):
            _bad("enum contains duplicates", path)
    permitted = {
        "object": {"properties", "required", "additionalProperties"},
        "array": {"items", "minItems", "maxItems", "uniqueItems"},
        "string": {"minLength", "maxLength"},
        "integer": {"minimum", "maximum"},
        "number": {"minimum", "maximum"},
        "boolean": set(),
        "null": set(),
    }[kind] | {"type", "description", "enum"}
    if set(schema) - permitted:
        _bad("Schema keyword does not apply to its type", path)
    if kind == "object":
        props = schema.get("properties", {})
        if not isinstance(props, dict) or any(not isinstance(k, str) for k in props):
            _bad("properties must map field names to schemas", path)
        for name, child in props.items():
            validate_json_schema(child, path + "." + name, depth + 1)
        required = schema.get("required", [])
        if not isinstance(required, list) or any(
            not isinstance(k, str) for k in required
        ):
            _bad("required must be a list of names", path)
        if len(required) != len(set(required)) or not set(required).issubset(props):
            _bad("Required fields must be unique declared properties", path)
        extra = schema.get("additionalProperties", True)
        if not isinstance(extra, (bool, dict)):
            _bad("additionalProperties must be boolean or a schema", path)
        if isinstance(extra, dict):
            validate_json_schema(extra, path + ".*", depth + 1)
    if kind == "array":
        if "items" not in schema:
            _bad("Array schema requires items", path)
        validate_json_schema(schema["items"], path + "[]", depth + 1)
    for low, high in (
        ("minimum", "maximum"),
        ("minLength", "maxLength"),
        ("minItems", "maxItems"),
    ):
        for key in (low, high):
            if key not in schema:
                continue
            value = schema[key]
            if key in ("minimum", "maximum"):
                if type(value) not in (int, float) or (
                    type(value) is float and not math.isfinite(value)
                ):
                    _bad(key + " must be finite", path)
            elif type(value) is not int or value < 0:
                _bad(key + " must be a nonnegative integer", path)
        if low in schema and high in schema and schema[low] > schema[high]:
            _bad("Schema minimum exceeds maximum", path)


def validate_value(
    value: Any, schema: dict, path: str = "$", *, code: str = "invalid_arguments"
) -> Any:
    """Validate and normalize exact integral JSON numbers without truncation."""
    check_json(value, path, code=code)
    kind = schema["type"]
    valid = {
        "object": isinstance(value, dict),
        "array": isinstance(value, (list, tuple)),
        "string": isinstance(value, str),
        "boolean": type(value) is bool,
        "null": value is None,
        "number": type(value) in (int, float),
        "integer": type(value) is int or (type(value) is float and value.is_integer()),
    }[kind]
    if not valid:
        _bad("Expected " + kind, path, code)
    if kind == "integer":
        value = int(value)
    if "enum" in schema:
        key = json_value_key(value)
        if not any(key == json_value_key(choice) for choice in schema["enum"]):
            _bad("Value is not in enum", path, code)
    if kind == "object":
        props = schema.get("properties", {})
        absent = set(schema.get("required", ())) - set(value)
        if absent:
            _bad("Missing fields: " + ", ".join(sorted(absent)), path, code)
        result = {}
        for name, item in value.items():
            if name in props:
                result[name] = validate_value(
                    item, props[name], path + "." + name, code=code
                )
            else:
                extra = schema.get("additionalProperties", True)
                if extra is False:
                    _bad("Unexpected field " + name, path, code)
                result[name] = (
                    validate_value(item, extra, path + "." + name, code=code)
                    if isinstance(extra, dict)
                    else item
                )
        return result
    if kind == "array":
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get(
            "maxItems", math.inf
        ):
            _bad("Array length outside allowed bounds", path, code)
        if schema.get("uniqueItems") and len(set(map(json_value_key, value))) != len(value):
            _bad("Array items must be distinct", path, code)
        return [
            validate_value(item, schema["items"], f"{path}[{index}]", code=code)
            for index, item in enumerate(value)
        ]
    if kind == "string":
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get(
            "maxLength", math.inf
        ):
            _bad("String length outside allowed bounds", path, code)
    if kind in ("integer", "number"):
        if value < schema.get("minimum", -math.inf) or value > schema.get(
            "maximum", math.inf
        ):
            _bad("Number outside allowed bounds", path, code)
    return value
