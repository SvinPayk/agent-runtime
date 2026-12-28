"""Framework-free tracing port used by application services and the composition root."""

from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime
from typing import Protocol

from agent_runtime.domain.runs import RunId

type TraceValue = str | int | float | bool
type TraceAttributes = Mapping[str, TraceValue]


class Span(Protocol):
    """Handle for annotating one recording trace span."""

    def set_attributes(self, attributes: TraceAttributes) -> None:
        """Attach attributes to the span."""
        ...


class Tracing(Protocol):
    """Emits trace spans; every method is a safe no-op when tracing is disabled."""

    def span(
        self,
        name: str,
        *,
        attributes: TraceAttributes | None = None,
        trace_key: RunId | None = None,
        root: bool = False,
    ) -> AbstractContextManager[Span]:
        """Open a context-managed span around the wrapped operation.

        ``trace_key`` groups spans into one deterministic trace. ``root=True`` marks the
        span as the real trace root so Langfuse can render the whole trace tree under it.
        """
        ...

    def record_span(
        self,
        name: str,
        *,
        attributes: TraceAttributes,
        start_time: datetime,
        end_time: datetime,
        trace_key: RunId | None = None,
    ) -> None:
        """Record an already-finished span with explicit timestamps."""
        ...

    def annotate_current_span(self, attributes: TraceAttributes) -> None:
        """Attach attributes to the currently active recording span."""
        ...


class NoopSpan:
    """Span handle that ignores every annotation."""

    def set_attributes(self, attributes: TraceAttributes) -> None:
        del attributes


NOOP_SPAN: Span = NoopSpan()


class NullTracing:
    """Tracing implementation used when Langfuse tracing is disabled or unconfigured."""

    def span(
        self,
        name: str,
        *,
        attributes: TraceAttributes | None = None,
        trace_key: RunId | None = None,
        root: bool = False,
    ) -> AbstractContextManager[Span]:
        """Open a no-op span context around the wrapped operation."""
        del name, attributes, trace_key, root
        return nullcontext(NOOP_SPAN)

    def record_span(
        self,
        name: str,
        *,
        attributes: TraceAttributes,
        start_time: datetime,
        end_time: datetime,
        trace_key: RunId | None = None,
    ) -> None:
        """Ignore an already-finished span."""
        del name, attributes, start_time, end_time, trace_key

    def annotate_current_span(self, attributes: TraceAttributes) -> None:
        """Ignore annotations for the currently active span."""
        del attributes


NULL_TRACING: Tracing = NullTracing()
