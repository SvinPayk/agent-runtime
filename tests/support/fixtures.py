"""Test-only prompts, skills, profiles, schemas and snapshots (never imported by production code).

Demo notes fixtures are seeded into the real Nacos by e2e tests; the guide documents how an
operator enters the same content in Nacos. Unit tests use scenario-neutral marker fixtures.
"""

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Protocol, cast

import yaml
from jsonschema import Draft202012Validator

from agent_runtime.domain.agent_config import (
    AgentId,
    ModelConfig,
    ProfileSnapshot,
    PromptSnapshot,
    PromptVariable,
    SkillSnapshot,
    sha256_text,
)
from agent_runtime.domain.json import JsonValue
from agent_runtime.domain.output_schema import output_schema_sha256
from agent_runtime.domain.tools import (
    PolicyDecision,
    PolicyEngine,
    RiskTier,
    ToolRegistry,
    ToolSelection,
    ToolSpec,
    required_server_ids,
)


class _OutputValidator(Protocol):
    def validate(self, instance: object) -> None: ...


def assert_valid_output(schema: Mapping[str, object], value: object) -> None:
    """Validate a Run output against a JSON Schema draft 2020-12 fixture schema."""
    # jsonschema's validate member is untyped; narrow it through a typed Protocol.
    validator = cast(_OutputValidator, Draft202012Validator(dict(schema)))
    validator.validate(value)


# --- Output schema fixtures (JSON Schema draft 2020-12, kept only in tests) ---

NOTES_OUTPUT_SCHEMA: dict[str, JsonValue] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "NotesReport",
    "description": "Structured report extracted from the personal notes.",
    "type": "object",
    "properties": {
        "summary": {"type": "string", "minLength": 1, "pattern": r"\S"},
        "entities": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string", "minLength": 1, "pattern": r"\S"},
        },
        "observations": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string", "minLength": 1, "pattern": r"\S"},
        },
        "sources": {
            "type": "array",
            "minItems": 1,
            "items": {"$ref": "#/$defs/source"},
        },
    },
    "required": ["summary", "entities", "observations", "sources"],
    "additionalProperties": False,
    "$defs": {
        "source": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "minLength": 1, "pattern": r"\S"},
                "quote": {"type": "string", "minLength": 1, "pattern": r"\S"},
            },
            "required": ["file", "quote"],
            "additionalProperties": False,
        }
    },
}

MINIMAL_OUTPUT_SCHEMA: dict[str, JsonValue] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "MinimalOutput",
    "description": "MINIMAL_OUTPUT_SCHEMA_MARKER_V1",
    "type": "object",
    "properties": {
        "answer": {"type": "string", "minLength": 1, "pattern": r"\S"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
    "required": ["answer"],
    "additionalProperties": False,
}

MINIMAL_OUTPUT_SCHEMA_V2: dict[str, JsonValue] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "MinimalOutput",
    "description": "MINIMAL_OUTPUT_SCHEMA_MARKER_V2",
    "type": "object",
    "properties": {
        "answer": {"type": "string", "minLength": 1, "pattern": r"\S"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
    "required": ["answer", "confidence"],
    "additionalProperties": False,
}


def build_profile_yaml(
    *,
    agent_id: str,
    prompt: Mapping[str, object],
    output_schema: Mapping[str, object],
    name: str | None = None,
    description: str | None = None,
    skills: Sequence[Mapping[str, object]] = (),
    mcp_servers: Sequence[str] | None = None,
    tools: Sequence[str] | None = None,
    model: Mapping[str, object] | str | None = None,
    agent_card_url: str | None = None,
) -> str:
    """Render an Agent Profile YAML (Nacos dataId ``agent.profile.<agent_id>``)."""
    profile: dict[str, object] = {
        "id": agent_id,
        "name": name or agent_id,
        "prompt": dict(prompt),
        "skills": [dict(skill) for skill in skills],
        "output_schema": deepcopy(dict(output_schema)),
    }
    if description is not None:
        profile["description"] = description
    if mcp_servers is not None:
        profile["mcp_servers"] = list(mcp_servers)
    if tools is not None:
        profile["tools"] = list(tools)
    if model is not None:
        profile["model"] = dict(model) if isinstance(model, Mapping) else model
    if agent_card_url is not None:
        profile["agent_card_url"] = agent_card_url
    return str(
        yaml.safe_dump(profile, sort_keys=False, allow_unicode=True, default_flow_style=False)
    )


# --- Unit-test fixtures (markers make composition and hashing assertions unambiguous) ---

TEST_AGENT_ID = AgentId("default")
TEST_PROMPT_KEY = "unit-prompt"
TEST_PROMPT_VERSION = "1.0.0"
TEST_PROMPT_MD5 = "md5-unit-prompt"
TEST_PROMPT_TEMPLATE = "UNIT_PROMPT_MARKER_V1: use {{notes_dir}} for {{audience}}."
TEST_PROMPT_VARIABLES = (
    PromptVariable(name="notes_dir", default_value="/data", description="notes directory"),
    PromptVariable(name="audience", default_value="operators", description="target audience"),
)
TEST_SKILL_A_NAME = "unit-skill-a"
TEST_SKILL_A_CONTENT = "UNIT_SKILL_A_MARKER: first skill instructions."
TEST_SKILL_B_NAME = "unit-skill-b"
TEST_SKILL_B_CONTENT = "UNIT_SKILL_B_MARKER: second skill instructions."
TEST_SKILL_VERSION = "1.0.0"
TEST_PROFILE_MD5 = "md5-unit-profile"
TEST_OUTPUT_SCHEMA = NOTES_OUTPUT_SCHEMA
TEST_REGISTRY = ToolRegistry(
    [
        ToolSpec(
            name="read_text_file",
            server_id="filesystem",
            risk_tier=RiskTier.READ_ONLY,
            policy=PolicyDecision.ALLOW,
        ),
        ToolSpec(
            name="list_directory",
            server_id="filesystem",
            risk_tier=RiskTier.READ_ONLY,
            policy=PolicyDecision.ALLOW,
        ),
        ToolSpec(
            name="search_nodes",
            server_id="memory",
            risk_tier=RiskTier.READ_ONLY,
            policy=PolicyDecision.ALLOW,
        ),
        ToolSpec(
            name="create_entities",
            server_id="memory",
            risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
            policy=PolicyDecision.REQUIRE_APPROVAL,
            verifier="memory.open_nodes",
        ),
        ToolSpec(
            name="delegate_to_agent",
            server_id="runtime",
            risk_tier=RiskTier.IDEMPOTENT_WRITE,
            policy=PolicyDecision.ALLOW,
            verifier="delegate_to_agent",
            runtime=True,
        ),
        ToolSpec(
            name="ask_human",
            server_id="runtime",
            risk_tier=RiskTier.READ_ONLY,
            policy=PolicyDecision.ALLOW,
            runtime=True,
        ),
    ]
)
TEST_MCP_SERVERS = {
    "filesystem": "http://test-filesystem:3001/mcp",
    "memory": "http://test-memory:3001/mcp",
}
TEST_DEFAULT_MODEL = ModelConfig(name="deepseek-flash", thinking=False, temperature=None)
TEST_PROFILE_YAML = build_profile_yaml(
    agent_id="default",
    name="Unit test agent",
    prompt={
        "key": TEST_PROMPT_KEY,
        "label": "latest",
        "variables": {"notes_dir": "/data"},
    },
    skills=[
        {"name": TEST_SKILL_A_NAME, "label": "latest"},
        {"name": TEST_SKILL_B_NAME, "label": "latest"},
    ],
    output_schema=TEST_OUTPUT_SCHEMA,
    mcp_servers=["filesystem", "memory"],
)
TEST_RENDERED_PROMPT = "UNIT_PROMPT_MARKER_V1: use /data for operators."
TEST_COMPOSED_INSTRUCTIONS = (
    f"{TEST_RENDERED_PROMPT}\n\n{TEST_SKILL_A_CONTENT}\n\n{TEST_SKILL_B_CONTENT}"
)


def make_test_snapshot(
    *,
    agent_id: AgentId = TEST_AGENT_ID,
    instructions: str = TEST_COMPOSED_INSTRUCTIONS,
    prompt_template: str = TEST_PROMPT_TEMPLATE,
    prompt_version: str = TEST_PROMPT_VERSION,
    skill_contents: tuple[str, ...] = (TEST_SKILL_A_CONTENT, TEST_SKILL_B_CONTENT),
    output_schema: dict[str, JsonValue] | None = None,
    model: ModelConfig | None = None,
    mcp_servers: tuple[str, ...] = ("filesystem", "memory"),
    tools: tuple[str, ...] = (),
) -> ProfileSnapshot:
    """Build a deterministic test ProfileSnapshot stored on test Runs."""
    skill_names = (TEST_SKILL_A_NAME, TEST_SKILL_B_NAME)
    schema = deepcopy(output_schema if output_schema is not None else TEST_OUTPUT_SCHEMA)
    selection = ToolSelection(servers=frozenset(mcp_servers), tools=frozenset(tools))
    required_servers = required_server_ids(TEST_REGISTRY, selection)
    return ProfileSnapshot(
        agent_id=agent_id,
        data_id=f"agent.profile.{agent_id}",
        md5=TEST_PROFILE_MD5,
        sha256=sha256_text(TEST_PROFILE_YAML),
        prompt=PromptSnapshot(
            key=TEST_PROMPT_KEY,
            version=prompt_version,
            label="latest",
            md5=TEST_PROMPT_MD5,
            sha256=sha256_text(prompt_template),
        ),
        skills=tuple(
            SkillSnapshot(
                name=skill_names[index] if index < len(skill_names) else f"unit-skill-{index}",
                version=TEST_SKILL_VERSION,
                label="latest",
                md5=f"md5-unit-skill-{index}",
                sha256=sha256_text(content),
            )
            for index, content in enumerate(skill_contents)
        ),
        instructions=instructions,
        output_schema=schema,
        output_schema_sha256=output_schema_sha256(schema),
        model=model if model is not None else TEST_DEFAULT_MODEL,
        mcp_servers=mcp_servers,
        tools=tools,
        required_servers=required_servers,
        tool_decisions=PolicyEngine(TEST_REGISTRY, selection).decisions(),
    )


# --- Demo notes fixtures (seeded into real Nacos by e2e tests and described in GUIDE.md) ---

DEMO_AGENT_ID = AgentId("default")
DEMO_PROMPT_KEY = "notes-base"
DEMO_PROMPT_VERSION = "1.0.0"
DEMO_PROMPT_TEMPLATE = (
    "You are the Agent Runtime notes assistant.\n"
    "The personal notes are mounted read-only in {{notes_dir}}.\n"
    "Use the read-only filesystem tools to list, search and read the note files; "
    "do not rely on memory instead of reading them.\n"
    "When the knowledge-graph (memory) tools are available, use the read-only memory tools "
    "to look up existing entities; write tools (create_entities, add_observations) require "
    "human approval before they execute.\n"
    "Never try to call unregistered or human-only tools.\n"
    "Then return a NotesReport through the final_result tool: a concise summary, the key "
    "entities and observations found in the notes, and sources where every item has the note "
    "file path and an exact quote taken from that file.\n"
    "Never invent facts, files or quotes that are not present in the notes."
)
DEMO_PROMPT_VARIABLES = (
    PromptVariable(name="notes_dir", default_value="/data", description="notes directory in /data"),
)
DEMO_PROMPT_MARKER = "The personal notes are mounted read-only in /data."

DEMO_SKILLS: tuple[tuple[str, str, str], ...] = (
    (
        "notes-reading",
        "Read personal notes through read-only filesystem tools and cite exact quotes.",
        "Read notes only through filesystem tools under the notes directory. "
        "Discover files with list_directory or search_files, then read_text_file or "
        "read_multiple_files before citing any content.",
    ),
    (
        "knowledge-graph",
        "Look up existing entities in the memory knowledge graph and respect write approval.",
        "Use search_nodes, open_nodes and read_graph for read-only lookups. "
        "Writing to the graph with create_entities or add_observations requires human "
        "Approval; never assume a write happened before it was approved.",
    ),
)
DEMO_SKILL_VERSION = "1.0.0"
DEMO_SKILL_MARKERS = tuple(body for _, _, body in DEMO_SKILLS)

DEMO_OUTPUT_SCHEMA = NOTES_OUTPUT_SCHEMA

DEMO_PROFILE_YAML = build_profile_yaml(
    agent_id=DEMO_AGENT_ID,
    name="Notes assistant",
    description="Notes assistant that reads personal notes and produces typed reports.",
    prompt={
        "key": DEMO_PROMPT_KEY,
        "label": "latest",
        "variables": {"notes_dir": "/data"},
    },
    skills=[
        {"name": "notes-reading", "label": "latest"},
        {"name": "knowledge-graph", "label": "latest"},
    ],
    output_schema=DEMO_OUTPUT_SCHEMA,
    mcp_servers=["filesystem", "memory"],
    tools=["ask_human"],
)

# Second agent served by its own compose container (AGENT_ID=minimal).
MINIMAL_AGENT_ID = AgentId("minimal")
MINIMAL_PROMPT_KEY = "minimal-base"
MINIMAL_PROMPT_VERSION = "1.0.0"
MINIMAL_PROMPT_MARKER = "MINIMAL_PROMPT_MARKER"
MINIMAL_PROMPT_TEMPLATE = (
    f"{MINIMAL_PROMPT_MARKER}: answer {{{{question}}}} through the final_result tool."
)
MINIMAL_PROMPT_VARIABLES = (
    PromptVariable(name="question", default_value="task", description="question to answer"),
)
MINIMAL_OUTPUT_SCHEMA_MARKER = "MINIMAL_OUTPUT_SCHEMA_MARKER_V1"
MINIMAL_SKILL_NAME = "minimal-skill"
MINIMAL_SKILL_MARKER = "MINIMAL_SKILL_MARKER"
MINIMAL_SKILL_BODY = f"{MINIMAL_SKILL_MARKER}: return the minimal answer schema."
MINIMAL_PROFILE_YAML = build_profile_yaml(
    agent_id=MINIMAL_AGENT_ID,
    name="Minimal schema agent",
    description="MINIMAL_AGENT_CARD_DESCRIPTION: minimal-schema A2A agent.",
    prompt={"key": MINIMAL_PROMPT_KEY, "label": "latest"},
    skills=[{"name": MINIMAL_SKILL_NAME, "label": "latest"}],
    output_schema=MINIMAL_OUTPUT_SCHEMA,
    tools=["search_nodes"],
)

# Operator/coordinator container profile: serves the public loopback API; selects all
# read-only filesystem/memory tools so the notes prompt can discover and read files.
OPERATOR_AGENT_ID = AgentId("operator")
OPERATOR_PROFILE_YAML = build_profile_yaml(
    agent_id=OPERATOR_AGENT_ID,
    name="Operator agent",
    description="Operator agent that publishes the loopback HTTP API and A2A server.",
    prompt={
        "key": DEMO_PROMPT_KEY,
        "label": "latest",
        "variables": {"notes_dir": "/data"},
    },
    skills=[],
    output_schema=NOTES_OUTPUT_SCHEMA,
    tools=[
        "list_directory",
        "directory_tree",
        "search_files",
        "read_text_file",
        "read_multiple_files",
        "get_file_info",
        "search_nodes",
        "open_nodes",
        "read_graph",
        "ask_human",
    ],
)

# Coordinator container profile: selects only the runtime delegate_to_agent Tool (no MCP tools).
COORDINATOR_AGENT_ID = AgentId("coordinator")
COORDINATOR_PROMPT_KEY = "coordinator-base"
COORDINATOR_PROMPT_VERSION = "1.0.0"
COORDINATOR_PROMPT_MARKER = "COORDINATOR_PROMPT_MARKER"
COORDINATOR_PROMPT_TEMPLATE = (
    f"{COORDINATOR_PROMPT_MARKER}: coordinate {{assignment}} by calling "
    "delegate_to_agent(agent_id, task) and returning an aggregated result."
)
COORDINATOR_PROMPT_VARIABLES = (
    PromptVariable(
        name="assignment",
        default_value="delegated tasks",
        description="work coordinated in this Run",
    ),
)
COORDINATOR_OUTPUT_SCHEMA_MARKER = "COORDINATOR_OUTPUT_SCHEMA_MARKER_V1"
COORDINATOR_OUTPUT_SCHEMA: dict[str, JsonValue] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "CoordinatorReport",
    "description": f"{COORDINATOR_OUTPUT_SCHEMA_MARKER}: aggregated delegation result.",
    "type": "object",
    "properties": {
        "delegated_agent_id": {"type": "string", "minLength": 1, "pattern": r"\S"},
        "ok": {"type": "boolean"},
        "child_status": {"type": "string", "minLength": 1, "pattern": r"\S"},
        "child_output": {
            "type": "object",
            "properties": {
                "answer": {"type": "string", "minLength": 1, "pattern": r"\S"},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": ["answer"],
            "additionalProperties": False,
        },
        "error_code": {"type": "string", "minLength": 1, "pattern": r"\S"},
        "summary": {"type": "string", "minLength": 1, "pattern": r"\S"},
    },
    "required": ["delegated_agent_id", "ok", "child_status", "summary"],
    "additionalProperties": False,
}
COORDINATOR_PROFILE_YAML = build_profile_yaml(
    agent_id=COORDINATOR_AGENT_ID,
    name="Coordinator agent",
    description="Coordinator that delegates tasks to other A2A agents via delegate_to_agent.",
    prompt={"key": COORDINATOR_PROMPT_KEY, "label": "latest"},
    skills=[],
    output_schema=COORDINATOR_OUTPUT_SCHEMA,
    tools=["delegate_to_agent"],
)

DEMO_PROFILE_YAMLS: dict[str, str] = {
    DEMO_AGENT_ID: DEMO_PROFILE_YAML,
    MINIMAL_AGENT_ID: MINIMAL_PROFILE_YAML,
    OPERATOR_AGENT_ID: OPERATOR_PROFILE_YAML,
    COORDINATOR_AGENT_ID: COORDINATOR_PROFILE_YAML,
}


@dataclass(frozen=True, slots=True)
class DemoAgentCard:
    """Demo A2A Agent Card published in the Nacos Agent Registry (not Agent Profile)."""

    version: str
    display_name: str
    description: str
    icon_url: str
    provider_name: str
    provider_url: str
    tags: tuple[str, ...]
    documentation_url: str
    skills: tuple[dict[str, object], ...]

    def provider(self) -> dict[str, str]:
        return {"name": self.provider_name, "url": self.provider_url}

    def native_descriptor(
        self,
        agent_name: str,
        *,
        version: str | None = None,
        description: str | None = None,
        skills: Sequence[Mapping[str, object]] | None = None,
        overrides: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        descriptor: dict[str, object] = {
            "name": agent_name,
            "description": self.description if description is None else description,
            "version": version or self.version,
            "iconUrl": self.icon_url,
            "provider": {"organization": self.provider_name, "url": self.provider_url},
            "documentationUrl": self.documentation_url,
            "supportedInterfaces": [
                {
                    "url": f"http://agent-{agent_name}:8001/a2a",
                    "protocolBinding": "JSONRPC",
                    "protocolVersion": "1.0",
                }
            ],
            "capabilities": {"streaming": False, "pushNotifications": False},
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["application/json"],
            "skills": [dict(skill) for skill in (self.skills if skills is None else tuple(skills))],
        }
        if overrides:
            descriptor.update(dict(overrides))
        return descriptor


DEMO_AGENT_CARDS: dict[str, DemoAgentCard] = {
    OPERATOR_AGENT_ID: DemoAgentCard(
        version="1.0.0",
        display_name="Operator agent",
        description="Operator agent that publishes the loopback HTTP API and A2A server.",
        icon_url="https://agent-runtime.example/icons/operator.svg",
        provider_name="Agent Runtime",
        provider_url="https://agent-runtime.example",
        tags=("operator", "api"),
        documentation_url="https://agent-runtime.example/docs/operator",
        skills=(
            {
                "id": "operator",
                "name": "Operator coordination",
                "description": "Accept public API tasks and coordinate agent runs.",
                "tags": ["operator", "coordination"],
                "examples": ["Submit a notes report task through the operator API."],
            },
        ),
    ),
    DEMO_AGENT_ID: DemoAgentCard(
        version="1.0.0",
        display_name="Notes assistant",
        description="Notes assistant that reads personal notes and produces typed reports.",
        icon_url="https://agent-runtime.example/icons/default.svg",
        provider_name="Agent Runtime",
        provider_url="https://agent-runtime.example",
        tags=("notes", "assistant"),
        documentation_url="https://agent-runtime.example/docs/default",
        skills=(
            {
                "id": "notes-report",
                "name": "Notes report",
                "description": "Produce a typed NotesReport from personal notes.",
                "tags": ["notes", "report"],
                "examples": ["Read the notes in /data and build the notes report."],
            },
            {
                "id": "knowledge-graph",
                "name": "Knowledge graph lookup",
                "description": "Look up entities in the memory knowledge graph.",
                "tags": ["memory", "knowledge-graph"],
                "examples": ["Search the memory graph for books mentioned in notes."],
            },
        ),
    ),
    MINIMAL_AGENT_ID: DemoAgentCard(
        version="1.0.0",
        display_name="Minimal schema agent",
        description="MINIMAL_AGENT_CARD_DESCRIPTION: minimal-schema A2A agent.",
        icon_url="https://agent-runtime.example/icons/minimal.svg",
        provider_name="Agent Runtime",
        provider_url="https://agent-runtime.example",
        tags=("minimal", "schema"),
        documentation_url="https://agent-runtime.example/docs/minimal",
        skills=(
            {
                "id": "minimal",
                "name": "Minimal answers",
                "description": "Answer questions using the minimal output schema.",
                "tags": ["minimal", "schema"],
                "examples": ["MINIMAL_OUTPUT: answer through the A2A server."],
            },
        ),
    ),
    COORDINATOR_AGENT_ID: DemoAgentCard(
        version="1.0.0",
        display_name="Coordinator agent",
        description="Coordinator that delegates tasks to other A2A agents via delegate_to_agent.",
        icon_url="https://agent-runtime.example/icons/coordinator.svg",
        provider_name="Agent Runtime",
        provider_url="https://agent-runtime.example",
        tags=("coordinator", "delegation"),
        documentation_url="https://agent-runtime.example/docs/coordinator",
        skills=(
            {
                "id": "coordinate",
                "name": "Task coordination",
                "description": "Delegate tasks to target A2A agents and aggregate results.",
                "tags": ["coordinator", "delegation"],
                "examples": ["Delegate a MINIMAL_OUTPUT task to the minimal agent."],
            },
        ),
    ),
}


def demo_skill_markdown(
    name: str, description: str, body: str, version: str = DEMO_SKILL_VERSION
) -> str:
    """Render a SKILL.md with the Agent Skills YAML frontmatter expected by Nacos."""
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        f"version: {version}\n"
        "---\n\n"
        f"# {name}\n\n"
        f"{body}\n"
    )
