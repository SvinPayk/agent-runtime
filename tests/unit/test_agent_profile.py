"""Behavior of Agent Profile config parsing and validation errors."""

from collections.abc import Mapping

import pytest
from tests.support.fixtures import (
    NOTES_OUTPUT_SCHEMA,
    TEST_DEFAULT_MODEL,
    TEST_REGISTRY,
    build_profile_yaml,
)

from agent_runtime.application.agent_config import parse_agent_profile
from agent_runtime.application.errors import AgentConfigurationError
from agent_runtime.domain.agent_config import (
    AgentId,
    InvalidAgentIdError,
    parse_agent_id,
    profile_data_id,
)

_DEFAULT_OUTPUT_SCHEMA = """\
output_schema:
  type: object
  properties:
    summary:
      type: string
  required:
    - summary
  additionalProperties: false
"""


def _profile_yaml(
    *,
    agent_id: str = "default",
    prompt_block: str = "  key: notes-base\n  label: latest\n",
    skills_block: str = "  - name: notes-reading\n    label: latest\n",
    output_schema_block: str = _DEFAULT_OUTPUT_SCHEMA,
) -> str:
    return (
        f"id: {agent_id}\nname: Notes assistant\nprompt:\n{prompt_block}"
        f"skills:\n{skills_block}{output_schema_block}"
    )


def _profile_with_schema(output_schema: Mapping[str, object]) -> str:
    return build_profile_yaml(
        agent_id="default",
        name="Notes assistant",
        prompt={"key": "notes-base", "label": "latest"},
        skills=[{"name": "notes-reading", "label": "latest"}],
        output_schema=output_schema,
    )


def test_parse_agent_id_accepts_predictable_lowercase_ids_and_builds_data_id() -> None:
    agent_id = parse_agent_id("notes-agent_2")

    assert agent_id == "notes-agent_2"
    assert profile_data_id(agent_id) == "agent.profile.notes-agent_2"


@pytest.mark.parametrize(
    "value",
    ["", "Upper", "has space", "has/slash", "-leading", "a" * 65, "dot.id"],
)
def test_parse_agent_id_rejects_unpredictable_ids(value: str) -> None:
    with pytest.raises(InvalidAgentIdError):
        parse_agent_id(value)


def test_parse_agent_profile_builds_typed_profile_with_ordered_skills_and_variables() -> None:
    content = _profile_yaml(
        prompt_block=(
            "  key: notes-base\n"
            "  version: '1.2.3'\n"
            "  variables:\n"
            "    topic: books\n"
            "    notes_dir: /data\n"
        ),
        skills_block=(
            "  - name: first-skill\n"
            "    version: '1.0.0'\n"
            "  - name: second-skill\n"
            "    label: latest\n"
        ),
    )

    profile = parse_agent_profile(
        content,
        requested_agent_id=AgentId("default"),
        data_id="agent.profile.default",
        registry=TEST_REGISTRY,
        default_model=TEST_DEFAULT_MODEL,
    )

    assert profile.id == "default"
    assert profile.name == "Notes assistant"
    assert profile.prompt.key == "notes-base"
    assert profile.prompt.version == "1.2.3"
    assert profile.prompt.label is None
    assert profile.prompt.variables == (("notes_dir", "/data"), ("topic", "books"))
    assert [(skill.name, skill.version, skill.label) for skill in profile.skills] == [
        ("first-skill", "1.0.0", None),
        ("second-skill", None, "latest"),
    ]
    assert profile.output_schema == {
        "type": "object",
        "properties": {"summary": {"type": "string"}},
        "required": ["summary"],
        "additionalProperties": False,
    }


def test_parse_agent_profile_keeps_validated_output_schema() -> None:
    profile = parse_agent_profile(
        _profile_with_schema(NOTES_OUTPUT_SCHEMA),
        requested_agent_id=AgentId("default"),
        data_id="agent.profile.default",
        registry=TEST_REGISTRY,
        default_model=TEST_DEFAULT_MODEL,
    )

    assert profile.output_schema == NOTES_OUTPUT_SCHEMA


def test_parse_agent_profile_allows_empty_skills_and_defaults_name_to_id() -> None:
    content = "id: default\nprompt:\n  key: notes-base\nskills: []\n" + _DEFAULT_OUTPUT_SCHEMA

    profile = parse_agent_profile(
        content,
        requested_agent_id=AgentId("default"),
        data_id="agent.profile.default",
        registry=TEST_REGISTRY,
        default_model=TEST_DEFAULT_MODEL,
    )

    assert profile.name == "default"
    assert profile.skills == ()


@pytest.mark.parametrize(
    ("content", "expected_fragment"),
    [
        ("not: [valid", "YAML"),
        (
            "id: other\nname: x\nprompt:\n  key: notes-base\nskills: []\n" + _DEFAULT_OUTPUT_SCHEMA,
            "does not match",
        ),
        ("id: default\nname: x\nskills: []\n" + _DEFAULT_OUTPUT_SCHEMA, "prompt"),
        (
            "id: default\nname: x\nprompt:\n  key: '  '\nskills: []\n" + _DEFAULT_OUTPUT_SCHEMA,
            "prompt.key",
        ),
        (
            "id: default\nname: x\nprompt:\n  key: notes-base\n  version: '1'\n  label: latest\n"
            "skills: []\n" + _DEFAULT_OUTPUT_SCHEMA,
            "version",
        ),
        (
            "id: default\nname: x\nprompt:\n  key: notes-base\n"
            "skills:\n  - name: skill-a\n    version: '1'\n    label: latest\n"
            + _DEFAULT_OUTPUT_SCHEMA,
            "version",
        ),
        (
            "id: default\nname: x\nprompt:\n  key: notes-base\n  api_key: secret\nskills: []\n"
            + _DEFAULT_OUTPUT_SCHEMA,
            "api_key",
        ),
        (
            "id: default\nname: x\nprompt:\n  key: notes-base\nskills: 'oops'\n"
            + _DEFAULT_OUTPUT_SCHEMA,
            "skills",
        ),
        ("- just\n- a\n- list\n", "mapping"),
        (
            "id: default\nname: x\nprompt:\n  key: notes-base\nskills: []\n",
            "output_schema",
        ),
        (
            "id: default\nname: x\nprompt:\n  key: notes-base\nskills: []\noutput_schema: [1, 2]\n",
            "output_schema",
        ),
    ],
)
def test_parse_agent_profile_rejects_invalid_format_with_structured_error(
    content: str, expected_fragment: str
) -> None:
    with pytest.raises(AgentConfigurationError) as exc_info:
        parse_agent_profile(
            content,
            requested_agent_id=AgentId("default"),
            data_id="agent.profile.default",
            registry=TEST_REGISTRY,
            default_model=TEST_DEFAULT_MODEL,
        )

    error = exc_info.value
    assert error.code == "agent_profile_invalid"
    assert "agent.profile.default" in error.message
    assert expected_fragment in error.message


@pytest.mark.parametrize(
    ("output_schema", "expected_fragment"),
    [
        ({"type": "string"}, "object"),
        (
            {
                "type": "object",
                "properties": {"x": {"$ref": "#/$defs/node"}},
                "$defs": {
                    "node": {
                        "type": "object",
                        "properties": {"x": {"$ref": "#/$defs/node"}},
                    }
                },
            },
            "recursive",
        ),
        (
            {"type": "object", "properties": {"x": {"oneOf": [{"type": "string"}]}}},
            "oneOf",
        ),
        (
            {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "type": "object",
            },
            "draft 2020-12",
        ),
        (
            {"type": "object", "properties": {"x": {"type": ["string", "null"]}}},
            "type",
        ),
    ],
)
def test_parse_agent_profile_maps_output_schema_errors_to_output_schema_invalid(
    output_schema: dict[str, object], expected_fragment: str
) -> None:
    with pytest.raises(AgentConfigurationError) as exc_info:
        parse_agent_profile(
            _profile_with_schema(output_schema),
            requested_agent_id=AgentId("default"),
            data_id="agent.profile.default",
            registry=TEST_REGISTRY,
            default_model=TEST_DEFAULT_MODEL,
        )

    error = exc_info.value
    assert error.code == "output_schema_invalid"
    assert "agent.profile.default" in error.message
    assert expected_fragment in error.message
