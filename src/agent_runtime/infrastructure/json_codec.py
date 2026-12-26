"""Conversions between Python/JSON boundary values and the typed JsonValue alias."""

import json
from typing import cast

from agent_runtime.domain.runs import JsonValue


def as_json_value(value: object) -> JsonValue:
    """Validate that a value is JSON-serializable and return it typed as JsonValue."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, list):
        return [as_json_value(item) for item in cast(list[object], value)]
    if isinstance(value, dict):
        mapping: dict[str, JsonValue] = {}
        for key, item in cast(dict[object, object], value).items():
            if not isinstance(key, str):
                raise ValueError("JSON object keys must be strings")
            mapping[key] = as_json_value(item)
        return mapping
    raise ValueError(f"value of type {type(value).__name__} is not JSON-serializable")


def json_value_from_bytes(raw: bytes) -> JsonValue:
    """Parse UTF-8 JSON bytes into a validated JsonValue."""
    return as_json_value(json.loads(raw.decode("utf-8")))


def json_value_from_text(raw: str) -> JsonValue:
    """Parse a JSON text into a validated JsonValue."""
    return as_json_value(json.loads(raw))
