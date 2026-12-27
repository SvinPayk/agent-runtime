"""Behavior of Agent Profile config parsing and validation errors."""

import pytest

from agent_runtime.application.agent_config import parse_agent_profile
from agent_runtime.application.errors import AgentConfigurationError
from agent_runtime.domain.agent_config import (
    AgentId,
    InvalidAgentIdError,
    parse_agent_id,
    profile_data_id,
)


def _profile_yaml(
    *,
    agent_id: str = "default",
    prompt_block: str = "  key: notes-base\n  label: latest\n",
    skills_block: str = "  - name: notes-reading\n    label: latest\n",
) -> str:
    return f"id: {agent_id}\nname: Notes assistant\nprompt:\n{prompt_block}skills:\n{skills_block}"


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
        content, requested_agent_id=AgentId("default"), data_id="agent.profile.default"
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


def test_parse_agent_profile_allows_empty_skills_and_defaults_name_to_id() -> None:
    content = "id: default\nprompt:\n  key: notes-base\nskills: []\n"

    profile = parse_agent_profile(
        content, requested_agent_id=AgentId("default"), data_id="agent.profile.default"
    )

    assert profile.name == "default"
    assert profile.skills == ()


@pytest.mark.parametrize(
    ("content", "expected_fragment"),
    [
        ("not: [valid", "YAML"),
        ("id: other\nname: x\nprompt:\n  key: notes-base\nskills: []\n", "does not match"),
        ("id: default\nname: x\nskills: []\n", "prompt"),
        ("id: default\nname: x\nprompt:\n  key: '  '\nskills: []\n", "prompt.key"),
        (
            "id: default\nname: x\nprompt:\n  key: notes-base\n  version: '1'\n  label: latest\n"
            "skills: []\n",
            "version",
        ),
        (
            "id: default\nname: x\nprompt:\n  key: notes-base\n"
            "skills:\n  - name: skill-a\n    version: '1'\n    label: latest\n",
            "version",
        ),
        (
            "id: default\nname: x\nprompt:\n  key: notes-base\n  api_key: secret\nskills: []\n",
            "api_key",
        ),
        ("id: default\nname: x\nprompt:\n  key: notes-base\nskills: 'oops'\n", "skills"),
        ("- just\n- a\n- list\n", "mapping"),
    ],
)
def test_parse_agent_profile_rejects_invalid_format_with_structured_error(
    content: str, expected_fragment: str
) -> None:
    with pytest.raises(AgentConfigurationError) as exc_info:
        parse_agent_profile(
            content, requested_agent_id=AgentId("default"), data_id="agent.profile.default"
        )

    error = exc_info.value
    assert error.code == "agent_profile_invalid"
    assert "agent.profile.default" in error.message
    assert expected_fragment in error.message
