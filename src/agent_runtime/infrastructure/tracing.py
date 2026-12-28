"""OpenTelemetry/Langfuse tracing adapter and factory."""

import base64
import hashlib
import logging
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime

from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.id_generator import IdGenerator, RandomIdGenerator
from opentelemetry.trace import (
    NonRecordingSpan,
    Span,
    SpanContext,
    TraceFlags,
    get_current_span,
    set_span_in_context,
)
from pydantic_ai.models.instrumented import InstrumentationSettings

from agent_runtime import __version__
from agent_runtime.application.tracing import (
    NULL_TRACING,
    TraceAttributes,
    Tracing,
)
from agent_runtime.application.tracing import Span as TraceSpan
from agent_runtime.domain.runs import RunId
from agent_runtime.infrastructure.config import Settings

logger = logging.getLogger(__name__)

_SERVICE_NAME = "agent-runtime"
_TRACER_NAME = "agent-runtime"

_forced_trace_id: ContextVar[int | None] = ContextVar("agent_runtime_forced_trace_id", default=None)
_forced_span_id: ContextVar[int | None] = ContextVar("agent_runtime_forced_span_id", default=None)
_RANDOM_IDS = RandomIdGenerator()


class RunTraceIdGenerator(IdGenerator):
    """Use a Run's deterministic ids for its root span and random ids for child spans."""

    def generate_trace_id(self) -> int:
        """Return the forced trace id for a Run root span, or a random id otherwise."""
        forced = _forced_trace_id.get()
        return forced if forced is not None else _RANDOM_IDS.generate_trace_id()

    def generate_span_id(self) -> int:
        """Return the forced span id for a Run root span, or a random id otherwise."""
        forced = _forced_span_id.get()
        return forced if forced is not None else _RANDOM_IDS.generate_span_id()


def langfuse_otlp_endpoint(host: str) -> str:
    """Return the Langfuse Cloud OTLP/HTTP traces endpoint for a base host."""
    return f"{host.strip().rstrip('/')}/api/public/otel/v1/traces"


def langfuse_otlp_headers(public_key: str, secret_key: str) -> dict[str, str]:
    """Return Langfuse OTLP/HTTP auth and real-time ingestion headers."""
    token = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode("ascii")
    return {
        "Authorization": f"Basic {token}",
        "x-langfuse-ingestion-version": "4",
    }


def _trace_digest(trace_key: str) -> bytes:
    return hashlib.sha256(f"{_SERVICE_NAME}:{trace_key}".encode()).digest()


def _trace_ids(trace_key: str) -> tuple[int, int]:
    digest = _trace_digest(trace_key)
    return (
        int.from_bytes(digest[:16], "big") or 1,
        int.from_bytes(digest[16:24], "big") or 1,
    )


def _trace_id_int(trace_key: str) -> int:
    return _trace_ids(trace_key)[0]


def trace_id_for_run(run_id: RunId) -> str:
    """Return the deterministic 32-hex OTel trace id for a Run id."""
    return f"{_trace_id_int(run_id):032x}"


def derive_trace_context(trace_key: str) -> Context:
    """Build an OTel context parented to the deterministic root span of a Run trace."""
    trace_id, root_span_id = _trace_ids(trace_key)
    parent = SpanContext(
        trace_id=trace_id,
        span_id=root_span_id,
        is_remote=True,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )
    return set_span_in_context(NonRecordingSpan(parent))


def _unix_nanos(moment: datetime) -> int:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(moment.timestamp() * 1_000_000_000)


class _NoopSpanHandle:
    """Span handle that ignores annotations after a failed span start."""

    def set_attributes(self, attributes: TraceAttributes) -> None:
        del attributes


_NOOP_HANDLE = _NoopSpanHandle()


class _SpanHandle:
    """Guarded wrapper around an OTel span that never raises into application code."""

    def __init__(self, span: Span, *, name: str) -> None:
        self._span = span
        self._name = name

    def set_attributes(self, attributes: TraceAttributes) -> None:
        if not self._span.is_recording():
            return
        try:
            self._span.set_attributes(dict(attributes))
        except Exception:
            logger.warning("tracing_set_attributes_failed", extra={"span_name": self._name})


class OpenTelemetryTracing:
    """Tracing adapter emitting OTel spans from an injected TracerProvider."""

    def __init__(self, *, tracer_provider: TracerProvider) -> None:
        if not isinstance(tracer_provider.id_generator, RunTraceIdGenerator):
            tracer_provider.id_generator = RunTraceIdGenerator()
        self._tracer = tracer_provider.get_tracer(_TRACER_NAME, __version__)
        self._root_traces: set[str] = set()

    def span(
        self,
        name: str,
        *,
        attributes: TraceAttributes | None = None,
        trace_key: str | None = None,
        root: bool = False,
    ) -> AbstractContextManager[TraceSpan]:
        """Open a recording span around the wrapped operation without raising into it."""
        return self._span_context(name, attributes=attributes, trace_key=trace_key, root=root)

    @contextmanager
    def _span_context(
        self,
        name: str,
        *,
        attributes: TraceAttributes | None,
        trace_key: str | None,
        root: bool,
    ) -> Generator[TraceSpan]:
        use_root = root and trace_key is not None and trace_key not in self._root_traces
        tokens: tuple[Token[int | None], Token[int | None]] | None = None
        try:
            if use_root:
                assert trace_key is not None
                trace_id, root_span_id = _trace_ids(trace_key)
                tokens = (_forced_trace_id.set(trace_id), _forced_span_id.set(root_span_id))
                context: Context | None = Context()
            else:
                context = derive_trace_context(trace_key) if trace_key is not None else None
            try:
                manager = self._tracer.start_as_current_span(
                    name,
                    attributes=dict(attributes) if attributes is not None else None,
                    context=context,
                    record_exception=False,
                    set_status_on_exception=False,
                )
                span = manager.__enter__()
            finally:
                if tokens is not None:
                    _forced_trace_id.reset(tokens[0])
                    _forced_span_id.reset(tokens[1])
        except Exception:
            logger.warning("tracing_span_start_failed", extra={"span_name": name})
            yield _NOOP_HANDLE
            return
        if use_root and trace_key is not None:
            self._root_traces.add(trace_key)
        try:
            yield _SpanHandle(span, name=name)
        except BaseException as exc:
            try:
                manager.__exit__(type(exc), exc, exc.__traceback__)
            except Exception:
                logger.warning("tracing_span_finish_failed", extra={"span_name": name})
            raise
        else:
            try:
                manager.__exit__(None, None, None)
            except Exception:
                logger.warning("tracing_span_finish_failed", extra={"span_name": name})

    def record_span(
        self,
        name: str,
        *,
        attributes: TraceAttributes,
        start_time: datetime,
        end_time: datetime,
        trace_key: str | None = None,
    ) -> None:
        """Record an already-finished span with explicit timestamps, never raising."""
        try:
            context = derive_trace_context(trace_key) if trace_key is not None else None
            start_ns = _unix_nanos(start_time)
            end_ns = max(start_ns, _unix_nanos(end_time))
            span = self._tracer.start_span(
                name,
                context=context,
                attributes=dict(attributes),
                start_time=start_ns,
                record_exception=False,
                set_status_on_exception=False,
            )
            try:
                span.end(end_time=end_ns)
            except Exception:
                logger.warning("tracing_record_span_failed", extra={"span_name": name})
        except Exception:
            logger.warning("tracing_record_span_failed", extra={"span_name": name})

    def annotate_current_span(self, attributes: TraceAttributes) -> None:
        """Attach attributes to the active recording span, ignoring disabled/failed spans."""
        try:
            span = get_current_span()
            if span.is_recording():
                span.set_attributes(dict(attributes))
        except Exception:
            logger.warning("tracing_annotate_failed")


@dataclass(slots=True)
class TracingRuntime:
    """Tracing handles wired into the runtime and shut down with the app lifespan."""

    tracing: Tracing
    instrumentation_settings: InstrumentationSettings | None
    tracer_provider: TracerProvider | None = None

    @property
    def enabled(self) -> bool:
        """Whether spans are exported to Langfuse."""
        return self.tracer_provider is not None and self.instrumentation_settings is not None

    def shutdown(self, timeout_millis: int = 3000) -> None:
        """Flush pending spans and stop the provider without raising."""
        provider = self.tracer_provider
        if provider is None:
            return
        try:
            provider.force_flush(timeout_millis)
        except Exception:
            logger.warning("tracing_flush_failed")
        try:
            provider.shutdown()
        except Exception:
            logger.warning("tracing_shutdown_failed")


DEFAULT_BATCH_SCHEDULE_DELAY_MILLIS = 1000


def build_tracing(
    settings: Settings,
    *,
    span_exporter: SpanExporter | None = None,
    tracer_provider: TracerProvider | None = None,
    meter_provider: MeterProvider | None = None,
    batch_schedule_delay_millis: int = DEFAULT_BATCH_SCHEDULE_DELAY_MILLIS,
) -> TracingRuntime:
    """Build the tracing runtime; disabled, invalid or incomplete config degrades to no-op.

    ``batch_schedule_delay_millis`` is the BatchSpanProcessor export cadence; production uses
    ADR 0016's 1 s default and tests may set a lower value for deterministic export checks.
    """
    if not settings.langfuse_tracing_active:
        if settings.langfuse_tracing_enabled:
            if not settings.langfuse_host_valid:
                logger.warning("langfuse_tracing_disabled_invalid_host")
            missing = _missing_langfuse_fields(settings)
            if missing:
                logger.warning(
                    "langfuse_tracing_disabled_missing_config",
                    extra={"missing": missing},
                )
        return TracingRuntime(tracing=NULL_TRACING, instrumentation_settings=None)
    provider = tracer_provider
    created_provider = False
    try:
        if provider is None:
            provider = TracerProvider(
                resource=Resource.create(
                    {"service.name": _SERVICE_NAME, "service.version": __version__}
                ),
                id_generator=RunTraceIdGenerator(),
            )
            created_provider = True
            if span_exporter is not None:
                exporter: SpanExporter = span_exporter
            else:
                exporter = OTLPSpanExporter(
                    endpoint=langfuse_otlp_endpoint(settings.langfuse_host),
                    headers=langfuse_otlp_headers(
                        settings.langfuse_public_key.get_secret_value().strip(),
                        settings.langfuse_secret_key.get_secret_value().strip(),
                    ),
                    timeout=5.0,
                )
            provider.add_span_processor(
                BatchSpanProcessor(
                    exporter,
                    max_queue_size=2048,
                    schedule_delay_millis=batch_schedule_delay_millis,
                    max_export_batch_size=256,
                    export_timeout_millis=5000,
                )
            )
        capture_content = settings.langfuse_capture_content
        instrumentation_settings = InstrumentationSettings(
            tracer_provider=provider,
            meter_provider=meter_provider if meter_provider is not None else MeterProvider(),
            include_content=capture_content,
            include_binary_content=capture_content,
            include_message_history=capture_content,
            include_model_request_parameters=False,
            span_metadata_keys=("run_id", "task_id"),
        )
        return TracingRuntime(
            tracing=OpenTelemetryTracing(tracer_provider=provider),
            instrumentation_settings=instrumentation_settings,
            tracer_provider=provider,
        )
    except Exception:
        logger.warning("langfuse_tracing_disabled_setup_failed")
        if created_provider and provider is not None:
            try:
                provider.shutdown()
            except Exception:
                logger.warning("tracing_shutdown_failed")
        return TracingRuntime(tracing=NULL_TRACING, instrumentation_settings=None)


def _missing_langfuse_fields(settings: Settings) -> list[str]:
    missing: list[str] = []
    if not settings.langfuse_host:
        missing.append("LANGFUSE_HOST")
    if not settings.langfuse_public_key.get_secret_value().strip():
        missing.append("LANGFUSE_PUBLIC_KEY")
    if not settings.langfuse_secret_key.get_secret_value().strip():
        missing.append("LANGFUSE_SECRET_KEY")
    return missing
