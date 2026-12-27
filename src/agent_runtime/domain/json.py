"""JSON value types and boundary helpers: validate values and sanitize NUL for jsonb."""

from collections.abc import Mapping
from typing import cast

type JsonValue = bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None


def to_json_value(value: object) -> JsonValue:
    """Validate that a value is JSON-serializable and return it typed as JsonValue."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, list):
        return [to_json_value(item) for item in cast(list[object], value)]
    if isinstance(value, dict):
        mapping: dict[str, JsonValue] = {}
        for key, item in cast(dict[object, object], value).items():
            if not isinstance(key, str):
                raise ValueError("JSON object keys must be strings")
            mapping[key] = to_json_value(item)
        return mapping
    raise ValueError(f"value of type {type(value).__name__} is not JSON-serializable")


def to_json_object(value: object) -> dict[str, JsonValue]:
    """Validate that a value is a JSON object and return it typed as a JsonValue dict."""
    converted = to_json_value(value)
    if not isinstance(converted, dict):
        raise ValueError("expected a JSON object")
    return cast(dict[str, JsonValue], converted)


def strip_nul(value: str) -> str:
    """Remove NUL characters so PostgreSQL text and jsonb accept the string."""
    return value.replace("\x00", "")


def sanitize_json_value(value: JsonValue) -> JsonValue:
    """Strip NUL characters from every string and key so jsonb accepts the value."""
    if isinstance(value, str):
        return strip_nul(value)
    if isinstance(value, list):
        return [sanitize_json_value(item) for item in value]
    if isinstance(value, dict):
        return {strip_nul(key): sanitize_json_value(item) for key, item in value.items()}
    return value


def sanitize_json_object(value: Mapping[str, object]) -> dict[str, JsonValue]:
    """Convert a string-keyed mapping to a NUL-free JsonValue object for jsonb storage."""
    converted = to_json_value(dict(value))
    if not isinstance(converted, dict):
        raise ValueError("expected a JSON object")
    cleaned = sanitize_json_value(converted)
    if not isinstance(cleaned, dict):
        raise ValueError("expected a JSON object")
    return cast(dict[str, JsonValue], cleaned)
