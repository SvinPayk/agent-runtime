"""Agent Runtime package."""

from agent_runtime.infrastructure.logging import configure_structlog

__version__ = "0.1.0"

# Route structlog events through stdlib logging as soon as the package is imported so every
# module-level structlog logger is visible to process handlers and pytest's caplog.
configure_structlog()
