"""OpenTelemetry/Langfuse tracing adapter and factory."""

import base64
import copy
import hashlib
from collections import OrderedDict
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

import structlog
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Tracer, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.id_generator import IdGenerator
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
    NOOP_SPAN,
    NULL_TRACING,
    TraceAttributes,
    Tracing,
)
from agent_runtime.application.tracing import Span as TraceSpan
from agent_runtime.domain.runs import RunId
from agent_runtime.infrastructure.config import Settings

logger = structlog.get_logger(__name__)

_SERVICE_NAME = "agent-runtime"
_TRACER_NAME = "agent-runtime"
_MAX_TRACKED_ROOT_KEYS = 1024


@dataclass(frozen=True, slots=True)
class TraceIds:
    """Deterministic OTel ids derived from a Run trace key."""

    trace_id: int
    root_span_id: int


class _FixedIdGenerator(IdGenerator):
    """One-shot IdGenerator that yields the deterministic root span ids explicitly."""

    def __init__(self, ids: TraceIds) -> None:
        self._ids = ids

    def generate_trace_id(self) -> int:
        return self._ids.trace_id

    def generate_span_id(self) -> int:
        return self._ids.root_span_id


class _BoundedRootKeys:
    """Bounded insertion-ordered set of trace keys that already emitted their root span."""

    def __init__(self, max_size: int = _MAX_TRACKED_ROOT_KEYS) -> None:
        self._keys: OrderedDict[RunId, None] = OrderedDict()
        self._max_size = max_size

    def contains(self, key: RunId) -> bool:
        return key in self._keys

    def add(self, key: RunId) -> None:
        self._keys[key] = None
        self._keys.move_to_end(key)
        while len(self._keys) > self._max_size:
            self._keys.popitem(last=False)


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


def _trace_digest(trace_key: RunId) -> bytes:
    return hashlib.sha256(f"{_SERVICE_NAME}:{trace_key}".encode()).digest()


def _trace_ids(trace_key: RunId) -> TraceIds:
    digest = _trace_digest(trace_key)
    return TraceIds(
        trace_id=int.from_bytes(digest[:16], "big") or 1,
        root_span_id=int.from_bytes(digest[16:24], "big") or 1,
    )


def trace_id_for_run(run_id: RunId) -> str:
    """Return the deterministic 32-hex OTel trace id for a Run id."""
    return f"{_trace_ids(run_id).trace_id:032x}"


def derive_trace_context(trace_key: RunId) -> Context:
    """Build an OTel context parented to the deterministic root span of a Run trace."""
    ids = _trace_ids(trace_key)
    parent = SpanContext(
        trace_id=ids.trace_id,
        span_id=ids.root_span_id,
        is_remote=True,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )
    return set_span_in_context(NonRecordingSpan(parent))


def _unix_nanos(moment: datetime) -> int:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(moment.timestamp() * 1_000_000_000)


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
        except Exception as exc:
            logger.warning(
                "tracing_set_attributes_failed",
                span_name=self._name,
                error_type=type(exc).__name__,
            )


class OpenTelemetryTracing:
    """Tracing adapter emitting OTel spans from an injected TracerProvider."""

    def __init__(self, *, tracer_provider: TracerProvider) -> None:
        self._tracer = cast(Tracer, tracer_provider.get_tracer(_TRACER_NAME, __version__))
        self._root_keys = _BoundedRootKeys()

    def span(
        self,
        name: str,
        *,
        attributes: TraceAttributes | None = None,
        trace_key: RunId | None = None,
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
        trace_key: RunId | None,
        root: bool,
    ) -> Generator[TraceSpan]:
        use_root = root and trace_key is not None and not self._root_keys.contains(trace_key)
        try:
            tracer = self._tracer
            if use_root:
                assert trace_key is not None
                tracer = copy.copy(self._tracer)
                tracer.id_generator = _FixedIdGenerator(_trace_ids(trace_key))
                context: Context | None = Context()
            else:
                context = derive_trace_context(trace_key) if trace_key is not None else None
            manager = tracer.start_as_current_span(
                name,
                attributes=dict(attributes) if attributes is not None else None,
                context=context,
                record_exception=False,
                set_status_on_exception=False,
            )
            span = manager.__enter__()
        except Exception as exc:
            logger.warning(
                "tracing_span_start_failed", span_name=name, error_type=type(exc).__name__
            )
            yield NOOP_SPAN
            return
        if use_root and trace_key is not None:
            self._root_keys.add(trace_key)
        try:
            yield _SpanHandle(span, name=name)
        except BaseException as exc:
            try:
                manager.__exit__(type(exc), exc, exc.__traceback__)
            except Exception as finish_exc:
                logger.warning(
                    "tracing_span_finish_failed",
                    span_name=name,
                    error_type=type(finish_exc).__name__,
                )
            raise
        else:
            try:
                manager.__exit__(None, None, None)
            except Exception as finish_exc:
                logger.warning(
                    "tracing_span_finish_failed",
                    span_name=name,
                    error_type=type(finish_exc).__name__,
                )

    def record_span(
        self,
        name: str,
        *,
        attributes: TraceAttributes,
        start_time: datetime,
        end_time: datetime,
        trace_key: RunId | None = None,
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
            except Exception as exc:
                logger.warning(
                    "tracing_record_span_failed",
                    span_name=name,
                    error_type=type(exc).__name__,
                )
        except Exception as exc:
            logger.warning(
                "tracing_record_span_failed",
                span_name=name,
                error_type=type(exc).__name__,
            )

    def annotate_current_span(self, attributes: TraceAttributes) -> None:
        """Attach attributes to the active recording span, ignoring disabled/failed spans."""
        try:
            span = get_current_span()
            if span.is_recording():
                span.set_attributes(dict(attributes))
        except Exception as exc:
            logger.warning("tracing_annotate_failed", error_type=type(exc).__name__)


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
        except Exception as exc:
            logger.warning("tracing_flush_failed", error_type=type(exc).__name__)
        try:
            provider.shutdown()
        except Exception as exc:
            logger.warning("tracing_shutdown_failed", error_type=type(exc).__name__)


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
                    missing=missing,
                )
        return TracingRuntime(tracing=NULL_TRACING, instrumentation_settings=None)
    provider = tracer_provider
    created_provider = False
    try:
        if provider is None:
            provider = TracerProvider(
                resource=Resource.create(
                    {"service.name": _SERVICE_NAME, "service.version": __version__}
                )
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
    except Exception as exc:
        logger.warning("langfuse_tracing_disabled_setup_failed", error_type=type(exc).__name__)
        if created_provider and provider is not None:
            try:
                provider.shutdown()
            except Exception as shutdown_exc:
                logger.warning("tracing_shutdown_failed", error_type=type(shutdown_exc).__name__)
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
