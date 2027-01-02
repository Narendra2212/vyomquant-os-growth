"""Shared types and a strict JSON-schema validator.

The validator covers the subset the tool schemas use and rejects schemas that use anything else, so
a keyword it does not enforce cannot sit in a schema looking enforced. Objects must declare
`additionalProperties: false`; unknown fields are an error, never ignored.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

_KEYWORDS = {"type", "properties", "required", "additionalProperties", "items", "enum",
             "minLength", "maxLength", "minimum", "maximum", "minItems", "maxItems", "pattern",
             "description"}
_TYPES: dict[str, type | tuple[type, ...]] = {
    "object": dict, "array": list, "string": str, "integer": int, "number": (int, float),
    "boolean": bool, "null": type(None)}


class SchemaError(ValueError):
    """The value does not match. The message names the field and the rule, never the value."""


def check_schema(schema: dict, path: str = "$") -> None:
    unknown = set(schema) - _KEYWORDS
    if unknown:
        raise SchemaError(f"{path}: schema keyword not supported: {sorted(unknown)[0]}")
    types = schema.get("type")
    for name in ([types] if isinstance(types, str) else types or ()):
        if name not in _TYPES:
            raise SchemaError(f"{path}: unknown type {name}")
    if types is None and "enum" not in schema:
        raise SchemaError(f"{path}: needs a type or an enum")
    if types == "object":
        if schema.get("additionalProperties") is not False:
            raise SchemaError(f"{path}: objects must set additionalProperties to false")
        missing = set(schema.get("required", ())) - set(schema.get("properties", {}))
        if missing:
            raise SchemaError(f"{path}: required field not declared: {sorted(missing)[0]}")
    for key, sub in schema.get("properties", {}).items():
        check_schema(sub, f"{path}.{key}")
    if "items" in schema:
        check_schema(schema["items"], f"{path}[]")


def is_type(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return name == "boolean"
    if name == "integer" and isinstance(value, float):
        return value.is_integer()
    if name == "array":
        return isinstance(value, (list, tuple))
    return isinstance(value, _TYPES[name])


def validate(value: Any, schema: dict, path: str = "$") -> None:
    types = schema.get("type")
    names = [types] if isinstance(types, str) else list(types or ())
    if names and not any(is_type(value, n) for n in names):
        raise SchemaError(f"{path}: expected {' or '.join(names)}")
    if "enum" in schema and value not in schema["enum"]:
        raise SchemaError(f"{path}: not one of the allowed values")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            raise SchemaError(f"{path}: too short")
        if len(value) > schema.get("maxLength", 20_000):
            raise SchemaError(f"{path}: too long")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise SchemaError(f"{path}: wrong format")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if value != value or value in (float("inf"), float("-inf")):
            raise SchemaError(f"{path}: not a finite number")
        if value < schema.get("minimum", value) or value > schema.get("maximum", value):
            raise SchemaError(f"{path}: out of range")
    elif isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 200):
            raise SchemaError(f"{path}: wrong number of items")
        for i, item in enumerate(value):
            validate(item, schema.get("items", {"type": list(_TYPES)}), f"{path}[{i}]")
    elif isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", ()):
            if key not in value:
                raise SchemaError(f"{path}.{key}: required")
        for key, sub in value.items():
            if key not in props:
                raise SchemaError(f"{path}: unknown field")
            validate(sub, props[key], f"{path}.{key}")


def obj(required: tuple[str, ...] | list[str] = (), **props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(required),
            "additionalProperties": False}


def s(description: str = "", *, max: int = 500, min: int = 0, enum=None, pattern=None) -> dict:
    out: dict[str, Any] = {"type": "string", "maxLength": max}
    if min:
        out["minLength"] = min
    if description:
        out["description"] = description
    if enum:
        out["enum"] = list(enum)
    if pattern:
        out["pattern"] = pattern
    return out


def i(description: str = "", *, low: int = 0, high: int = 1_000_000_000) -> dict:
    return {"type": "integer", "minimum": low, "maximum": high, "description": description}


def n(description: str = "", *, low: float = -1e12, high: float = 1e12) -> dict:
    return {"type": "number", "minimum": low, "maximum": high, "description": description}


def b(description: str = "") -> dict:
    return {"type": "boolean", "description": description}


def arr(items: dict, *, max: int = 50, min: int = 0, description: str = "") -> dict:
    return {"type": "array", "items": items, "maxItems": max, "minItems": min,
            "description": description}


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)


def digest(value: Any) -> str:
    text = value if isinstance(value, str) else canonical(value)
    return hashlib.sha256(text.encode()).hexdigest()
