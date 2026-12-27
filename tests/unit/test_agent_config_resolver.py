"""Application behavior: resolving Agent Profile, Prompt and Skills into a Run snapshot."""

import json

import pytest
from tests.support.fakes import FakeConfigSource, make_test_config_source
from tests.support.fixtures import (
    TEST_AGENT_ID,
    TEST_COMPOSED_INSTRUCTIONS,
    TEST_OUTPUT_SCHEMA,
    TEST_PROFILE_MD5,
    TEST_PROFILE_YAML,
    TEST_PROMPT_KEY,
    TEST_PROMPT_MD5,
    TEST_PROMPT_TEMPLATE,
    TEST_PROMPT_VARIABLES,
    TEST_PROMPT_VERSION,
    TEST_RENDERED_PROMPT,
    TEST_SKILL_A_CONTENT,
    TEST_SKILL_A_NAME,
    TEST_SKILL_B_CONTENT,
    TEST_SKILL_B_NAME,
    TEST_SKILL_VERSION,
    build_profile_yaml,
)

from agent_runtime.application.agent_config import AgentConfigResolver
from agent_runtime.application.errors import AgentConfigurationError
from agent_runtime.application.ports import ConfigDocument, PromptDocument, SkillDocument
from agent_runtime.domain.agent_config import (
    AgentId,
    profile_snapshot_audit_summary,
    profile_snapshot_from_json,
    profile_snapshot_to_json,
    sha256_text,
)
from agent_runtime.domain.output_schema import output_schema_sha256


async def test_resolve_builds_deterministic_snapshot_with_versions_hashes_and_instructions() -> (
    None
):
    source = make_test_config_source()
    resolver = AgentConfigResolver(source)

    snapshot = await resolver.resolve(TEST_AGENT_ID)
    again = await resolver.resolve(TEST_AGENT_ID)

    assert snapshot == again
    assert snapshot.agent_id == TEST_AGENT_ID
    assert snapshot.data_id == "agent.profile.default"
    assert snapshot.md5 == TEST_PROFILE_MD5
    assert snapshot.sha256 == sha256_text(TEST_PROFILE_YAML)
    assert snapshot.prompt.key == TEST_PROMPT_KEY
    assert snapshot.prompt.version == TEST_PROMPT_VERSION
    assert snapshot.prompt.label == "latest"
    assert snapshot.prompt.md5 == TEST_PROMPT_MD5
    assert snapshot.prompt.sha256 == sha256_text(TEST_PROMPT_TEMPLATE)
    assert [(skill.name, skill.version, skill.label) for skill in snapshot.skills] == [
        (TEST_SKILL_A_NAME, TEST_SKILL_VERSION, "latest"),
        (TEST_SKILL_B_NAME, TEST_SKILL_VERSION, "latest"),
    ]
    assert snapshot.skills[0].sha256 == sha256_text(TEST_SKILL_A_CONTENT)
    assert snapshot.skills[1].sha256 == sha256_text(TEST_SKILL_B_CONTENT)
    assert snapshot.instructions == TEST_COMPOSED_INSTRUCTIONS
    assert TEST_RENDERED_PROMPT in snapshot.instructions
    assert snapshot.output_schema == TEST_OUTPUT_SCHEMA
    assert snapshot.output_schema_sha256 == output_schema_sha256(TEST_OUTPUT_SCHEMA)

    payload = profile_snapshot_to_json(snapshot)
    assert payload["output_schema"] == TEST_OUTPUT_SCHEMA
    assert payload["output_schema_sha256"] == snapshot.output_schema_sha256
    summary = profile_snapshot_audit_summary(snapshot)
    assert summary["output_schema_sha256"] == snapshot.output_schema_sha256
    assert "properties" not in json.dumps(summary)
    assert snapshot.digest == again.digest
    assert profile_snapshot_from_json(payload) == snapshot


async def test_resolve_selects_prompt_version_and_profile_variable_override() -> None:
    source = make_test_config_source()
    source.configs["agent.profile.default"] = ConfigDocument(
        data_id="agent.profile.default",
        group="DEFAULT_GROUP",
        namespace="public",
        content=build_profile_yaml(
            agent_id="default",
            name="Versioned agent",
            prompt={
                "key": "unit-prompt",
                "version": "2.0.0",
                "variables": {"audience": "developers"},
            },
            skills=[{"name": "unit-skill-a", "version": "1.0.0"}],
            output_schema=TEST_OUTPUT_SCHEMA,
        ),
        md5="profile-v2",
        config_type="yaml",
    )
    source.add_prompt(
        PromptDocument(
            key="unit-prompt",
            version="2.0.0",
            template="UNIT_PROMPT_V2 {{audience}} from {{notes_dir}}",
            md5="md5-prompt-v2",
            variables=TEST_PROMPT_VARIABLES,
        ),
        label="latest",
    )

    snapshot = await AgentConfigResolver(source).resolve(AgentId("default"))

    assert snapshot.prompt.version == "2.0.0"
    assert snapshot.prompt.label is None
    assert snapshot.instructions == (
        "UNIT_PROMPT_V2 developers from /data\n\n" + TEST_SKILL_A_CONTENT
    )


async def test_resolve_reports_missing_profile_without_fallback() -> None:
    with pytest.raises(AgentConfigurationError) as exc_info:
        await AgentConfigResolver(FakeConfigSource()).resolve(AgentId("missing-agent"))

    error = exc_info.value
    assert error.code == "agent_profile_not_found"
    assert "agent.profile.missing-agent" in error.message


async def test_resolve_reports_invalid_profile() -> None:
    source = make_test_config_source()
    source.configs["agent.profile.default"] = ConfigDocument(
        data_id="agent.profile.default",
        group="DEFAULT_GROUP",
        namespace="public",
        content="id: default\nprompt: [\n",
        md5="bad",
        config_type="yaml",
    )

    with pytest.raises(AgentConfigurationError) as exc_info:
        await AgentConfigResolver(source).resolve(TEST_AGENT_ID)

    assert exc_info.value.code == "agent_profile_invalid"
    assert "agent.profile.default" in exc_info.value.message


async def test_resolve_reports_missing_prompt_reference() -> None:
    source = make_test_config_source()
    source.add_prompt(
        PromptDocument(key=TEST_PROMPT_KEY, version=TEST_PROMPT_VERSION, template="x"),
        label="latest",
    )
    source.prompts.clear()
    source.prompt_labels.clear()

    with pytest.raises(AgentConfigurationError) as exc_info:
        await AgentConfigResolver(source).resolve(TEST_AGENT_ID)

    error = exc_info.value
    assert error.code == "prompt_not_found"
    assert TEST_PROMPT_KEY in error.message
    assert "label 'latest'" in error.message


async def test_resolve_reports_missing_skill_reference() -> None:
    source = make_test_config_source()
    del source.skills[(TEST_SKILL_B_NAME, TEST_SKILL_VERSION)]

    with pytest.raises(AgentConfigurationError) as exc_info:
        await AgentConfigResolver(source).resolve(TEST_AGENT_ID)

    error = exc_info.value
    assert error.code == "skill_not_found"
    assert TEST_SKILL_B_NAME in error.message


async def test_resolve_reports_missing_prompt_variable() -> None:
    source = make_test_config_source()
    source.add_prompt(
        PromptDocument(
            key=TEST_PROMPT_KEY,
            version=TEST_PROMPT_VERSION,
            template="Hello {{unknown_variable}}",
        ),
        label="latest",
    )

    with pytest.raises(AgentConfigurationError) as exc_info:
        await AgentConfigResolver(source).resolve(TEST_AGENT_ID)

    error = exc_info.value
    assert error.code == "prompt_variable_missing"
    assert "unknown_variable" in error.message


async def test_resolve_reports_empty_or_unversioned_skill() -> None:
    source = make_test_config_source()
    source.add_skill(
        SkillDocument(name=TEST_SKILL_A_NAME, content="  ", version=TEST_SKILL_VERSION),
        label="latest",
    )

    with pytest.raises(AgentConfigurationError) as exc_info:
        await AgentConfigResolver(source).resolve(TEST_AGENT_ID)

    assert exc_info.value.code == "skill_invalid"

    source = make_test_config_source()
    source.skills[(TEST_SKILL_A_NAME, TEST_SKILL_VERSION)] = SkillDocument(
        name=TEST_SKILL_A_NAME, content="skill body", version=None
    )

    with pytest.raises(AgentConfigurationError) as exc_info_unversioned:
        await AgentConfigResolver(source).resolve(TEST_AGENT_ID)

    assert exc_info_unversioned.value.code == "skill_invalid"


async def test_resolve_maps_invalid_output_schema_to_output_schema_invalid() -> None:
    source = make_test_config_source()
    source.configs["agent.profile.default"] = ConfigDocument(
        data_id="agent.profile.default",
        group="DEFAULT_GROUP",
        namespace="public",
        content=build_profile_yaml(
            agent_id="default",
            prompt={"key": "unit-prompt", "label": "latest"},
            output_schema={
                "type": "object",
                "properties": {"x": {"$ref": "#/$defs/loop"}},
                "$defs": {
                    "loop": {"type": "object", "properties": {"x": {"$ref": "#/$defs/loop"}}}
                },
            },
        ),
        md5="bad-schema",
        config_type="yaml",
    )

    with pytest.raises(AgentConfigurationError) as exc_info:
        await AgentConfigResolver(source).resolve(TEST_AGENT_ID)

    error = exc_info.value
    assert error.code == "output_schema_invalid"
    assert "agent.profile.default" in error.message
    assert "recursive" in error.message
