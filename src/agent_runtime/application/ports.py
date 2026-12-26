"""Ports (Protocols) that infrastructure adapters implement for the application layer."""

from typing import Protocol


class ReadinessProbe(Protocol):
    """Checks whether a runtime dependency is currently reachable and usable."""

    async def check(self) -> bool:
        """Return True when the dependency is available."""
        ...
