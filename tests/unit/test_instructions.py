"""Pure domain tests: deterministic instruction composition, prompt variables and snapshots."""

from typing import cast

import pytest

from agent_runtime.domain.agent_config import (
    AgentId,
    ModelConfig,
    ProfileSnapshot,
    PromptSnapshot,
    SkillSnapshot,
    profile_data_id,
    profile_snapshot_from_json,
    profile_snapshot_to_json,
    sha256_text,
)
from agent_runtime.domain.instructions import (
    PromptVariableError,
    compose_instructions,
    render_prompt_template,
)
from agent_runtime.domain.json import JsonValue
from agent_runtime.domain.output_schema import output_schema_sha256

_SCHEMA_V1: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"summary": {"type": "string"}},
    "required": ["summary"],
}
_SCHEMA_V2: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
}


def test_render_prompt_template_substitutes_overrides_and_defaults() -> None:
    rendered = render_prompt_template(
        "Use {{dir}} and {{format}} for {{audience}}.",
        variables={"dir": "/data"},
        defaults={"dir": "/ignored", "format": "markdown", "audience": "operators"},
    )

    assert rendered == "Use /data and markdown for operators."


def test_render_prompt_template_is_deterministic_and_leaves_plain_text_untouched() -> None:
    template = "Static instructions with {{ name }}."
    first = render_prompt_template(template, variables={"name": "agent"})
    second = render_prompt_template(template, variables={"name": "agent"})

    assert first == second == "Static instructions with agent."
    assert render_prompt_template("No variables here.", variables={}) == "No variables here."


def test_render_prompt_template_rejects_variable_without_value_or_default() -> None:
    with pytest.raises(PromptVariableError, match="missing"):
        render_prompt_template("Hello {{missing}}", variables={}, defaults={})

    with pytest.raises(PromptVariableError, match="empty"):
        render_prompt_template("Hello {{empty}}", variables={}, defaults={"empty": ""})


def test_compose_instructions_orders_prompt_then_skills_and_normalizes_edges() -> None:
    composed = compose_instructions(
        "  Base prompt.  ",
        ["\nSkill one.\n", "Skill two.  "],
    )

    assert composed == "Base prompt.\n\nSkill one.\n\nSkill two."


def test_compose_instructions_is_order_sensitive_and_handles_no_skills() -> None:
    first = compose_instructions("Base.", ["A", "B"])
    second = compose_instructions("Base.", ["B", "A"])

    assert first == "Base.\n\nA\n\nB"
    assert second == "Base.\n\nB\n\nA"
    assert first != second
    assert compose_instructions("Only base.", []) == "Only base."


def _snapshot(
    *,
    prompt_sha: str = "prompt-hash",
    skill_sha: str = "skill-hash",
    output_schema: dict[str, JsonValue] | None = None,
) -> ProfileSnapshot:
    schema = output_schema if output_schema is not None else _SCHEMA_V1
    return ProfileSnapshot(
        agent_id=AgentId("default"),
        data_id=profile_data_id(AgentId("default")),
        md5="profile-md5",
        sha256=sha256_text("profile-content"),
        prompt=PromptSnapshot(
            key="base-prompt",
            version="1.0.0",
            label="latest",
            md5="prompt-md5",
            sha256=prompt_sha,
        ),
        skills=(
            SkillSnapshot(
                name="first-skill",
                version="1.0.0",
                label="latest",
                md5="skill-md5",
                sha256=skill_sha,
            ),
        ),
        instructions="Base prompt.\n\nSkill one.",
        output_schema=schema,
        output_schema_sha256=output_schema_sha256(schema),
        model=ModelConfig(name="deepseek-flash"),
    )


def test_profile_snapshot_digest_is_stable_and_changes_with_any_part() -> None:
    base = _snapshot()
    same = _snapshot()

    assert base.digest == same.digest
    assert len(base.digest) == 64
    assert base.digest != _snapshot(prompt_sha="other-prompt").digest
    assert base.digest != _snapshot(skill_sha="other-skill").digest
    assert base.digest != _snapshot(output_schema=_SCHEMA_V2).digest


def test_profile_snapshot_digest_changes_when_instructions_change() -> None:
    base = _snapshot()
    changed = ProfileSnapshot(
        agent_id=base.agent_id,
        data_id=base.data_id,
        md5=base.md5,
        sha256=base.sha256,
        prompt=base.prompt,
        skills=base.skills,
        instructions="Different instructions.",
        output_schema=base.output_schema,
        output_schema_sha256=base.output_schema_sha256,
        model=base.model,
        mcp_servers=base.mcp_servers,
        tools=base.tools,
        required_servers=base.required_servers,
        tool_decisions=base.tool_decisions,
    )

    assert base.digest != changed.digest


def test_profile_snapshot_json_roundtrip_keeps_versions_hashes_and_instructions() -> None:
    snapshot = _snapshot()

    payload = profile_snapshot_to_json(snapshot)
    restored = profile_snapshot_from_json(payload)

    assert restored == snapshot
    assert payload["hash"] == snapshot.digest
    assert payload["output_schema"] == _SCHEMA_V1
    assert payload["output_schema_sha256"] == output_schema_sha256(_SCHEMA_V1)
    prompt = payload["prompt"]
    assert isinstance(prompt, dict)
    assert prompt["version"] == "1.0.0"
    assert prompt["sha256"] == "prompt-hash"


def test_profile_snapshot_copies_output_schema_from_caller_mutation() -> None:
    schema: dict[str, JsonValue] = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
    }
    snapshot = _snapshot(output_schema=schema)

    schema["required"] = ["answer"]
    properties = cast(dict[str, JsonValue], schema["properties"])
    answer = cast(dict[str, JsonValue], properties["answer"])
    answer["type"] = "number"

    assert snapshot.output_schema == {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
    }


def test_profile_snapshot_from_json_requires_output_schema_fields() -> None:
    payload = profile_snapshot_to_json(_snapshot())

    without_schema = {key: value for key, value in payload.items() if key != "output_schema"}
    with pytest.raises(ValueError, match="output_schema"):
        profile_snapshot_from_json(without_schema)

    without_hash = {key: value for key, value in payload.items() if key != "output_schema_sha256"}
    with pytest.raises(ValueError, match="output_schema_sha256"):
        profile_snapshot_from_json(without_hash)
