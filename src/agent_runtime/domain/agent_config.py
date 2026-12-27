"""Domain models for externally managed Agent Profiles, Prompts, Skills and Run snapshots."""

import hashlib
import json
import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from string import Formatter
from typing import NewType, cast
from urllib.parse import urlparse

from agent_runtime.domain.json import JsonValue, to_json_object
from agent_runtime.domain.tools import (
    DecisionReason,
    PolicyDecision,
    RiskTier,
    ToolDecision,
)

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


def validate_agent_card_url(value: str) -> str:
    """Validate an external Agent Card URL as an absolute http(s) URL without whitespace."""
    if not value.strip():
        raise ValueError("agent_card_url must not be blank")
    if value != value.strip() or any(character.isspace() for character in value):
        raise ValueError("agent_card_url must not contain whitespace")
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("agent_card_url must be an absolute http(s) URL")
    return value


DEFAULT_LOCAL_AGENT_CARD_URL_TEMPLATE = (
    "http://agent-{agent_id}:{a2a_port}/.well-known/agent-card.json"
)
_LOCAL_CARD_URL_TEMPLATE_FIELDS = frozenset({"agent_id", "a2a_port"})


def format_local_agent_card_url(template: str, *, agent_id: AgentId, a2a_port: int) -> str:
    """Render a local target Agent Card URL from the configured template."""
    return template.format(agent_id=str(agent_id), a2a_port=a2a_port)


def validate_agent_card_url_template(value: str) -> str:
    """Validate a local Agent Card URL template and its http(s) URL format."""
    if not value.strip():
        raise ValueError("A2A local Agent Card URL template must not be blank")
    if value != value.strip() or any(character.isspace() for character in value):
        raise ValueError("A2A local Agent Card URL template must not contain whitespace")
    fields: set[str] = set()
    try:
        parsed_fields = list(Formatter().parse(value))
    except ValueError as exc:
        raise ValueError(f"A2A local Agent Card URL template is invalid: {exc}") from exc
    for _literal, field_name, format_spec, conversion in parsed_fields:
        if field_name is None:
            continue
        if format_spec or conversion is not None:
            raise ValueError(
                "A2A local Agent Card URL template placeholders do not support"
                " format specs or conversions"
            )
        if field_name not in _LOCAL_CARD_URL_TEMPLATE_FIELDS:
            raise ValueError(
                f"A2A local Agent Card URL template has unknown placeholder '{{{field_name}}}';"
                " supported placeholders are {agent_id} and {a2a_port}"
            )
        fields.add(field_name)
    if "agent_id" not in fields:
        raise ValueError(
            "A2A local Agent Card URL template must include the {agent_id} placeholder"
        )
    sample = format_local_agent_card_url(value, agent_id=AgentId("sample"), a2a_port=8001)
    try:
        validate_agent_card_url(sample)
    except ValueError as exc:
        raise ValueError(
            f"A2A local Agent Card URL template must produce an absolute http(s) URL: {exc}"
        ) from exc
    return value


@dataclass(frozen=True, slots=True)
class ModelConfig:
    """Effective non-secret model settings for an Agent Profile Run."""

    name: str
    thinking: bool = False
    temperature: float | None = None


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
    model: ModelConfig
    skills: tuple[SkillReference, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    description: str = ""
    agent_card_url: str | None = None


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
    """Immutable snapshot of Agent Profile, Prompt, Skills, schema, model and Tool decisions."""

    agent_id: AgentId
    data_id: str
    md5: str | None
    sha256: str
    prompt: PromptSnapshot
    skills: tuple[SkillSnapshot, ...]
    instructions: str
    output_schema: dict[str, JsonValue]
    output_schema_sha256: str
    model: ModelConfig
    mcp_servers: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    required_servers: tuple[str, ...] = ()
    tool_decisions: tuple[ToolDecision, ...] = ()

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


def model_config_to_json(model: ModelConfig) -> dict[str, JsonValue]:
    """Serialize Model settings for snapshots and audit payloads."""
    return {
        "name": model.name,
        "thinking": model.thinking,
        "temperature": model.temperature,
    }


def _tool_decision_to_json(decision: ToolDecision) -> dict[str, JsonValue]:
    return {
        "name": decision.name,
        "server_id": decision.server_id,
        "risk_tier": decision.risk_tier.value,
        "policy": decision.policy.value,
        "selected": decision.selected,
        "decision": decision.decision.value,
        "reason": decision.reason.value,
    }


def _snapshot_metadata_json(snapshot: ProfileSnapshot) -> dict[str, JsonValue]:
    return {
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
        "model": model_config_to_json(snapshot.model),
        "mcp_servers": list(snapshot.mcp_servers),
        "tools": list(snapshot.tools),
        "required_servers": list(snapshot.required_servers),
        "tool_decisions": [_tool_decision_to_json(item) for item in snapshot.tool_decisions],
    }


def _snapshot_core_json(snapshot: ProfileSnapshot) -> dict[str, JsonValue]:
    return {
        "agent_id": str(snapshot.agent_id),
        **_snapshot_metadata_json(snapshot),
        "instructions": snapshot.instructions,
        "output_schema": snapshot.output_schema,
    }


def profile_snapshot_to_json(snapshot: ProfileSnapshot) -> dict[str, JsonValue]:
    """Serialize a ProfileSnapshot for jsonb storage and API/audit summaries."""
    payload = _snapshot_core_json(snapshot)
    payload["hash"] = snapshot.digest
    return payload


def profile_snapshot_audit_summary(snapshot: ProfileSnapshot) -> dict[str, JsonValue]:
    """Return the audit-safe summary: versions, hashes, model and Tool decisions only."""
    return {
        "hash": snapshot.digest,
        **_snapshot_metadata_json(snapshot),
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


def _require_bool(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"profile_snapshot.{field} must be a boolean")
    return value


def _optional_number(value: object, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"profile_snapshot.{field} must be a number")
    return float(value)


def _require_string_list(value: object, field: str) -> tuple[str, ...]:
    return tuple(_require_str(item, f"{field}[]") for item in _require_list(value, field))


def _require_json_object(value: object, field: str) -> dict[str, JsonValue]:
    try:
        return to_json_object(value)
    except ValueError as exc:
        raise ValueError(f"profile_snapshot.{field} must be a JSON object: {exc}") from exc


def _parse_model(value: object) -> ModelConfig:
    raw = _require_mapping(value, "model")
    return ModelConfig(
        name=_require_str(raw.get("name"), "model.name"),
        thinking=_require_bool(raw.get("thinking"), "model.thinking"),
        temperature=_optional_number(raw.get("temperature"), "model.temperature"),
    )


def _parse_tool_decisions(value: object) -> tuple[ToolDecision, ...]:
    decisions: list[ToolDecision] = []
    for item in _require_list(value, "tool_decisions"):
        raw = _require_mapping(item, "tool_decisions[]")
        try:
            risk_tier = RiskTier(_require_str(raw.get("risk_tier"), "tool_decisions[].risk_tier"))
            policy = PolicyDecision(_require_str(raw.get("policy"), "tool_decisions[].policy"))
            decision = PolicyDecision(
                _require_str(raw.get("decision"), "tool_decisions[].decision")
            )
            reason = DecisionReason(_require_str(raw.get("reason"), "tool_decisions[].reason"))
        except ValueError as exc:
            raise ValueError(f"profile_snapshot.tool_decisions[] is invalid: {exc}") from exc
        decisions.append(
            ToolDecision(
                name=_require_str(raw.get("name"), "tool_decisions[].name"),
                server_id=_require_str(raw.get("server_id"), "tool_decisions[].server_id"),
                risk_tier=risk_tier,
                policy=policy,
                selected=_require_bool(raw.get("selected"), "tool_decisions[].selected"),
                decision=decision,
                reason=reason,
            )
        )
    return tuple(decisions)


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
        model=_parse_model(raw.get("model")),
        mcp_servers=_require_string_list(raw.get("mcp_servers"), "mcp_servers"),
        tools=_require_string_list(raw.get("tools"), "tools"),
        required_servers=_require_string_list(raw.get("required_servers"), "required_servers"),
        tool_decisions=_parse_tool_decisions(raw.get("tool_decisions")),
    )
