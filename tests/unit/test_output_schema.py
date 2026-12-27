"""Domain contract tests for Agent Profile output_schema linting and canonical hashing."""

from copy import deepcopy

import pytest
from tests.support.fixtures import (
    MINIMAL_OUTPUT_SCHEMA,
    MINIMAL_OUTPUT_SCHEMA_V2,
    NOTES_OUTPUT_SCHEMA,
)

from agent_runtime.domain.output_schema import (
    OutputSchemaError,
    output_schema_sha256,
    validate_output_schema,
)


def test_accepts_notes_schema_and_hash_is_canonical_and_order_independent() -> None:
    validated = validate_output_schema(NOTES_OUTPUT_SCHEMA)

    assert validated == NOTES_OUTPUT_SCHEMA
    digest = output_schema_sha256(NOTES_OUTPUT_SCHEMA)
    assert len(digest) == 64
    assert digest == output_schema_sha256(validated)

    reordered = dict(reversed(list(NOTES_OUTPUT_SCHEMA.items())))
    assert output_schema_sha256(reordered) == digest
    assert output_schema_sha256(MINIMAL_OUTPUT_SCHEMA) != digest
    assert output_schema_sha256(MINIMAL_OUTPUT_SCHEMA_V2) != output_schema_sha256(
        MINIMAL_OUTPUT_SCHEMA
    )


def test_hash_matches_independently_computed_canonical_json_sha256() -> None:
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}

    assert output_schema_sha256(schema) == (
        "d428361af0320252db083ae47fb1803a5fe8036ba50a016b01687290780243e1"
    )


def test_accepts_supported_constraints_refs_arrays_and_annotations() -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$comment": "lint-supported schema",
        "title": "Supported",
        "description": "Nested objects, arrays, refs and scalar constraints.",
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "minLength": 1,
                "maxLength": 20,
                "pattern": r"^[a-z]+$",
                "default": "demo",
                "examples": ["demo"],
            },
            "score": {"type": "number", "minimum": 0, "maximum": 1, "multipleOf": 0.5},
            "count": {"type": "integer", "exclusiveMinimum": 0, "exclusiveMaximum": 10},
            "kind": {"type": "string", "enum": ["a", "b"]},
            "flag": {"type": "boolean", "const": True},
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 5,
                "uniqueItems": True,
            },
            "nested": {
                "type": "object",
                "minProperties": 1,
                "maxProperties": 2,
                "properties": {"child": {"$ref": "#/$defs/child"}},
                "required": ["child"],
                "additionalProperties": False,
            },
            "metadata": {"type": "object", "additionalProperties": {"type": "string"}},
            "nullable": {"type": "null"},
        },
        "required": ["name"],
        "additionalProperties": False,
        "$defs": {
            "child": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
                "additionalProperties": True,
            }
        },
    }

    validated = validate_output_schema(schema)

    assert validated == schema


@pytest.mark.parametrize("schema", [[], "object", False, None, 42])
def test_rejects_non_object_schema_documents(schema: object) -> None:
    with pytest.raises(OutputSchemaError, match="JSON object"):
        validate_output_schema(schema)


@pytest.mark.parametrize(
    ("schema", "fragment"),
    [
        ({"properties": {}}, "object"),
        ({"type": "string"}, "object"),
        ({"type": ["object", "null"]}, "object"),
        (
            {
                "type": "object",
                "properties": {"x": {"type": ["string", "null"]}},
            },
            "type",
        ),
        (
            {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "type": "object",
            },
            "draft 2020-12",
        ),
        (
            {
                "$schema": "https://json-schema.org/draft/2019-09/schema",
                "type": "object",
            },
            "draft 2020-12",
        ),
    ],
)
def test_rejects_non_object_roots_type_lists_and_foreign_dialects(
    schema: object, fragment: str
) -> None:
    with pytest.raises(OutputSchemaError) as exc_info:
        validate_output_schema(schema)

    assert fragment in str(exc_info.value)


@pytest.mark.parametrize(
    ("schema", "fragment"),
    [
        (
            {
                "type": "object",
                "definitions": {"child": {"type": "object"}},
            },
            "definitions",
        ),
        (
            {
                "type": "object",
                "properties": {"x": {"type": "string"}},
                "patternProperties": {"^x": {"type": "string"}},
            },
            "patternProperties",
        ),
        (
            {
                "type": "object",
                "properties": {"x": {"type": "string"}},
                "propertyNames": {"pattern": "^[a-z]+$"},
            },
            "propertyNames",
        ),
        (
            {
                "type": "object",
                "properties": {"x": {"type": "array", "items": {"type": "string"}}},
                "dependentRequired": {"x": []},
            },
            "dependentRequired",
        ),
        (
            {
                "type": "object",
                "properties": {"x": {"type": "string"}},
                "dependentSchemas": {"x": {"type": "object"}},
            },
            "dependentSchemas",
        ),
        (
            {
                "type": "object",
                "properties": {"x": {"type": "string"}},
                "unevaluatedProperties": False,
            },
            "unevaluatedProperties",
        ),
        (
            {
                "type": "object",
                "properties": {
                    "x": {"type": "array", "items": {"type": "string"}},
                    "y": {"type": "array", "prefixItems": [{"type": "string"}]},
                },
            },
            "prefixItems",
        ),
        (
            {
                "type": "object",
                "properties": {"x": {"type": "array", "items": {"type": "string"}, "contains": {}}},
            },
            "contains",
        ),
        (
            {
                "type": "object",
                "properties": {
                    "x": {"type": "array", "items": {"type": "string"}},
                    "y": {"type": "array", "items": {"type": "string"}},
                },
                "unevaluatedItems": False,
            },
            "unevaluatedItems",
        ),
        (
            {
                "type": "object",
                "properties": {"x": {"type": "string", "format": "email"}},
            },
            "format",
        ),
        ({"type": "object", "properties": {"x": {"oneOf": [{"type": "string"}]}}}, "oneOf"),
        ({"type": "object", "properties": {"x": {"anyOf": [{"type": "string"}]}}}, "anyOf"),
        ({"type": "object", "properties": {"x": {"allOf": [{"type": "string"}]}}}, "allOf"),
        ({"type": "object", "properties": {"x": {"not": {"type": "string"}}}}, "not"),
        (
            {
                "type": "object",
                "properties": {
                    "x": {
                        "if": {"type": "string"},
                        "then": {"minLength": 1},
                    }
                },
            },
            "if",
        ),
        ({"type": "object", "properties": {"x": {"else": {}}}}, "else"),
        ({"type": "object", "$dynamicRef": "#node"}, "$dynamicRef"),
        ({"type": "object", "$anchor": "node"}, "$anchor"),
        ({"type": "object", "properties": {"x": {"$recursiveRef": "#"}}}, "$recursiveRef"),
        (
            {
                "type": "object",
                "properties": {
                    "x": {"type": "array", "items": {"type": "string"}},
                    "y": {"type": "array", "items": [{"type": "string"}]},
                },
            },
            "items",
        ),
    ],
)
def test_rejects_unsupported_and_legacy_constructs(schema: object, fragment: str) -> None:
    with pytest.raises(OutputSchemaError) as exc_info:
        validate_output_schema(schema)

    assert fragment in str(exc_info.value) or "unsupported" in str(exc_info.value).lower()


@pytest.mark.parametrize(
    ("schema", "fragment"),
    [
        (
            {
                "type": "object",
                "properties": {"child": {"$ref": "#/$defs/node"}},
                "$defs": {
                    "node": {
                        "type": "object",
                        "properties": {"child": {"$ref": "#/$defs/node"}},
                    }
                },
            },
            "recursive",
        ),
        (
            {
                "type": "object",
                "properties": {"value": {"$ref": "#/$defs/a"}},
                "$defs": {
                    "a": {
                        "type": "object",
                        "properties": {"b": {"$ref": "#/$defs/b"}},
                    },
                    "b": {
                        "type": "object",
                        "properties": {"a": {"$ref": "#/$defs/a"}},
                    },
                },
            },
            "recursive",
        ),
        (
            {
                "type": "object",
                "properties": {"value": {"$ref": "#/$defs/missing"}},
                "$defs": {"other": {"type": "string"}},
            },
            "unresolved",
        ),
        (
            {
                "type": "object",
                "properties": {"value": {"$ref": "https://example.com/schema.json"}},
            },
            "local",
        ),
        (
            {
                "type": "object",
                "properties": {"value": {"$ref": "#/properties/other"}},
                "required": ["value"],
            },
            "local",
        ),
    ],
)
def test_rejects_recursive_remote_and_unresolved_refs(schema: object, fragment: str) -> None:
    with pytest.raises(OutputSchemaError) as exc_info:
        validate_output_schema(schema)

    assert fragment in str(exc_info.value)


@pytest.mark.parametrize(
    "pattern",
    ["(?=a)b", "(?!a)b", "(?<=a)b", "(?<!a)b", r"(a)\1", r"(?P<x>a)(?P=x)"],
)
def test_rejects_unsafe_regex_patterns(pattern: str) -> None:
    schema = {
        "type": "object",
        "properties": {"value": {"type": "string", "pattern": pattern}},
    }

    with pytest.raises(OutputSchemaError) as exc_info:
        validate_output_schema(schema)

    assert "pattern" in str(exc_info.value).lower()


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "required": "summary"},
        {"type": "object", "properties": []},
        {"type": "object", "properties": {"x": {"type": "unknown"}}},
        {"type": "object", "properties": {"x": {"type": "string", "pattern": "("}}},
        {
            "type": "object",
            "properties": {"x": {"type": "string", "minLength": "long"}},
        },
    ],
)
def test_rejects_schemas_failing_draft_2020_12_meta_validation(schema: object) -> None:
    with pytest.raises(OutputSchemaError):
        validate_output_schema(schema)


def test_validation_does_not_mutate_the_schema() -> None:
    schema = deepcopy(NOTES_OUTPUT_SCHEMA)

    validate_output_schema(schema)

    assert schema == NOTES_OUTPUT_SCHEMA
