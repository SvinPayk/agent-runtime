"""Test-only prompts, skills, profiles and snapshots (never imported by production code).

Demo notes fixtures are seeded into the real Nacos by e2e tests; the guide documents how an
operator enters the same content in Nacos. Unit tests use scenario-neutral marker fixtures.
"""

from agent_runtime.domain.agent_config import (
    AgentId,
    ProfileSnapshot,
    PromptSnapshot,
    PromptVariable,
    SkillSnapshot,
    sha256_text,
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
TEST_PROFILE_YAML = """\
id: default
name: Unit test agent
prompt:
  key: unit-prompt
  label: latest
  variables:
    notes_dir: /data
skills:
  - name: unit-skill-a
    label: latest
  - name: unit-skill-b
    label: latest
"""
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
) -> ProfileSnapshot:
    """Build a deterministic test ProfileSnapshot stored on test Runs."""
    skill_names = (TEST_SKILL_A_NAME, TEST_SKILL_B_NAME)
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
    )


# --- Demo notes fixtures (seeded into real Nacos by e2e tests and described in GUIDE.md) ---

DEMO_AGENT_ID = "default"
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

DEMO_PROFILE_YAML = """\
id: default
name: Notes assistant
prompt:
  key: notes-base
  label: latest
  variables:
    notes_dir: /data
skills:
  - name: notes-reading
    label: latest
  - name: knowledge-graph
    label: latest
"""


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
