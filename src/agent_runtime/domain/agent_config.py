"""Domain models for externally managed Agent Profiles, Prompts, Skills and Run snapshots."""

import hashlib
import json
import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import NewType, cast

from agent_runtime.domain.json import JsonValue, to_json_object

AgentId = NewType("AgentId", str)

PROFILE_DATA_ID_PREFIX = "agent.profile."
_AGENT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class InvalidAgentIdError(ValueError):
    """Raised when an agent_id does not satisfy the predictable id format."""


def parse_agent_id(value: str) -> AgentId:
    """Validate an agent_id used in API requests and Nacos Agent Profile dataIds."""
    if not _AGENT_ID_PATTERN.fullmatch(value):
        raise InvalidAgentIdError(
            "agent_id must be 1-64 lowercase letters, digits, '_' or '-'"
            " and start with a letter or digit"
        )
    return AgentId(value)


def profile_data_id(agent_id: AgentId) -> str:
    """Return the predictable Nacos config dataId of an Agent Profile."""
    return f"{PROFILE_DATA_ID_PREFIX}{agent_id}"


def sha256_text(value: str) -> str:
    """Return the lowercase hex SHA-256 digest of UTF-8 text."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class PromptVariable:
    """Variable metadata declared by a Prompt in the Nacos Prompt Registry."""

    name: str
    default_value: str | None = None
    description: str | None = None


@dataclass(frozen=True, slots=True)
class PromptReference:
    """Reference from an Agent Profile to a Prompt version or label."""

    key: str
    version: str | None = None
    label: str | None = None
    variables: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class SkillReference:
    """Reference from an Agent Profile to a Skill version or label."""

    name: str
    version: str | None = None
    label: str | None = None


@dataclass(frozen=True, slots=True)
class AgentProfile:
    """Validated declarative definition of an agent stored in Nacos config."""

    id: AgentId
    name: str
    prompt: PromptReference
    output_schema: dict[str, JsonValue]
    skills: tuple[SkillReference, ...] = ()


@dataclass(frozen=True, slots=True)
class PromptSnapshot:
    """Version and content digest of the Prompt captured by a Run."""

    key: str
    version: str
    label: str | None
    md5: str | None
    sha256: str


@dataclass(frozen=True, slots=True)
class SkillSnapshot:
    """Version and content digest of a Skill captured by a Run."""

    name: str
    version: str
    label: str | None
    md5: str | None
    sha256: str


@dataclass(frozen=True, slots=True)
class ProfileSnapshot:
    """Immutable snapshot of the Agent Profile, Prompt, Skills, schema and instructions."""

    agent_id: AgentId
    data_id: str
    md5: str | None
    sha256: str
    prompt: PromptSnapshot
    skills: tuple[SkillSnapshot, ...]
    instructions: str
    output_schema: dict[str, JsonValue]
    output_schema_sha256: str

    def __post_init__(self) -> None:
        # Keep callers' schema structures from mutating a frozen snapshot after construction.
        object.__setattr__(self, "output_schema", deepcopy(self.output_schema))

    @property
    def digest(self) -> str:
        """Return a stable SHA-256 digest of the whole snapshot including composed instructions."""
        canonical = json.dumps(
            _snapshot_core_json(self),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return sha256_text(canonical)


def _snapshot_core_json(snapshot: ProfileSnapshot) -> dict[str, JsonValue]:
    return {
        "agent_id": str(snapshot.agent_id),
        "profile": {
            "data_id": snapshot.data_id,
            "md5": snapshot.md5,
            "sha256": snapshot.sha256,
        },
        "prompt": {
            "key": snapshot.prompt.key,
            "version": snapshot.prompt.version,
            "label": snapshot.prompt.label,
            "md5": snapshot.prompt.md5,
            "sha256": snapshot.prompt.sha256,
        },
        "skills": [
            {
                "name": skill.name,
                "version": skill.version,
                "label": skill.label,
                "md5": skill.md5,
                "sha256": skill.sha256,
            }
            for skill in snapshot.skills
        ],
        "instructions": snapshot.instructions,
        "output_schema": snapshot.output_schema,
        "output_schema_sha256": snapshot.output_schema_sha256,
    }


def profile_snapshot_to_json(snapshot: ProfileSnapshot) -> dict[str, JsonValue]:
    """Serialize a ProfileSnapshot for jsonb storage and API/audit summaries."""
    payload = _snapshot_core_json(snapshot)
    payload["hash"] = snapshot.digest
    return payload


def profile_snapshot_audit_summary(snapshot: ProfileSnapshot) -> dict[str, JsonValue]:
    """Return the audit-safe summary: versions and hashes only, never Prompt/Skill text."""
    return {
        "hash": snapshot.digest,
        "profile": {
            "data_id": snapshot.data_id,
            "md5": snapshot.md5,
            "sha256": snapshot.sha256,
        },
        "prompt": {
            "key": snapshot.prompt.key,
            "version": snapshot.prompt.version,
            "label": snapshot.prompt.label,
            "md5": snapshot.prompt.md5,
            "sha256": snapshot.prompt.sha256,
        },
        "skills": [
            {
                "name": skill.name,
                "version": skill.version,
                "label": skill.label,
                "md5": skill.md5,
                "sha256": skill.sha256,
            }
            for skill in snapshot.skills
        ],
        "output_schema_sha256": snapshot.output_schema_sha256,
    }


def _require_mapping(value: object, field: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError(f"profile_snapshot.{field} must be a JSON object")
    return cast(Mapping[str, object], value)


def _require_list(value: object, field: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"profile_snapshot.{field} must be a JSON array")
    return cast(list[object], value)


def _require_str(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"profile_snapshot.{field} must be a string")
    return value


def _optional_str(value: object, field: str) -> str | None:
    if value is None:
        return None
    return _require_str(value, field)


def _require_json_object(value: object, field: str) -> dict[str, JsonValue]:
    try:
        return to_json_object(value)
    except ValueError as exc:
        raise ValueError(f"profile_snapshot.{field} must be a JSON object: {exc}") from exc


def profile_snapshot_from_json(value: object) -> ProfileSnapshot:
    """Parse a jsonb ProfileSnapshot back into its typed domain model."""
    raw = _require_mapping(value, "root")
    profile = _require_mapping(raw.get("profile"), "profile")
    prompt_raw = _require_mapping(raw.get("prompt"), "prompt")
    skills_raw = _require_list(raw.get("skills"), "skills")
    prompt = PromptSnapshot(
        key=_require_str(prompt_raw.get("key"), "prompt.key"),
        version=_require_str(prompt_raw.get("version"), "prompt.version"),
        label=_optional_str(prompt_raw.get("label"), "prompt.label"),
        md5=_optional_str(prompt_raw.get("md5"), "prompt.md5"),
        sha256=_require_str(prompt_raw.get("sha256"), "prompt.sha256"),
    )
    skills: list[SkillSnapshot] = []
    for item in skills_raw:
        skill_raw = _require_mapping(item, "skills[]")
        skills.append(
            SkillSnapshot(
                name=_require_str(skill_raw.get("name"), "skills[].name"),
                version=_require_str(skill_raw.get("version"), "skills[].version"),
                label=_optional_str(skill_raw.get("label"), "skills[].label"),
                md5=_optional_str(skill_raw.get("md5"), "skills[].md5"),
                sha256=_require_str(skill_raw.get("sha256"), "skills[].sha256"),
            )
        )
    return ProfileSnapshot(
        agent_id=AgentId(_require_str(raw.get("agent_id"), "agent_id")),
        data_id=_require_str(profile.get("data_id"), "profile.data_id"),
        md5=_optional_str(profile.get("md5"), "profile.md5"),
        sha256=_require_str(profile.get("sha256"), "profile.sha256"),
        prompt=prompt,
        skills=tuple(skills),
        instructions=_require_str(raw.get("instructions"), "instructions"),
        output_schema=_require_json_object(raw.get("output_schema"), "output_schema"),
        output_schema_sha256=_require_str(raw.get("output_schema_sha256"), "output_schema_sha256"),
    )
