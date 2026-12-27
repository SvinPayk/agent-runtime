"""Agent Card construction from an Agent Profile identity and description."""

from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
)
from a2a.utils.constants import PROTOCOL_VERSION_1_0, TransportProtocol

from agent_runtime.application.ports import AgentCardProfile

DEFAULT_INPUT_MODES = ("text/plain",)
DEFAULT_OUTPUT_MODES = ("application/json",)
AGENT_SKILL_TAGS = ("agent-runtime", "agent-profile")


def build_agent_card(profile: AgentCardProfile, *, rpc_url: str, version: str) -> AgentCard:
    """Build the A2A 1.0 Agent Card served at /.well-known/agent-card.json."""
    description = profile.description.strip() or profile.name
    return AgentCard(
        name=profile.name,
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
        skills=[
            AgentSkill(
                id=str(profile.agent_id),
                name=profile.name,
                description=description,
                tags=list(AGENT_SKILL_TAGS),
            )
        ],
    )
