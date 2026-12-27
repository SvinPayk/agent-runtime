"""Pure domain tests: deterministic instruction composition, prompt variables and snapshots."""

import pytest

from agent_runtime.domain.agent_config import (
    AgentId,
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


def _snapshot(*, prompt_sha: str = "prompt-hash", skill_sha: str = "skill-hash") -> ProfileSnapshot:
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
    )


def test_profile_snapshot_digest_is_stable_and_changes_with_any_part() -> None:
    base = _snapshot()
    same = _snapshot()

    assert base.digest == same.digest
    assert len(base.digest) == 64
    assert base.digest != _snapshot(prompt_sha="other-prompt").digest
    assert base.digest != _snapshot(skill_sha="other-skill").digest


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
    )

    assert base.digest != changed.digest


def test_profile_snapshot_json_roundtrip_keeps_versions_hashes_and_instructions() -> None:
    snapshot = _snapshot()

    payload = profile_snapshot_to_json(snapshot)
    restored = profile_snapshot_from_json(payload)

    assert restored == snapshot
    assert payload["hash"] == snapshot.digest
    prompt = payload["prompt"]
    assert isinstance(prompt, dict)
    assert prompt["version"] == "1.0.0"
    assert prompt["sha256"] == "prompt-hash"
