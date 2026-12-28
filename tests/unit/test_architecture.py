"""Architecture guard: domain and application must stay free of I/O frameworks."""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "agent_runtime"
CORE_PACKAGES = ("domain", "application")
FORBIDDEN_TOP_LEVEL = {
    "a2a",
    "alembic",
    "asyncpg",
    "fastapi",
    "httpx",
    "infrastructure",
    "opentelemetry",
    "pydantic_ai",
    "pydantic_settings",
    "sqlalchemy",
    "starlette",
    "uvicorn",
}
FORBIDDEN_AGENT_RUNTIME_SUBMODULES = {"infrastructure", "api", "composition", "cli"}


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            modules.add(node.module)
    return modules


def _is_forbidden(module: str) -> bool:
    if module.split(".", 1)[0] in FORBIDDEN_TOP_LEVEL:
        return True
    if module.startswith("agent_runtime."):
        submodule = module.split(".")[1]
        return submodule in FORBIDDEN_AGENT_RUNTIME_SUBMODULES
    return False


def test_domain_and_application_do_not_import_io_or_outer_layers() -> None:
    offenders: list[str] = []
    for package in CORE_PACKAGES:
        for path in sorted((SRC / package).rglob("*.py")):
            for module in _imported_modules(path):
                if _is_forbidden(module):
                    offenders.append(f"{path.relative_to(SRC)} imports {module}")

    assert offenders == []


def test_core_does_not_hardcode_scenario_mcp_server_names() -> None:
    forbidden_literals = {"filesystem", "memory"}
    offenders: list[str] = []
    for package in CORE_PACKAGES:
        for path in sorted((SRC / package).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and node.value in forbidden_literals
                ):
                    offenders.append(f"{path.relative_to(SRC)} hardcodes {node.value!r}")

    assert offenders == []
