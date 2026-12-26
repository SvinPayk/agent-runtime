"""Conversions between Python/JSON boundary values and the typed JsonValue alias."""

import json

from agent_runtime.domain.json import to_json_value
from agent_runtime.domain.runs import JsonValue


def as_json_value(value: object) -> JsonValue:
    """Validate that a value is JSON-serializable and return it typed as JsonValue."""
    return to_json_value(value)


def json_value_from_bytes(raw: bytes) -> JsonValue:
    """Parse UTF-8 JSON bytes into a validated JsonValue."""
    return as_json_value(json.loads(raw.decode("utf-8")))


def json_value_from_text(raw: str) -> JsonValue:
    """Parse a JSON text into a validated JsonValue."""
    return as_json_value(json.loads(raw))
