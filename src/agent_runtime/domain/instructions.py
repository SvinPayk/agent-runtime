"""Pure deterministic composition of Run instructions from a Prompt and ordered Skills."""

import re
from collections.abc import Mapping, Sequence

_PLACEHOLDER_PATTERN = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*\}\}")


class PromptVariableError(ValueError):
    """Raised when a Prompt template references a variable without a usable value."""


def render_prompt_template(
    template: str,
    *,
    variables: Mapping[str, str],
    defaults: Mapping[str, str] | None = None,
) -> str:
    """Substitute `{{name}}` placeholders from profile variables or Prompt defaults."""
    resolved_defaults = defaults or {}

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in variables:
            return variables[name]
        default = resolved_defaults.get(name)
        if default is not None and default != "":
            return default
        raise PromptVariableError(f"Prompt variable '{name}' has no value and no non-empty default")

    return _PLACEHOLDER_PATTERN.sub(replace, template)


def compose_instructions(prompt: str, skills: Sequence[str]) -> str:
    """Build final instructions: base Prompt first, then Skills in declared order."""
    parts = [part.strip() for part in (prompt, *skills) if part.strip()]
    return "\n\n".join(parts)
