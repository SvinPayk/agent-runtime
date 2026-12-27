"""Normalize an Agent Registry record and runtime facts into an A2A 1.0 Agent Card."""

from collections.abc import Mapping
from typing import cast

from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentProvider,
    AgentSkill,
)
from a2a.utils.constants import PROTOCOL_VERSION_1_0, TransportProtocol

from agent_runtime.application.errors import AgentConfigurationError
from agent_runtime.application.ports import AgentCardRecord
from agent_runtime.domain.agent_config import AgentId

DEFAULT_INPUT_MODES = ("text/plain",)
DEFAULT_OUTPUT_MODES = ("application/json",)


def _invalid(message: str) -> AgentConfigurationError:
    return AgentConfigurationError("agent_card_invalid", message)


def _optional_string(mapping: Mapping[str, object], key: str) -> str | None:
    if key not in mapping or mapping[key] is None:
        return None
    value = mapping[key]
    if not isinstance(value, str):
        raise _invalid(f"nativeDescriptor.{key} must be a string")
    return value.strip()


def _string_list(value: object, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _invalid(f"{field} must be a list of strings")
    items: list[str] = []
    for item in cast(list[object], value):
        if not isinstance(item, str) or not item.strip():
            raise _invalid(f"{field} entries must be non-blank strings")
        items.append(item.strip())
    return items


def _metadata_text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _descriptor_provider(
    descriptor: Mapping[str, object],
) -> tuple[str, str] | None:
    raw = descriptor.get("provider")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise _invalid("nativeDescriptor.provider must be an object")
    provider = cast(Mapping[object, object], raw)
    organization = provider.get("organization")
    if organization is None:
        organization = provider.get("name")
    url = provider.get("url")
    if organization is not None and not isinstance(organization, str):
        raise _invalid("nativeDescriptor.provider.organization must be a string")
    if url is not None and not isinstance(url, str):
        raise _invalid("nativeDescriptor.provider.url must be a string")
    organization_text = organization.strip() if isinstance(organization, str) else ""
    url_text = url.strip() if isinstance(url, str) else ""
    if not organization_text and not url_text:
        return None
    return organization_text, url_text


def _provider(record: AgentCardRecord, descriptor: Mapping[str, object]) -> AgentProvider | None:
    descriptor_provider = _descriptor_provider(descriptor)
    name = _metadata_text(record.metadata.provider_name)
    url = _metadata_text(record.metadata.provider_url)
    if name is not None or url is not None:
        if descriptor_provider is not None:
            descriptor_name, descriptor_url = descriptor_provider
            name = name if name is not None else descriptor_name
            url = url if url is not None else descriptor_url
        if name is None and url is None:
            return None
        return AgentProvider(organization=name or "", url=url or "")
    if descriptor_provider is None:
        return None
    descriptor_name, descriptor_url = descriptor_provider
    return AgentProvider(organization=descriptor_name, url=descriptor_url)


def _skills(descriptor: Mapping[str, object]) -> list[AgentSkill]:
    raw = descriptor.get("skills")
    if not isinstance(raw, list) or not raw:
        raise _invalid("nativeDescriptor.skills must be a non-empty list")
    skills: list[AgentSkill] = []
    for index, item in enumerate(cast(list[object], raw)):
        prefix = f"nativeDescriptor.skills[{index}]"
        if not isinstance(item, Mapping):
            raise _invalid(f"{prefix} must be an object")
        skill_map = cast(Mapping[object, object], item)
        skill: dict[str, str] = {}
        for field in ("id", "name", "description"):
            value = skill_map.get(field)
            if not isinstance(value, str) or not value.strip():
                raise _invalid(f"{prefix}.{field} must be a non-blank string")
            skill[field] = value.strip()
        tags = _string_list(skill_map.get("tags"), f"{prefix}.tags")
        examples = _string_list(skill_map.get("examples"), f"{prefix}.examples")
        skills.append(
            AgentSkill(
                id=skill["id"],
                name=skill["name"],
                description=skill["description"],
                tags=tags,
                examples=examples,
                # Structural modes are always owned by the runtime.
                input_modes=list(DEFAULT_INPUT_MODES),
                output_modes=list(DEFAULT_OUTPUT_MODES),
            )
        )
    return skills


def build_agent_card(record: AgentCardRecord, *, rpc_url: str, version: str) -> AgentCard:
    """Normalize Agent Registry metadata + runtime facts into the A2A 1.0 Agent Card.

    Descriptive fields and A2A AgentSkills come from the Agent Registry record; all
    transport/protocol fields are always owned by the runtime and cannot be overridden.
    """
    descriptor = record.native_descriptor
    if not isinstance(descriptor, Mapping):
        raise _invalid("nativeDescriptor must be a JSON object")
    descriptor_map = cast(Mapping[str, object], descriptor)

    descriptor_name = _optional_string(descriptor_map, "name")
    descriptor_description = _optional_string(descriptor_map, "description")
    name = _metadata_text(record.metadata.display_name) or descriptor_name
    description = _metadata_text(record.metadata.description) or descriptor_description
    if not name:
        raise _invalid("Agent Card name is required (displayName or nativeDescriptor.name)")
    if not description:
        raise _invalid(
            "Agent Card description is required (description or nativeDescriptor.description)"
        )

    descriptor_icon = _optional_string(descriptor_map, "iconUrl")
    icon_url = _metadata_text(record.metadata.icon_url) or descriptor_icon or ""
    documentation_url = _optional_string(descriptor_map, "documentationUrl") or ""
    provider = _provider(record, descriptor_map)
    skills = _skills(descriptor_map)

    card = AgentCard(
        name=name,
        description=description,
        version=version,
        supported_interfaces=[
            AgentInterface(
                url=rpc_url,
                protocol_binding=TransportProtocol.JSONRPC.value,
                protocol_version=PROTOCOL_VERSION_1_0,
            )
        ],
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        default_input_modes=list(DEFAULT_INPUT_MODES),
        default_output_modes=list(DEFAULT_OUTPUT_MODES),
        skills=skills,
    )
    if provider is not None:
        card.provider.CopyFrom(provider)
    if icon_url:
        card.icon_url = icon_url
    if documentation_url:
        card.documentation_url = documentation_url
    return card


def build_placeholder_agent_card(agent_id: AgentId, *, rpc_url: str, version: str) -> AgentCard:
    """Build an internal handler card; never served at /.well-known/agent-card.json."""
    return AgentCard(
        name=str(agent_id),
        description=str(agent_id),
        version=version,
        supported_interfaces=[
            AgentInterface(
                url=rpc_url,
                protocol_binding=TransportProtocol.JSONRPC.value,
                protocol_version=PROTOCOL_VERSION_1_0,
            )
        ],
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        default_input_modes=list(DEFAULT_INPUT_MODES),
        default_output_modes=list(DEFAULT_OUTPUT_MODES),
    )
