"""Agent Profile parsing and resolution from the external configuration source."""

import math
from collections.abc import Mapping
from copy import deepcopy
from typing import cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from agent_runtime.application.errors import AgentConfigurationError
from agent_runtime.application.ports import (
    ConfigDocument,
    ConfigurationSource,
    PromptDocument,
)
from agent_runtime.domain.agent_config import (
    AgentId,
    AgentProfile,
    ModelConfig,
    ProfileSnapshot,
    PromptReference,
    PromptSnapshot,
    SkillReference,
    SkillSnapshot,
    profile_data_id,
    sha256_text,
    validate_agent_card_url,
)
from agent_runtime.domain.instructions import (
    PromptVariableError,
    compose_instructions,
    render_prompt_template,
)
from agent_runtime.domain.output_schema import (
    OutputSchemaError,
    output_schema_sha256,
    validate_output_schema,
)
from agent_runtime.domain.tools import (
    PolicyEngine,
    ToolRegistry,
    ToolSelection,
    required_server_ids,
)

_SECRET_KEY_MARKERS = (
    "apikey",
    "password",
    "passwd",
    "secret",
    "token",
    "credential",
    "privatekey",
    "accesskey",
    "authorization",
)


class _PromptRefModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    key: str = Field(min_length=1)
    version: str | None = Field(default=None, min_length=1)
    label: str | None = Field(default=None, min_length=1)
    variables: dict[str, str] = Field(default_factory=dict)

    @field_validator("key", "version", "label")
    @classmethod
    def _must_not_be_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("variables")
    @classmethod
    def _variable_names_not_blank(cls, value: dict[str, str]) -> dict[str, str]:
        if any(not key.strip() for key in value):
            raise ValueError("variable names must not be blank")
        return value

    def model_post_init(self, __context: object) -> None:
        if self.version is not None and self.label is not None:
            raise ValueError("prompt reference must set either version or label, not both")


class _SkillRefModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str = Field(min_length=1)
    version: str | None = Field(default=None, min_length=1)
    label: str | None = Field(default=None, min_length=1)

    @field_validator("name", "version", "label")
    @classmethod
    def _must_not_be_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value

    def model_post_init(self, __context: object) -> None:
        if self.version is not None and self.label is not None:
            raise ValueError("skill reference must set either version or label, not both")


class _ModelModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str | None = Field(default=None, min_length=1, max_length=128)
    thinking: bool | None = None
    temperature: float | None = None

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or value != value.strip()):
            raise ValueError("must not be blank or have surrounding whitespace")
        return value

    @field_validator("temperature", mode="before")
    @classmethod
    def _temperature_number(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("must be a number")
        if isinstance(value, int):
            value = float(value)
        if not isinstance(value, float):
            raise ValueError("must be a number")
        if not math.isfinite(value):
            raise ValueError("must be finite")
        if value < 0.0 or value > 2.0:
            raise ValueError("must be between 0 and 2")
        return value


def _required_name_list(value: object, field: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list of names")
    names: list[str] = []
    for item in cast(list[object], value):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field} entries must be non-blank strings")
        if item != item.strip():
            raise ValueError(f"{field} entries must not have surrounding whitespace")
        if item in names:
            raise ValueError(f"{field} contains duplicate name '{item}'")
        names.append(item)
    return names


class _AgentProfileModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(min_length=1)
    name: str | None = Field(default=None, min_length=1)
    description: str | None = Field(default=None, min_length=1, max_length=1024)
    prompt: _PromptRefModel
    output_schema: dict[str, object]
    skills: list[_SkillRefModel] = Field(default_factory=list[_SkillRefModel])
    mcp_servers: list[str] = Field(default_factory=list[str])
    tools: list[str] = Field(default_factory=list[str])
    model: _ModelModel | None = None
    agent_card_url: str | None = Field(default=None, min_length=1, max_length=2048)

    @field_validator("id", "name", "description")
    @classmethod
    def _must_not_be_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("agent_card_url")
    @classmethod
    def _valid_agent_card_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_agent_card_url(value)

    @field_validator("mcp_servers")
    @classmethod
    def _valid_mcp_servers(cls, value: object) -> object:
        return _required_name_list(value, "mcp_servers")

    @field_validator("tools")
    @classmethod
    def _valid_tools(cls, value: object) -> object:
        return _required_name_list(value, "tools")


def _validation_message(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors():
        location = ".".join(str(item) for item in error["loc"])
        message = str(error["msg"])
        parts.append(f"{location}: {message}" if location else message)
    return "; ".join(parts)


def _is_secret_key(key: str) -> bool:
    normalized = key.lower().replace("-", "").replace("_", "")
    return any(marker in normalized for marker in _SECRET_KEY_MARKERS)


def _find_secret_field(value: object, path: str = "") -> str | None:
    if isinstance(value, Mapping):
        for key, item in cast(Mapping[object, object], value).items():
            key_text = str(key)
            child_path = f"{path}.{key_text}" if path else key_text
            if _is_secret_key(key_text):
                return child_path
            found = _find_secret_field(item, child_path)
            if found is not None:
                return found
    elif isinstance(value, list):
        for index, item in enumerate(cast(list[object], value)):
            found = _find_secret_field(item, f"{path}[{index}]")
            if found is not None:
                return found
    return None


def _resolve_model(model: _ModelModel | None, default_model: ModelConfig) -> ModelConfig:
    if model is None:
        return default_model
    return ModelConfig(
        name=model.name if model.name is not None else default_model.name,
        thinking=model.thinking if model.thinking is not None else default_model.thinking,
        temperature=(
            model.temperature if model.temperature is not None else default_model.temperature
        ),
    )


def _load_yaml_mapping(
    content: str,
    *,
    data_id: str,
    error_code: str,
    expected_description: str,
) -> dict[object, object]:
    try:
        raw: object = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise AgentConfigurationError(
            error_code, f"Agent Profile '{data_id}' is not valid YAML: {exc}"
        ) from exc
    if not isinstance(raw, dict):
        raise AgentConfigurationError(
            error_code, f"Agent Profile '{data_id}' must be {expected_description}"
        )
    return cast(dict[object, object], raw)


def parse_agent_profile(
    content: str,
    *,
    requested_agent_id: AgentId,
    data_id: str,
    registry: ToolRegistry,
    default_model: ModelConfig,
) -> AgentProfile:
    """Parse and validate an Agent Profile YAML config into a typed domain profile."""
    raw_mapping = _load_yaml_mapping(
        content,
        data_id=data_id,
        error_code="agent_profile_invalid",
        expected_description="a YAML mapping with id, prompt and skills",
    )
    secret_field = _find_secret_field(raw_mapping)
    if secret_field is not None:
        raise AgentConfigurationError(
            "agent_profile_invalid",
            f"Agent Profile '{data_id}' contains secret-like field '{secret_field}'; "
            "secrets must stay in environment variables",
        )
    normalized: dict[object, object] = dict(raw_mapping)
    if isinstance(normalized.get("model"), str):
        normalized["model"] = {"name": normalized["model"]}
    try:
        model = _AgentProfileModel.model_validate(normalized)
    except ValidationError as exc:
        raise AgentConfigurationError(
            "agent_profile_invalid",
            f"Agent Profile '{data_id}' is invalid: {_validation_message(exc)}",
        ) from exc
    if model.id != str(requested_agent_id):
        raise AgentConfigurationError(
            "agent_profile_invalid",
            f"Agent Profile '{data_id}' id '{model.id}' does not match requested "
            f"agent_id '{requested_agent_id}'",
        )
    runtime_servers = registry.runtime_server_ids
    for server_id in model.mcp_servers:
        if server_id in runtime_servers:
            raise AgentConfigurationError(
                "agent_profile_invalid",
                f"Agent Profile '{data_id}' must not select runtime-owned server '{server_id}'"
                " in mcp_servers; select its Tools explicitly in tools",
            )
    known_servers = set(registry.server_ids)
    for server_id in model.mcp_servers:
        if server_id not in known_servers:
            raise AgentConfigurationError(
                "agent_profile_invalid",
                f"Agent Profile '{data_id}' selects unknown MCP server '{server_id}'",
            )
    for tool_name in model.tools:
        if registry.get(tool_name) is None:
            raise AgentConfigurationError(
                "agent_profile_invalid",
                f"Agent Profile '{data_id}' selects unknown Tool '{tool_name}'",
            )
    prompt = PromptReference(
        key=model.prompt.key,
        version=model.prompt.version,
        label=model.prompt.label,
        variables=tuple(sorted(model.prompt.variables.items())),
    )
    try:
        output_schema = validate_output_schema(model.output_schema)
    except OutputSchemaError as exc:
        raise AgentConfigurationError(
            "output_schema_invalid",
            f"Agent Profile '{data_id}' output_schema is invalid: {exc}",
        ) from exc
    skills = tuple(
        SkillReference(name=skill.name, version=skill.version, label=skill.label)
        for skill in model.skills
    )
    return AgentProfile(
        id=requested_agent_id,
        name=model.name or model.id,
        description=model.description or "",
        prompt=prompt,
        output_schema=output_schema,
        model=_resolve_model(model.model, default_model),
        skills=skills,
        mcp_servers=tuple(model.mcp_servers),
        tools=tuple(model.tools),
        agent_card_url=model.agent_card_url,
    )


def parse_agent_card_url(content: str, *, data_id: str) -> str | None:
    """Read the optional external Agent Card URL from an Agent Profile config.

    This is the lightweight Agent Profile registry check used by delegation: it only needs
    the profile to exist and its optional ``agent_card_url`` to be a valid http(s) URL.
    """
    raw_mapping = _load_yaml_mapping(
        content,
        data_id=data_id,
        error_code="agent_config_invalid",
        expected_description="a YAML mapping",
    )
    if "agent_card_url" not in raw_mapping or raw_mapping["agent_card_url"] is None:
        return None
    value = raw_mapping["agent_card_url"]
    if not isinstance(value, str):
        raise AgentConfigurationError(
            "agent_config_invalid",
            f"Agent Profile '{data_id}' agent_card_url must be a string",
        )
    try:
        return validate_agent_card_url(value)
    except ValueError as exc:
        raise AgentConfigurationError(
            "agent_config_invalid",
            f"Agent Profile '{data_id}' agent_card_url is invalid: {exc}",
        ) from exc


def _prompt_reference_text(ref: PromptReference) -> str:
    if ref.version is not None:
        return f"version '{ref.version}'"
    if ref.label is not None:
        return f"label '{ref.label}'"
    return "latest published version"


def _skill_reference_text(ref: SkillReference) -> str:
    if ref.version is not None:
        return f"version '{ref.version}'"
    if ref.label is not None:
        return f"label '{ref.label}'"
    return "latest published version"


class AgentConfigResolver:
    """Resolves an Agent Profile, Prompt, Skills, model and Tools into a Run ProfileSnapshot."""

    def __init__(
        self,
        source: ConfigurationSource,
        *,
        registry: ToolRegistry,
        default_model: ModelConfig,
        mcp_servers: Mapping[str, str] | None = None,
    ) -> None:
        self._source = source
        self._registry = registry
        self._default_model = default_model
        self._mcp_servers = dict(mcp_servers or {})

    async def resolve(self, agent_id: AgentId) -> ProfileSnapshot:
        """Load and validate all config for an agent; fail with structured errors, no fallback."""
        data_id, config, profile = await self._load_profile(agent_id)
        required_servers = self._required_servers(profile)
        self._require_endpoints(agent_id, required_servers)
        prompt_doc = await self._source.get_prompt(
            profile.prompt.key,
            version=profile.prompt.version,
            label=profile.prompt.label,
        )
        if prompt_doc is None:
            raise AgentConfigurationError(
                "prompt_not_found",
                f"Prompt '{profile.prompt.key}' ({_prompt_reference_text(profile.prompt)}) "
                f"referenced by Agent Profile '{agent_id}' was not found in Nacos",
            )
        rendered_prompt = self._render_prompt(profile, prompt_doc)
        skill_snapshots: list[SkillSnapshot] = []
        skill_contents: list[str] = []
        for ref in profile.skills:
            skill_doc = await self._source.get_skill(ref.name, version=ref.version, label=ref.label)
            if skill_doc is None:
                raise AgentConfigurationError(
                    "skill_not_found",
                    f"Skill '{ref.name}' ({_skill_reference_text(ref)}) referenced by "
                    f"Agent Profile '{agent_id}' was not found in Nacos",
                )
            if not skill_doc.content.strip():
                raise AgentConfigurationError(
                    "skill_invalid",
                    f"Skill '{ref.name}' referenced by Agent Profile '{agent_id}' is empty",
                )
            resolved_version = skill_doc.version
            if resolved_version is None or not resolved_version.strip():
                raise AgentConfigurationError(
                    "skill_invalid",
                    f"Skill '{ref.name}' referenced by Agent Profile '{agent_id}' "
                    "has no resolved version",
                )
            skill_snapshots.append(
                SkillSnapshot(
                    name=skill_doc.name or ref.name,
                    version=resolved_version,
                    label=ref.label,
                    md5=skill_doc.md5,
                    sha256=sha256_text(skill_doc.content),
                )
            )
            skill_contents.append(skill_doc.content)
        instructions = compose_instructions(rendered_prompt, skill_contents)
        selection = ToolSelection(
            servers=frozenset(profile.mcp_servers),
            tools=frozenset(profile.tools),
        )
        tool_decisions = PolicyEngine(self._registry, selection).decisions()
        return ProfileSnapshot(
            agent_id=agent_id,
            data_id=data_id,
            md5=config.md5,
            sha256=sha256_text(config.content),
            prompt=PromptSnapshot(
                key=prompt_doc.key,
                version=prompt_doc.version,
                label=profile.prompt.label,
                md5=prompt_doc.md5,
                sha256=sha256_text(prompt_doc.template),
            ),
            skills=tuple(skill_snapshots),
            instructions=instructions,
            output_schema=deepcopy(profile.output_schema),
            output_schema_sha256=output_schema_sha256(profile.output_schema),
            model=profile.model,
            mcp_servers=profile.mcp_servers,
            tools=profile.tools,
            required_servers=required_servers,
            tool_decisions=tool_decisions,
        )

    async def resolve_required_servers(self, agent_id: AgentId) -> tuple[str, ...]:
        """Return required MCP Server ids for an Agent Profile without loading instructions."""
        _, _, profile = await self._load_profile(agent_id)
        return self._required_servers(profile)

    async def _load_profile(self, agent_id: AgentId) -> tuple[str, ConfigDocument, AgentProfile]:
        data_id = profile_data_id(agent_id)
        config = await self._source.get_config(data_id)
        if config is None:
            raise AgentConfigurationError(
                "agent_profile_not_found",
                f"Agent Profile config '{data_id}' was not found in Nacos",
            )
        profile = parse_agent_profile(
            config.content,
            requested_agent_id=agent_id,
            data_id=data_id,
            registry=self._registry,
            default_model=self._default_model,
        )
        return data_id, config, profile

    def _required_servers(self, profile: AgentProfile) -> tuple[str, ...]:
        selection = ToolSelection(
            servers=frozenset(profile.mcp_servers),
            tools=frozenset(profile.tools),
        )
        return required_server_ids(self._registry, selection)

    def _require_endpoints(self, agent_id: AgentId, required_servers: tuple[str, ...]) -> None:
        for server_id in required_servers:
            url = self._mcp_servers.get(server_id, "").strip()
            if not url:
                raise AgentConfigurationError(
                    "mcp_server_unavailable",
                    f"MCP server '{server_id}' selected by Agent Profile '{agent_id}' "
                    "has no configured endpoint",
                )
            if not url.startswith(("http://", "https://")):
                raise AgentConfigurationError(
                    "mcp_server_unavailable",
                    f"MCP server '{server_id}' selected by Agent Profile '{agent_id}' "
                    "has an unsupported endpoint; expected an http(s) URL",
                )

    @staticmethod
    def _render_prompt(profile: AgentProfile, prompt_doc: PromptDocument) -> str:
        defaults = {
            variable.name: variable.default_value
            for variable in prompt_doc.variables
            if variable.default_value is not None
        }
        try:
            return render_prompt_template(
                prompt_doc.template,
                variables=dict(profile.prompt.variables),
                defaults=defaults,
            )
        except PromptVariableError as exc:
            raise AgentConfigurationError(
                "prompt_variable_missing",
                f"Prompt '{profile.prompt.key}' version '{prompt_doc.version}' referenced by "
                f"Agent Profile '{profile.id}': {exc}",
            ) from exc
