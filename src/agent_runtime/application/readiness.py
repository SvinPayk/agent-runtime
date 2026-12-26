"""Readiness aggregation over per-dependency probes."""

import asyncio
from collections.abc import Mapping

from agent_runtime.application.ports import DependencyProbe


class CompositeReadinessProbe:
    """Runs named dependency probes concurrently; any exception means unavailable."""

    def __init__(self, probes: Mapping[str, DependencyProbe]) -> None:
        self._probes = dict(probes)

    async def check(self) -> dict[str, bool]:
        """Return named readiness checks, preserving probe order."""
        names = list(self._probes)
        results = await asyncio.gather(
            *(self._probes[name].check() for name in names),
            return_exceptions=True,
        )
        return {name: result is True for name, result in zip(names, results, strict=True)}
