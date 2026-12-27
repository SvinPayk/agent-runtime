"""Architecture guard: production paths must not contain instructions, prompts or notes_agent."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_PATHS = ("src", "config", "examples")
FORBIDDEN_MARKERS = (
    "notes_agent",
    "NOTES_AGENT_INSTRUCTIONS",
    "You are the Agent Runtime notes assistant",
    "The personal notes are mounted read-only",
    "return a NotesReport through the final_result tool",
    "Never invent facts, files or quotes",
    "UNIT_PROMPT_MARKER_V1",
    "UNIT_SKILL_A_MARKER",
    "notes-base",
    "notes-reading",
    "knowledge-graph",
)
PROMPT_FILE_SUFFIXES = (".md", ".prompt", ".txt", ".j2", ".jinja", ".jinja2")


def _production_files() -> list[Path]:
    files: list[Path] = []
    for relative in PRODUCTION_PATHS:
        root = REPO_ROOT / relative
        if root.exists():
            files.extend(
                path
                for path in root.rglob("*")
                if path.is_file() and "__pycache__" not in path.parts
            )
    return sorted(files)


def test_production_paths_contain_no_instruction_texts_or_notes_agent_wiring() -> None:
    offenders: list[str] = []
    for path in _production_files():
        if path.suffix.lower() in PROMPT_FILE_SUFFIXES:
            offenders.append(f"{path.relative_to(REPO_ROOT)} is a prompt/instruction file")
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for marker in FORBIDDEN_MARKERS:
            if marker in text:
                offenders.append(
                    f"{path.relative_to(REPO_ROOT)} contains forbidden marker {marker!r}"
                )

    assert offenders == []


def test_production_paths_exist_and_are_scanned() -> None:
    files = _production_files()

    assert any(path.parts[-4:-2] == ("src", "agent_runtime") for path in files)
    assert any(path.name == "tools.yaml" for path in files)


def test_production_paths_do_not_reference_removed_notes_report_output() -> None:
    legacy_markers = ("NotesReport", "ReportSource", "domain.reports", "domain/reports")
    offenders: list[str] = []
    for path in _production_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        for marker in legacy_markers:
            if marker in text:
                offenders.append(f"{path.relative_to(REPO_ROOT)} contains {marker!r}")

    assert offenders == []
    assert not (REPO_ROOT / "src" / "agent_runtime" / "domain" / "reports.py").exists()
