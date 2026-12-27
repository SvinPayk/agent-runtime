"""Pure JSON Schema (draft 2020-12) linting and canonical hashing for output_schema."""

import hashlib
import json
import re
from collections.abc import Mapping
from typing import cast

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from agent_runtime.domain.json import JsonValue, to_json_object

SUPPORTED_SCHEMA_URI = "https://json-schema.org/draft/2020-12/schema"
_ALLOWED_SCHEMA_URIS = frozenset(
    {
        SUPPORTED_SCHEMA_URI,
        f"{SUPPORTED_SCHEMA_URI}#",
        "http://json-schema.org/draft/2020-12/schema",
        "http://json-schema.org/draft/2020-12/schema#",
    }
)
_ALLOWED_TYPES = frozenset({"object", "array", "string", "integer", "number", "boolean", "null"})
_ALLOWED_KEYWORDS = frozenset(
    {
        "$schema",
        "$comment",
        "$defs",
        "$ref",
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "minItems",
        "maxItems",
        "uniqueItems",
        "minProperties",
        "maxProperties",
        "enum",
        "const",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "pattern",
        "title",
        "description",
        "default",
        "examples",
    }
)
_LEGACY_KEYWORDS = {
    "definitions": "legacy JSON Schema construct 'definitions' is not supported; use '$defs'",
    "dependencies": "legacy JSON Schema construct 'dependencies' is not supported",
    "additionalItems": "legacy JSON Schema construct 'additionalItems' is not supported",
}
_UNSAFE_PATTERN_FRAGMENTS = (
    "(?=",
    "(?!",
    "(?<=",
    "(?<!",
    "(?>",
    "(?P=",
    "(?(",
    "(?#",
)
_BACKREFERENCE_PATTERN = re.compile(r"\\[1-9]")


class OutputSchemaError(ValueError):
    """Raised when an Agent Profile output_schema is malformed or uses unsupported constructs."""


def output_schema_sha256(schema: Mapping[str, object]) -> str:
    """Return the SHA-256 of the canonical JSON (sorted keys, compact, UTF-8) of a schema."""
    canonical = json.dumps(
        dict(schema),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_output_schema(value: object) -> dict[str, JsonValue]:
    """Validate and lint an Agent Profile output_schema; return its JSON-normalized form."""
    try:
        root = to_json_object(value)
    except ValueError as exc:
        raise OutputSchemaError(f"output_schema must be a JSON object: {exc}") from exc

    declared_dialect = root.get("$schema")
    if declared_dialect is not None and declared_dialect not in _ALLOWED_SCHEMA_URIS:
        raise OutputSchemaError(
            "output_schema.$schema: only JSON Schema draft 2020-12 is supported "
            f"({SUPPORTED_SCHEMA_URI})"
        )
    if root.get("type") != "object":
        raise OutputSchemaError("output_schema root must declare type 'object'")
    try:
        Draft202012Validator.check_schema(root)
    except SchemaError as exc:
        location = "/".join(str(part) for part in exc.absolute_path)
        where = f" at {location}" if location else ""
        raise OutputSchemaError(
            f"output_schema is not a valid JSON Schema draft 2020-12{where}: {exc.message}"
        ) from exc

    _SchemaLinter(root).lint()
    return root


def _defs_mapping(value: JsonValue, *, path: str) -> dict[str, JsonValue]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise OutputSchemaError(f"{path} must be a JSON object mapping names to schemas")
    mapping = cast(dict[str, JsonValue], value)
    for name in mapping:
        if not name:
            raise OutputSchemaError(f"{path} must not contain an empty definition name")
    return mapping


def _unsupported_keyword_error(key: str, *, field: str, path: str) -> OutputSchemaError:
    if key in _LEGACY_KEYWORDS:
        return OutputSchemaError(f"{field}: {_LEGACY_KEYWORDS[key]}")
    return OutputSchemaError(f"unsupported JSON Schema keyword '{key}' at {path}")


class _SchemaLinter:
    """Walks a schema, rejecting unsupported keywords and collecting local $ref edges."""

    def __init__(self, root: Mapping[str, JsonValue]) -> None:
        self._root = root
        self._defs = _defs_mapping(root.get("$defs"), path="output_schema.$defs")
        self._edges: dict[str, set[str]] = {name: set() for name in self._defs}

    def lint(self) -> None:
        for name, definition in self._defs.items():
            if not isinstance(definition, dict):
                raise OutputSchemaError(f"output_schema.$defs.{name} must be a JSON object schema")
            self.lint_node(
                cast(dict[str, JsonValue], definition),
                path=f"output_schema.$defs.{name}",
                current_def=name,
            )
        for key, item in self._root.items():
            if key == "$defs":
                continue
            self.lint_keyword(
                key,
                item,
                path="output_schema",
                current_def=None,
                is_root=True,
            )
        _reject_recursive_refs(self._edges)

    def lint_node(
        self,
        schema: Mapping[str, JsonValue],
        *,
        path: str,
        current_def: str | None,
    ) -> None:
        if "$schema" in schema:
            raise OutputSchemaError(f"{path}.$schema is only allowed at the schema root")
        for key, item in schema.items():
            self.lint_keyword(
                key,
                item,
                path=path,
                current_def=current_def,
                is_root=False,
            )

    def lint_keyword(
        self,
        key: str,
        item: JsonValue,
        *,
        path: str,
        current_def: str | None,
        is_root: bool,
    ) -> None:
        field = f"{path}.{key}"
        if key not in _ALLOWED_KEYWORDS:
            raise _unsupported_keyword_error(key, field=field, path=path)

        if key == "$schema":
            return
        if key == "$defs":
            if not is_root:
                raise OutputSchemaError(f"{field}: $defs is only supported at the schema root")
            return
        if key == "$ref":
            self._lint_ref(item, field=field, current_def=current_def)
            return
        if key == "type":
            self._lint_type(item, field=field)
            return
        if key == "properties":
            self._lint_properties(item, field=field, current_def=current_def)
            return
        if key == "additionalProperties":
            self._lint_additional_properties(item, field=field, current_def=current_def)
            return
        if key == "items":
            self._lint_items(item, field=field, current_def=current_def)
            return
        if key == "required":
            self._lint_required(item, field=field)
            return
        if key == "pattern":
            self._lint_pattern(item, field=field)
            return
        # Remaining allowed keywords are validated for shape by draft 2020-12 meta-validation
        # (enum/const/default/examples/annotations and numeric/array/object bounds).

    def _lint_ref(self, item: JsonValue, *, field: str, current_def: str | None) -> None:
        target = _ref_target(item, field=field)
        if target not in self._defs:
            raise OutputSchemaError(f"{field}: unresolved $ref '{item}'")
        if current_def is not None:
            self._edges.setdefault(current_def, set()).add(target)

    @staticmethod
    def _lint_type(item: JsonValue, *, field: str) -> None:
        if isinstance(item, list):
            raise OutputSchemaError(
                f"{field} must be a single JSON Schema type string (type lists are not supported)"
            )
        if not isinstance(item, str) or item not in _ALLOWED_TYPES:
            raise OutputSchemaError(f"{field} must be one of {', '.join(sorted(_ALLOWED_TYPES))}")

    def _lint_properties(self, item: JsonValue, *, field: str, current_def: str | None) -> None:
        if not isinstance(item, dict):
            raise OutputSchemaError(f"{field} must be a JSON object of property schemas")
        properties = cast(dict[str, JsonValue], item)
        for name, child in properties.items():
            if not isinstance(child, dict):
                raise OutputSchemaError(f"{field}.{name} must be a JSON object schema")
            self.lint_node(
                cast(dict[str, JsonValue], child),
                path=f"{field}.{name}",
                current_def=current_def,
            )

    def _lint_additional_properties(
        self, item: JsonValue, *, field: str, current_def: str | None
    ) -> None:
        if isinstance(item, bool):
            return
        if not isinstance(item, dict):
            raise OutputSchemaError(f"{field} must be a boolean or a JSON object schema")
        self.lint_node(
            cast(dict[str, JsonValue], item),
            path=field,
            current_def=current_def,
        )

    def _lint_items(self, item: JsonValue, *, field: str, current_def: str | None) -> None:
        if isinstance(item, list):
            raise OutputSchemaError(
                f"{field} must be a single schema object "
                "(tuple items/prefixItems are not supported)"
            )
        if not isinstance(item, dict):
            raise OutputSchemaError(f"{field} must be a JSON object schema")
        self.lint_node(
            cast(dict[str, JsonValue], item),
            path=field,
            current_def=current_def,
        )

    @staticmethod
    def _lint_required(item: JsonValue, *, field: str) -> None:
        if not isinstance(item, list):
            raise OutputSchemaError(f"{field} must be an array of property names")

    @staticmethod
    def _lint_pattern(item: JsonValue, *, field: str) -> None:
        if not isinstance(item, str):
            raise OutputSchemaError(f"{field} must be a string regular expression")
        _validate_safe_pattern(item, field=field)


def _ref_target(item: JsonValue, *, field: str) -> str:
    if not isinstance(item, str):
        raise OutputSchemaError(f"{field} must be a string")
    prefix = "#/$defs/"
    if not item.startswith(prefix):
        raise OutputSchemaError(f"{field} must be a local '#/$defs/<name>' reference, got {item!r}")
    name = item[len(prefix) :]
    if not name or "/" in name:
        raise OutputSchemaError(f"{field} must be a local '#/$defs/<name>' reference, got {item!r}")
    return name


def _validate_safe_pattern(pattern: str, *, field: str) -> None:
    if any(fragment in pattern for fragment in _UNSAFE_PATTERN_FRAGMENTS) or (
        _BACKREFERENCE_PATTERN.search(pattern) is not None
    ):
        raise OutputSchemaError(
            f"{field} uses an unsafe regular expression construct "
            "(lookarounds and backreferences are not supported)"
        )
    try:
        re.compile(pattern)
    except re.error as exc:
        raise OutputSchemaError(f"{field} is not a valid regular expression: {exc}") from exc


def _reject_recursive_refs(edges: Mapping[str, set[str]]) -> None:
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(name: str) -> None:
        state[name] = 1
        stack.append(name)
        for target in sorted(edges.get(name, ())):
            if state.get(target) == 1:
                cycle = " -> ".join([*stack[stack.index(target) :], target])
                raise OutputSchemaError(f"recursive $ref is not supported: {cycle}")
            if state.get(target, 0) == 0:
                visit(target)
        stack.pop()
        state[name] = 2

    for name in sorted(edges):
        if state.get(name, 0) == 0:
            visit(name)
