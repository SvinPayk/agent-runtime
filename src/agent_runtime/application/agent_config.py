"""Agent Profile parsing and resolution from the external configuration source."""

from copy import deepcopy
from typing import cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from agent_runtime.application.errors import AgentConfigurationError
from agent_runtime.application.ports import ConfigurationSource, PromptDocument
from agent_runtime.domain.agent_config import (
    AgentId,
    AgentProfile,
    ProfileSnapshot,
    PromptReference,
    PromptSnapshot,
    SkillReference,
    SkillSnapshot,
    profile_data_id,
    sha256_text,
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


class _AgentProfileModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(min_length=1)
    name: str | None = Field(default=None, min_length=1)
    prompt: _PromptRefModel
    output_schema: dict[str, object]
    skills: list[_SkillRefModel] = Field(default_factory=list[_SkillRefModel])

    @field_validator("id", "name")
    @classmethod
    def _must_not_be_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value


def _validation_message(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors():
        location = ".".join(str(item) for item in error["loc"])
        message = str(error["msg"])
        parts.append(f"{location}: {message}" if location else message)
    return "; ".join(parts)


def parse_agent_profile(content: str, *, requested_agent_id: AgentId, data_id: str) -> AgentProfile:
    """Parse and validate an Agent Profile YAML config into a typed domain profile."""
    try:
        raw: object = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise AgentConfigurationError(
            "agent_profile_invalid", f"Agent Profile '{data_id}' is not valid YAML: {exc}"
        ) from exc
    if not isinstance(raw, dict):
        raise AgentConfigurationError(
            "agent_profile_invalid",
            f"Agent Profile '{data_id}' must be a YAML mapping with id, prompt and skills",
        )
    raw_mapping = cast(dict[object, object], raw)
    try:
        model = _AgentProfileModel.model_validate(raw_mapping)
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
        prompt=prompt,
        output_schema=output_schema,
        skills=skills,
    )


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
    """Resolves an Agent Profile, Prompt and ordered Skills into a Run ProfileSnapshot."""

    def __init__(self, source: ConfigurationSource) -> None:
        self._source = source

    async def resolve(self, agent_id: AgentId) -> ProfileSnapshot:
        """Load and validate all config for an agent; fail with structured errors, no fallback."""
        data_id = profile_data_id(agent_id)
        config = await self._source.get_config(data_id)
        if config is None:
            raise AgentConfigurationError(
                "agent_profile_not_found",
                f"Agent Profile config '{data_id}' was not found in Nacos",
            )
        profile = parse_agent_profile(config.content, requested_agent_id=agent_id, data_id=data_id)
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
