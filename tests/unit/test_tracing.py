"""Deterministic tracing tests: OTel adapter, spans, content suppression and failure isolation."""

import asyncio
import base64
import logging
import threading
import time
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanContext
from pydantic import SecretStr
from pydantic_ai import ModelResponse, RunContext, ToolCallPart
from pydantic_ai.messages import ModelMessage, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset
from pydantic_ai.usage import RequestUsage
from tests.support.fakes import (
    FakeClock,
    FakeConfigSource,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryLedgerRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
    make_keyed_draft,
    make_test_resolver,
)
from tests.support.fixtures import TEST_OUTPUT_SCHEMA, assert_valid_output
from tests.support.llm_stub import REPORT_ARGS

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ledger_service import LedgerService
from agent_runtime.application.ports import (
    AgentOutcome,
    AgentPausedOutcome,
    AgentResume,
    AgentTask,
    DeferredCallDecision,
    DeferredDecision,
)
from agent_runtime.application.run_service import RunService
from agent_runtime.application.tool_gate import ToolGate
from agent_runtime.application.tracing import NULL_TRACING, NullTracing
from agent_runtime.domain.agent_config import AgentId, ModelConfig
from agent_runtime.domain.budgets import RunBudget, RunUsage
from agent_runtime.domain.hitl import HitlKind, HitlStatus
from agent_runtime.domain.json import JsonValue
from agent_runtime.domain.ledger import VerificationOutcome, VerificationResult
from agent_runtime.domain.runs import IdempotencyKey, RunId, RunStatus
from agent_runtime.domain.tools import (
    PolicyDecision,
    PolicyEngine,
    RiskTier,
    ToolRegistry,
    ToolSelection,
    ToolSpec,
)
from agent_runtime.infrastructure.agent_runner import PydanticAIAgentRunner
from agent_runtime.infrastructure.config import Settings
from agent_runtime.infrastructure.tool_gate_toolset import AgentRunDeps, wrap_with_gate
from agent_runtime.infrastructure.tracing import (
    OpenTelemetryTracing,
    TracingRuntime,
    build_tracing,
    langfuse_otlp_endpoint,
    langfuse_otlp_headers,
    trace_id_for_run,
)

_DEFAULT_PUBLIC_KEY = SecretStr("pk-lf-test")
_DEFAULT_SECRET_KEY = SecretStr("sk-lf-test")


def _settings(
    *,
    langfuse_tracing_enabled: bool = True,
    langfuse_host: str = "https://cloud.langfuse.com",
    langfuse_public_key: SecretStr = _DEFAULT_PUBLIC_KEY,
    langfuse_secret_key: SecretStr = _DEFAULT_SECRET_KEY,
    langfuse_capture_content: bool = False,
) -> Settings:
    return Settings(
        postgres_user="agent_runtime",
        postgres_password=SecretStr("test-password"),
        postgres_app_user="agent_runtime_app",
        postgres_app_password=SecretStr("test-app-password"),
        postgres_db="agent_runtime",
        nacos_password=SecretStr("test-nacos-password"),
        langfuse_tracing_enabled=langfuse_tracing_enabled,
        langfuse_host=langfuse_host,
        langfuse_public_key=langfuse_public_key,
        langfuse_secret_key=langfuse_secret_key,
        langfuse_capture_content=langfuse_capture_content,
    )


def _span_context(span: ReadableSpan) -> SpanContext:
    assert span.context is not None
    return span.context


def _settings_missing(field: str) -> Settings:
    if field == "langfuse_host":
        return _settings(langfuse_host="")
    if field == "langfuse_public_key":
        return _settings(langfuse_public_key=SecretStr(""))
    assert field == "langfuse_secret_key"
    return _settings(langfuse_secret_key=SecretStr("   "))


def _disabled_settings() -> Settings:
    return _settings(
        langfuse_tracing_enabled=False,
        langfuse_host="",
        langfuse_public_key=SecretStr(""),
        langfuse_secret_key=SecretStr(""),
    )


def test_tracing_disabled_by_default_creates_no_provider_or_instrumentation() -> None:
    settings = _disabled_settings()

    runtime = build_tracing(settings)

    assert runtime.enabled is False
    assert runtime.instrumentation_settings is None
    assert runtime.tracer_provider is None
    assert isinstance(runtime.tracing, NullTracing)
    assert runtime.tracing is NULL_TRACING


@pytest.mark.parametrize(
    "field",
    ["langfuse_host", "langfuse_public_key", "langfuse_secret_key"],
)
def test_enabled_tracing_with_missing_keys_gracefully_disables(
    caplog: pytest.LogCaptureFixture, field: str
) -> None:
    settings = _settings_missing(field)

    with caplog.at_level(logging.WARNING, logger="agent_runtime.infrastructure.tracing"):
        runtime = build_tracing(settings)

    assert runtime.enabled is False
    assert runtime.instrumentation_settings is None
    assert runtime.tracer_provider is None
    assert runtime.tracing is NULL_TRACING
    assert "langfuse_tracing_disabled_missing_config" in caplog.text
    assert "pk-lf-test" not in caplog.text
    assert "sk-lf-test" not in caplog.text


def _in_memory_provider() -> tuple[TracerProvider, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def test_langfuse_otlp_endpoint_appends_signal_path() -> None:
    assert (
        langfuse_otlp_endpoint("https://cloud.langfuse.com/")
        == "https://cloud.langfuse.com/api/public/otel/v1/traces"
    )
    assert (
        langfuse_otlp_endpoint("  https://us.cloud.langfuse.com  ")
        == "https://us.cloud.langfuse.com/api/public/otel/v1/traces"
    )


def test_langfuse_otlp_headers_use_basic_auth_and_ingestion_version() -> None:
    headers = langfuse_otlp_headers("pk-lf-test", "sk-lf-test")

    scheme, token = headers["Authorization"].split(" ", 1)
    assert scheme == "Basic"
    assert base64.b64decode(token).decode("ascii") == "pk-lf-test:sk-lf-test"
    assert headers["x-langfuse-ingestion-version"] == "4"


def test_trace_id_for_run_is_deterministic_32_hex_and_unique() -> None:
    first = trace_id_for_run(RunId("run-1"))
    second = trace_id_for_run(RunId("run-1"))
    other = trace_id_for_run(RunId("run-2"))

    assert first == second
    assert first != other
    assert len(first) == 32
    assert first == first.lower()
    int(first, 16)


def test_build_tracing_enabled_builds_instrumentation_with_content_flags() -> None:
    provider, _ = _in_memory_provider()

    runtime = build_tracing(
        _settings(),
        tracer_provider=provider,
        meter_provider=MeterProvider(),
    )

    assert runtime.enabled is True
    assert runtime.tracer_provider is provider
    settings = runtime.instrumentation_settings
    assert settings is not None
    assert settings.include_content is False
    assert settings.include_binary_content is False
    assert settings.include_message_history is False
    assert settings.include_model_request_parameters is False
    assert tuple(settings.span_metadata_keys) == ("run_id", "task_id")

    capture_runtime = build_tracing(
        _settings(langfuse_capture_content=True),
        tracer_provider=provider,
        meter_provider=MeterProvider(),
    )
    capture_settings = capture_runtime.instrumentation_settings
    assert capture_settings is not None
    assert capture_settings.include_content is True
    assert capture_settings.include_message_history is True
    assert capture_settings.include_binary_content is True


async def test_opentelemetry_tracing_records_spans_with_attributes_and_trace_key() -> None:
    provider, exporter = _in_memory_provider()
    tracing = OpenTelemetryTracing(tracer_provider=provider)

    with tracing.span(
        "root",
        attributes={"run.id": "run-1", "attempt": 2},
        trace_key=RunId("run-1"),
        root=True,
    ):
        tracing.annotate_current_span({"tool.name": "read_tool"})
        with tracing.span("child", attributes={"ledger.replayed": False}):
            pass

    spans = {span.name: span for span in exporter.get_finished_spans()}
    root = spans["root"]
    child = spans["child"]
    assert root.parent is None
    assert root.attributes is not None
    assert root.attributes["run.id"] == "run-1"
    assert root.attributes["attempt"] == 2
    assert root.attributes["tool.name"] == "read_tool"
    assert child.attributes is not None
    assert child.attributes["ledger.replayed"] is False
    assert child.parent is not None
    assert child.parent.span_id == _span_context(root).span_id
    assert _span_context(root).trace_id == int(trace_id_for_run(RunId("run-1")), 16)
    assert _span_context(child).trace_id == _span_context(root).trace_id


def test_opentelemetry_tracing_records_explicit_timestamps_and_annotations() -> None:
    provider, exporter = _in_memory_provider()
    tracing = OpenTelemetryTracing(tracer_provider=provider)
    start = datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC)
    end = start + timedelta(seconds=5)

    tracing.record_span(
        "hitl.wait",
        attributes={"hitl.kind": "approval", "hitl.outcome": "approved"},
        start_time=start,
        end_time=end,
        trace_key=RunId("run-9"),
    )

    spans = exporter.get_finished_spans()
    assert [span.name for span in spans] == ["hitl.wait"]
    span = spans[0]
    assert span.start_time == int(start.timestamp() * 1_000_000_000)
    assert span.end_time == int(end.timestamp() * 1_000_000_000)
    assert _span_context(span).trace_id == int(trace_id_for_run(RunId("run-9")), 16)
    assert span.attributes is not None
    assert span.attributes["hitl.kind"] == "approval"


def test_opentelemetry_tracing_does_not_swallow_body_exceptions() -> None:
    provider, exporter = _in_memory_provider()
    tracing = OpenTelemetryTracing(tracer_provider=provider)

    with pytest.raises(RuntimeError, match="boom"), tracing.span("work"):
        raise RuntimeError("boom")

    assert [span.name for span in exporter.get_finished_spans()] == ["work"]


def test_enabled_tracing_with_invalid_host_gracefully_disables(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _settings(langfuse_host="cloud.langfuse.com")

    with caplog.at_level(logging.WARNING, logger="agent_runtime.infrastructure.tracing"):
        runtime = build_tracing(settings)

    assert runtime.enabled is False
    assert runtime.instrumentation_settings is None
    assert runtime.tracer_provider is None
    assert runtime.tracing is NULL_TRACING
    assert "langfuse_tracing_disabled_invalid_host" in caplog.text
    assert "pk-lf-test" not in caplog.text
    assert "sk-lf-test" not in caplog.text


RUN_ID = RunId("00000000-0000-4000-8000-0000000000c1")
TASK_ID = IdempotencyKey("trace-task-1")
TEST_INSTRUCTIONS = "TRACE_INSTRUCTIONS_SECRET: follow the snapshotted config."
TASK_INPUT = "TRACE_TASK_INPUT_SECRET read the notes"
TOOL_ARG = "/data/TRACE_TOOL_ARG_SECRET.md"
TOOL_RESULT = "TRACE_TOOL_RESULT_SECRET content"
REPORT_MARKER = "TRACE_REPORT_SECRET summary"


class _ScriptedModel:
    def __init__(self, turns: list[list[tuple[str, str, dict[str, object]]]]) -> None:
        self._turns = turns
        self._index = 0
        self.tool_returns: list[list[ToolReturnPart]] = []

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del info
        last = messages[-1]
        self.tool_returns.append([part for part in last.parts if isinstance(part, ToolReturnPart)])
        if self._index < len(self._turns):
            turn = self._turns[self._index]
            self._index += 1
            return ModelResponse(
                parts=[
                    ToolCallPart(name, args, tool_call_id=call_id) for call_id, name, args in turn
                ],
                usage=RequestUsage(input_tokens=10, output_tokens=2),
            )
        return ModelResponse(
            parts=[ToolCallPart("final_result", _report_args(), tool_call_id="call_final")],
            usage=RequestUsage(input_tokens=10, output_tokens=2),
        )


def _report_args() -> dict[str, object]:
    args = deepcopy(REPORT_ARGS)
    args["summary"] = REPORT_MARKER
    return args


class _FakeVerifier:
    def __init__(self, outcome: VerificationOutcome = VerificationOutcome.APPLIED) -> None:
        self.outcome = outcome

    async def verify(
        self,
        *,
        run_id: RunId,
        tool_name: str,
        verifier: str | None,
        args: Mapping[str, object],
    ) -> VerificationResult:
        del run_id, tool_name, verifier, args
        return VerificationResult(outcome=self.outcome)


class _TracingHarness:
    def __init__(
        self,
        script: _ScriptedModel,
        runtime: TracingRuntime,
        *,
        with_ledger: bool = False,
        policy_registry: ToolRegistry | None = None,
    ) -> None:
        self.clock = FakeClock(tick_s=0)
        ids = SequentialIdGenerator()
        self.audit_repository = InMemoryAuditRepository()
        self.hitl_repository = InMemoryHitlRepository()
        self.ledger_repository = InMemoryLedgerRepository()
        self.audit = AuditService(self.audit_repository, self.clock)
        self.runs = InMemoryRunRepository(
            clock=self.clock,
            hitl_repository=self.hitl_repository,
            audit_repository=self.audit_repository,
        )
        self.hitl = HitlService(
            self.hitl_repository,
            self.clock,
            ids,
            audit=self.audit,
            runs=self.runs,
            tracing=runtime.tracing,
        )
        self.ledger = (
            LedgerService(
                repository=self.ledger_repository,
                audit=self.audit,
                clock=self.clock,
                ids=ids,
            )
            if with_ledger
            else None
        )
        registry = policy_registry or ToolRegistry(
            [
                ToolSpec(
                    name="read_tool",
                    server_id="filesystem",
                    risk_tier=RiskTier.READ_ONLY,
                    policy=PolicyDecision.ALLOW,
                ),
                ToolSpec(
                    name="write_tool",
                    server_id="filesystem",
                    risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                    policy=PolicyDecision.REQUIRE_APPROVAL,
                    verifier="memory.open_nodes",
                ),
                ToolSpec(
                    name="allowed_write_tool",
                    server_id="filesystem",
                    risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                    policy=PolicyDecision.ALLOW,
                    verifier="memory.open_nodes",
                ),
            ]
        )
        self.gate = ToolGate(
            policy=PolicyEngine(registry),
            audit=self.audit,
            hitl=self.hitl,
            ledger=self.ledger,
            verifier=_FakeVerifier() if with_ledger else None,
            tracing=runtime.tracing,
        )
        self.calls: list[tuple[str, dict[str, object]]] = []
        calls = self.calls

        async def read_tool(ctx: RunContext[AgentRunDeps], path: str) -> str:
            del ctx
            calls.append(("read_tool", {"path": path}))
            return TOOL_RESULT

        async def write_tool(ctx: RunContext[AgentRunDeps], name: str) -> str:
            del ctx
            calls.append(("write_tool", {"name": name}))
            return f"wrote {name}"

        async def allowed_write_tool(ctx: RunContext[AgentRunDeps], name: str) -> str:
            del ctx
            calls.append(("allowed_write_tool", {"name": name}))
            return f"wrote {name}"

        self.inner: FunctionToolset[AgentRunDeps] = FunctionToolset(
            tools=[read_tool, write_tool, allowed_write_tool], id="fake-server"
        )

        def toolset_factory(
            server_id: str, url: str, gate: ToolGate
        ) -> AbstractToolset[AgentRunDeps]:
            assert server_id == "filesystem"
            assert url == "http://fake/mcp"
            return wrap_with_gate(self.inner, server_id=server_id, gate=gate)

        self.runner = PydanticAIAgentRunner(
            gate=self.gate,
            model_factory=lambda _config: FunctionModel(script),
            mcp_servers={"filesystem": "http://fake/mcp"},
            toolset_factory=toolset_factory,
            tracing=runtime.tracing,
            instrumentation_settings=runtime.instrumentation_settings,
        )

    def task_for(
        self,
        *,
        input_text: str = TASK_INPUT,
        instructions: str = TEST_INSTRUCTIONS,
        output_schema: dict[str, JsonValue] | None = None,
    ) -> AgentTask:
        return AgentTask(
            run_id=RUN_ID,
            idempotency_key=TASK_ID,
            input=input_text,
            budget=RunBudget(),
            agent_id=AgentId("default"),
            instructions=instructions,
            output_schema=output_schema if output_schema is not None else TEST_OUTPUT_SCHEMA,
            model=ModelConfig(name="deepseek-flash"),
            tool_selection=ToolSelection(servers=frozenset({"filesystem"})),
            required_servers=("filesystem",),
        )

    async def run(self) -> object:
        return await self.runner.run(self.task_for())

    async def resume(
        self,
        conversation: JsonValue,
        decisions: tuple[DeferredDecision, ...],
        *,
        call_decisions: tuple[DeferredCallDecision, ...] = (),
    ) -> object:
        return await self.runner.resume(
            self.task_for(),
            AgentResume(
                conversation=conversation,
                message_history=[],
                decisions=decisions,
                call_decisions=call_decisions,
            ),
        )

    async def confirm_pending_verifications(self) -> tuple[DeferredCallDecision, ...]:
        for request in await self.hitl.list_by_status(HitlStatus.PENDING):
            if request.kind is HitlKind.VERIFICATION:
                await self.hitl.resolve_verification(
                    request.id, confirmed=True, comment=None, decided_by="user"
                )
        return await self.hitl.resolved_call_decisions(RUN_ID)


def _enabled_tracing(
    *,
    capture_content: bool = False,
) -> tuple[TracingRuntime, InMemorySpanExporter]:
    provider, exporter = _in_memory_provider()
    runtime = build_tracing(
        _settings(langfuse_capture_content=capture_content),
        tracer_provider=provider,
        meter_provider=MeterProvider(),
    )
    return runtime, exporter


async def test_run_trace_contains_root_agent_chat_and_tool_spans_with_attributes_and_usage() -> (
    None
):
    runtime, exporter = _enabled_tracing()
    script = _ScriptedModel([[("call_read", "read_tool", {"path": TOOL_ARG})]])
    harness = _TracingHarness(script, runtime)

    result = await harness.run()

    assert isinstance(result, AgentOutcome)
    assert_valid_output(TEST_OUTPUT_SCHEMA, result.output)
    spans = exporter.get_finished_spans()
    by_name = {span.name: span for span in spans}
    run_span = by_name["run"]
    invoke_span = next(span for span in spans if span.name.startswith("invoke_agent"))
    chat_spans = [span for span in spans if span.name.startswith("chat")]
    tool_span = next(span for span in spans if span.name.startswith("execute_tool read_tool"))
    assert run_span.attributes is not None
    assert run_span.attributes["run.id"] == str(RUN_ID)
    assert run_span.attributes["task.id"] == str(TASK_ID)
    assert run_span.attributes["run.agent.id"] == "default"
    assert run_span.attributes["run.resumed"] is False
    assert invoke_span.parent is not None
    assert invoke_span.parent.span_id == _span_context(run_span).span_id
    assert tool_span.parent is not None
    assert tool_span.parent.span_id == _span_context(invoke_span).span_id
    assert tool_span.attributes is not None
    assert tool_span.attributes["tool.name"] == "read_tool"
    assert tool_span.attributes["tool.risk_tier"] == "read_only"
    assert tool_span.attributes["run.id"] == str(RUN_ID)
    assert tool_span.attributes["task.id"] == str(TASK_ID)
    assert chat_spans
    first_chat = chat_spans[0]
    assert first_chat.attributes is not None
    assert first_chat.attributes["gen_ai.request.model"]
    assert first_chat.attributes["gen_ai.usage.input_tokens"] == 10
    assert first_chat.attributes["gen_ai.usage.output_tokens"] == 2
    assert first_chat.attributes["gen_ai.tool.definitions"]
    assert "gen_ai.input.messages" in first_chat.attributes
    assert (
        _span_context(tool_span).trace_id
        == _span_context(run_span).trace_id
        == int(trace_id_for_run(RUN_ID), 16)
    )


async def test_default_capture_content_suppresses_every_message_content_marker() -> None:
    runtime, exporter = _enabled_tracing(capture_content=False)
    script = _ScriptedModel([[("call_read", "read_tool", {"path": TOOL_ARG})]])
    harness = _TracingHarness(script, runtime)

    result = await harness.run()

    assert isinstance(result, AgentOutcome)
    spans = exporter.get_finished_spans()
    dump = "\n".join(
        repr((span.name, dict(span.attributes or {}), list(span.events))) for span in spans
    )
    for marker in (
        "TRACE_INSTRUCTIONS_SECRET",
        "TRACE_TASK_INPUT_SECRET",
        "TRACE_TOOL_ARG_SECRET",
        "TRACE_TOOL_RESULT_SECRET",
        "TRACE_REPORT_SECRET",
    ):
        assert marker not in dump, f"content marker leaked into trace: {marker}"
    tool_span = next(span for span in spans if span.name.startswith("execute_tool read_tool"))
    tool_attributes = tool_span.attributes or {}
    assert "gen_ai.tool.call.arguments" not in tool_attributes
    assert "gen_ai.tool.call.result" not in tool_attributes
    invoke_span = next(span for span in spans if span.name.startswith("invoke_agent"))
    assert "final_result" not in (invoke_span.attributes or {})
    chat_span = next(span for span in spans if span.name.startswith("chat"))
    assert "gen_ai.input.messages" in (chat_span.attributes or {})


async def test_capture_content_true_exports_message_content_markers() -> None:
    runtime, exporter = _enabled_tracing(capture_content=True)
    script = _ScriptedModel([[("call_read", "read_tool", {"path": TOOL_ARG})]])
    harness = _TracingHarness(script, runtime)

    result = await harness.run()

    assert isinstance(result, AgentOutcome)
    spans = exporter.get_finished_spans()
    dump = "\n".join(
        repr((span.name, dict(span.attributes or {}), list(span.events))) for span in spans
    )
    for marker in (
        "TRACE_INSTRUCTIONS_SECRET",
        "TRACE_TASK_INPUT_SECRET",
        "TRACE_TOOL_ARG_SECRET",
        "TRACE_TOOL_RESULT_SECRET",
        "TRACE_REPORT_SECRET",
    ):
        assert marker in dump, f"content marker missing from captured trace: {marker}"


async def test_disabled_tracing_exports_no_spans_for_run() -> None:
    provider, exporter = _in_memory_provider()
    disabled_runtime = build_tracing(
        _disabled_settings(),
        tracer_provider=provider,
        meter_provider=MeterProvider(),
    )
    script = _ScriptedModel([[("call_read", "read_tool", {"path": TOOL_ARG})]])
    harness = _TracingHarness(script, disabled_runtime)

    result = await harness.run()

    assert isinstance(result, AgentOutcome)
    assert exporter.get_finished_spans() == ()


async def test_approval_flow_trace_has_hitl_request_wait_spans_and_ledger_replay_attributes() -> (
    None
):
    runtime, exporter = _enabled_tracing()
    script = _ScriptedModel([[("call_write", "write_tool", {"name": "Dune"})]])
    harness = _TracingHarness(script, runtime, with_ledger=True)
    draft = make_keyed_draft(str(RUN_ID), str(TASK_ID), "trace write task", harness.clock)
    await harness.runs.create_if_absent(draft)

    paused = await harness.run()
    assert isinstance(paused, AgentPausedOutcome)
    pending = await harness.hitl.list_by_status(HitlStatus.PENDING)
    approvals = [request for request in pending if request.kind is HitlKind.APPROVAL]
    assert len(approvals) == 1
    approval = approvals[0]
    harness.clock.advance(timedelta(minutes=5))
    await harness.hitl.resolve_approval(approval.id, approved=True, comment=None, decided_by="user")
    decision = (DeferredDecision(tool_call_id="call_write", approved=True, decided_by="user"),)
    verification_pause = await harness.resume(paused.conversation, decision)
    replay_pause = await harness.resume(paused.conversation, decision)
    assert isinstance(verification_pause, AgentPausedOutcome)
    assert isinstance(replay_pause, AgentPausedOutcome)
    assert harness.calls == [("write_tool", {"name": "Dune"})]

    pending_verifications = [
        request
        for request in await harness.hitl.list_by_status(HitlStatus.PENDING)
        if request.kind is HitlKind.VERIFICATION
    ]
    assert len(pending_verifications) == 1
    harness.clock.advance(timedelta(minutes=1))
    await harness.hitl.resolve_verification(
        pending_verifications[0].id, confirmed=True, comment=None, decided_by="user"
    )

    spans = exporter.get_finished_spans()
    expected_trace_id = int(trace_id_for_run(RUN_ID), 16)
    assert all(_span_context(span).trace_id == expected_trace_id for span in spans)
    root_spans = [span for span in spans if span.name == "run"]
    assert len(root_spans) == 3
    assert [span.attributes["run.resumed"] for span in root_spans] == [False, True, True]  # pyright: ignore[reportOptionalSubscript]
    run_root = root_spans[0]
    assert run_root.parent is None
    root_span_id = _span_context(run_root).span_id
    for resumed_run in root_spans[1:]:
        assert resumed_run.parent is not None
        assert resumed_run.parent.span_id == root_span_id

    request_spans = {span.name: span for span in spans if span.name == "hitl.request"}
    assert [span.name for span in spans].count("hitl.request") == 2
    for hitl_span in (span for span in spans if span.name.startswith("hitl.")):
        assert hitl_span.parent is not None
        assert hitl_span.parent.span_id == root_span_id
    approval_request_spans = [
        span
        for span in spans
        if span.name == "hitl.request" and (span.attributes or {}).get("hitl.kind") == "approval"
    ]
    assert len(approval_request_spans) == 1
    approval_request = approval_request_spans[0].attributes or {}
    assert approval_request["run.id"] == str(RUN_ID)
    assert approval_request["task.id"] == str(TASK_ID)
    assert approval_request["hitl.request_id"] == str(approval.id)
    assert approval_request["tool.name"] == "write_tool"
    assert "Dune" not in repr(dict(approval_request))
    verification_request_spans = [
        span
        for span in spans
        if span.name == "hitl.request"
        and (span.attributes or {}).get("hitl.kind") == "verification"
    ]
    assert len(verification_request_spans) == 1
    assert verification_request_spans[0].attributes is not None
    assert verification_request_spans[0].attributes["tool.name"] == "write_tool"
    assert request_spans

    wait_spans = [span for span in spans if span.name == "hitl.wait"]
    approval_waits = [
        span for span in wait_spans if (span.attributes or {}).get("hitl.kind") == "approval"
    ]
    assert len(approval_waits) == 1
    approval_wait = approval_waits[0]
    approval_attrs = approval_wait.attributes or {}
    assert approval_attrs["hitl.outcome"] == "approved"
    assert approval_attrs["hitl.request_id"] == str(approval.id)
    assert approval_attrs["run.id"] == str(RUN_ID)
    assert approval_attrs["task.id"] == str(TASK_ID)
    assert approval_attrs["tool.name"] == "write_tool"
    assert approval_attrs["hitl.waited_s"] == 300.0
    assert approval_wait.start_time == int(approval.created_at.timestamp() * 1_000_000_000)
    resolved_approval = await harness.hitl.get(approval.id)
    resolved_at = resolved_approval.resolved_at
    assert resolved_at is not None
    assert approval_wait.end_time == int(resolved_at.timestamp() * 1_000_000_000)
    verification_waits = [
        span for span in wait_spans if (span.attributes or {}).get("hitl.kind") == "verification"
    ]
    assert len(verification_waits) == 1
    assert (verification_waits[0].attributes or {})["hitl.outcome"] == "confirmed"

    tool_spans = [span for span in spans if span.name == "execute_tool write_tool"]
    assert len(tool_spans) >= 3
    for tool_span in tool_spans:
        attributes = tool_span.attributes or {}
        assert attributes["tool.name"] == "write_tool"
        assert attributes["tool.risk_tier"] == "non_idempotent_write"
        assert attributes["run.id"] == str(RUN_ID)
        assert attributes["task.id"] == str(TASK_ID)
    replayed_values = [
        (span.attributes or {}).get("ledger.replayed")
        for span in tool_spans
        if "ledger.replayed" in (span.attributes or {})
    ]
    assert replayed_values == [False, True]


async def test_hitl_input_rejection_and_expiry_spans_have_attributes_and_trace_id() -> None:
    provider, exporter = _in_memory_provider()
    tracing = OpenTelemetryTracing(tracer_provider=provider)
    clock = FakeClock(tick_s=0)
    audit_repository = InMemoryAuditRepository()
    hitl_repository = InMemoryHitlRepository()
    audit = AuditService(audit_repository, clock)
    runs = InMemoryRunRepository(
        clock=clock, hitl_repository=hitl_repository, audit_repository=audit_repository
    )
    draft = make_keyed_draft(str(RUN_ID), str(TASK_ID), "trace HITL task", clock)
    run_row, _ = await runs.create_if_absent(draft)
    claimed = await runs.claim_next_queued(agent_id=run_row.agent_id)
    assert claimed is not None
    await runs.pause_for_hitl(
        RUN_ID,
        conversation={},
        message_history=[],
        usage=RunUsage(),
        updated_at=clock.now(),
    )
    hitl = HitlService(
        hitl_repository,
        clock,
        SequentialIdGenerator(),
        audit=audit,
        runs=runs,
        tracing=tracing,
    )

    question_request, created = await hitl.request_input(
        run_id=RUN_ID,
        tool_call_id="call_question",
        question="TRACE_HITL_QUESTION_SECRET?",
    )
    assert created is True
    duplicate_question, duplicate_created = await hitl.request_input(
        run_id=RUN_ID,
        tool_call_id="call_question",
        question="TRACE_HITL_QUESTION_SECRET?",
    )
    assert duplicate_created is False
    assert duplicate_question.id == question_request.id
    clock.advance(timedelta(seconds=42))
    await hitl.resolve_input(question_request.id, text="TRACE_HITL_ANSWER_SECRET")

    rejected_request, rejected_created = await hitl.request_approval(
        run_id=RUN_ID,
        tool_call_id="call_rejected",
        tool_name="write_tool",
        args={"name": "TRACE_HITL_ARGS_SECRET"},
    )
    assert rejected_created is True
    clock.advance(timedelta(seconds=7))
    await hitl.resolve_approval(
        rejected_request.id, approved=False, comment="no", decided_by="user"
    )

    expiring_request, expiring_created = await hitl.request_approval(
        run_id=RUN_ID,
        tool_call_id="call_expiring",
        tool_name="write_tool",
        args={"name": "TRACE_HITL_ARGS_SECRET"},
    )
    assert expiring_created is True
    clock.advance(timedelta(hours=25))
    expired = await hitl.expire_overdue()
    assert [request.id for request in expired] == [expiring_request.id]
    run = await runs.get(RUN_ID)
    assert run is not None
    assert run.status is RunStatus.FAILED

    spans = exporter.get_finished_spans()
    expected_trace_id = int(trace_id_for_run(RUN_ID), 16)
    assert all(_span_context(span).trace_id == expected_trace_id for span in spans)
    request_spans = [span for span in spans if span.name == "hitl.request"]
    assert len(request_spans) == 3
    assert [(span.attributes or {})["hitl.kind"] for span in request_spans] == [
        "input",
        "approval",
        "approval",
    ]
    assert len({str((span.attributes or {})["hitl.request_id"]) for span in request_spans}) == 3
    wait_spans = [span for span in spans if span.name == "hitl.wait"]
    assert [(span.attributes or {})["hitl.kind"] for span in wait_spans] == [
        "input",
        "approval",
        "approval",
    ]
    assert [(span.attributes or {})["hitl.outcome"] for span in wait_spans] == [
        "answered",
        "rejected",
        "expired",
    ]
    input_wait = wait_spans[0]
    assert (input_wait.attributes or {})["hitl.waited_s"] == 42.0
    assert input_wait.start_time == int(question_request.created_at.timestamp() * 1_000_000_000)
    resolved_question = await hitl.get(question_request.id)
    input_resolved = resolved_question.resolved_at
    assert input_resolved is not None
    assert input_wait.end_time == int(input_resolved.timestamp() * 1_000_000_000)
    expired_wait = wait_spans[2]
    assert (expired_wait.attributes or {})["run.id"] == str(RUN_ID)
    assert (expired_wait.attributes or {})["task.id"] == str(TASK_ID)
    assert (expired_wait.attributes or {})["tool.name"] == "write_tool"
    dump = "\n".join(repr(dict(span.attributes or {})) for span in spans)
    for marker in (
        "TRACE_HITL_QUESTION_SECRET",
        "TRACE_HITL_ANSWER_SECRET",
        "TRACE_HITL_ARGS_SECRET",
    ):
        assert marker not in dump


async def test_expired_hitl_crash_recovery_records_wait_span_once() -> None:
    provider, exporter = _in_memory_provider()
    tracing = OpenTelemetryTracing(tracer_provider=provider)
    clock = FakeClock(tick_s=0)
    audit_repository = InMemoryAuditRepository()
    hitl_repository = InMemoryHitlRepository()
    audit = AuditService(audit_repository, clock)
    runs = InMemoryRunRepository(
        clock=clock, hitl_repository=hitl_repository, audit_repository=audit_repository
    )
    draft = make_keyed_draft(str(RUN_ID), str(TASK_ID), "trace crash expiry task", clock)
    run_row, _ = await runs.create_if_absent(draft)
    claimed = await runs.claim_next_queued(agent_id=run_row.agent_id)
    assert claimed is not None
    await runs.pause_for_hitl(
        RUN_ID,
        conversation={},
        message_history=[],
        usage=RunUsage(),
        updated_at=clock.now(),
    )
    hitl = HitlService(
        hitl_repository,
        clock,
        SequentialIdGenerator(),
        audit=audit,
        runs=runs,
        tracing=tracing,
    )
    request, created = await hitl.request_approval(
        run_id=RUN_ID,
        tool_call_id="call_crash_expire",
        tool_name="write_tool",
        args={"name": "x"},
    )
    assert created is True
    clock.advance(timedelta(hours=25))
    # Simulate a crash after expire_due committed the expired row but before _after_expired ran.
    expired = await hitl_repository.expire_due(now=clock.now())
    assert [entry.id for entry in expired] == [request.id]

    assert await hitl.expire_overdue() == []

    spans = exporter.get_finished_spans()
    waits = [span for span in spans if span.name == "hitl.wait"]
    assert len(waits) == 1
    assert _span_context(waits[0]).trace_id == int(trace_id_for_run(RUN_ID), 16)
    wait_attributes = waits[0].attributes or {}
    assert wait_attributes["hitl.kind"] == "approval"
    assert wait_attributes["hitl.outcome"] == "expired"
    assert wait_attributes["hitl.request_id"] == str(request.id)
    assert wait_attributes["run.id"] == str(RUN_ID)
    assert wait_attributes["task.id"] == str(TASK_ID)
    assert wait_attributes["tool.name"] == "write_tool"
    run = await runs.get(RUN_ID)
    assert run is not None
    assert run.status is RunStatus.FAILED

    assert await hitl.expire_overdue() == []
    assert [span.name for span in exporter.get_finished_spans()].count("hitl.wait") == 1


async def test_cancelled_hitl_records_wait_span_with_cancelled_outcome() -> None:
    provider, exporter = _in_memory_provider()
    tracing = OpenTelemetryTracing(tracer_provider=provider)
    clock = FakeClock(tick_s=0)
    audit_repository = InMemoryAuditRepository()
    hitl_repository = InMemoryHitlRepository()
    audit = AuditService(audit_repository, clock)
    runs = InMemoryRunRepository(
        clock=clock, hitl_repository=hitl_repository, audit_repository=audit_repository
    )
    draft = make_keyed_draft(str(RUN_ID), str(TASK_ID), "trace cancelled HITL task", clock)
    run_row, _ = await runs.create_if_absent(draft)
    claimed = await runs.claim_next_queued(agent_id=run_row.agent_id)
    assert claimed is not None
    await runs.pause_for_hitl(
        RUN_ID,
        conversation={},
        message_history=[],
        usage=RunUsage(),
        updated_at=clock.now(),
    )
    hitl = HitlService(
        hitl_repository,
        clock,
        SequentialIdGenerator(),
        audit=audit,
        runs=runs,
        tracing=tracing,
    )
    request, created = await hitl.request_approval(
        run_id=RUN_ID,
        tool_call_id="call_cancel",
        tool_name="write_tool",
        args={"name": "TRACE_CANCELLED_ARGS_SECRET"},
    )
    assert created is True
    clock.advance(timedelta(seconds=90))
    config_source = FakeConfigSource()
    run_service = RunService(
        repository=runs,
        clock=clock,
        ids=SequentialIdGenerator(),
        audit=audit,
        config_source=config_source,
        agent_config=make_test_resolver(config_source),
        default_agent_id=AgentId("default"),
        hitl=hitl,
    )

    cancelled = await run_service.cancel(RUN_ID)

    assert cancelled.status is RunStatus.CANCELLED
    spans = exporter.get_finished_spans()
    waits = [span for span in spans if span.name == "hitl.wait"]
    assert len(waits) == 1
    wait = waits[0]
    attributes = wait.attributes or {}
    assert attributes["hitl.outcome"] == "cancelled"
    assert attributes["hitl.kind"] == "approval"
    assert attributes["hitl.request_id"] == str(request.id)
    assert attributes["run.id"] == str(RUN_ID)
    assert attributes["task.id"] == str(TASK_ID)
    assert attributes["tool.name"] == "write_tool"
    assert attributes["hitl.waited_s"] == 90.0
    assert _span_context(wait).trace_id == int(trace_id_for_run(RUN_ID), 16)
    stored_request = hitl_repository.requests[request.id]
    assert stored_request.resolved_at is not None
    assert wait.start_time == int(request.created_at.timestamp() * 1_000_000_000)
    assert wait.end_time == int(stored_request.resolved_at.timestamp() * 1_000_000_000)
    assert "TRACE_CANCELLED_ARGS_SECRET" not in repr(dict(attributes))


class _RaisingExporter(SpanExporter):
    def __init__(self) -> None:
        self.export_calls = 0
        self.shutdown_called = False
        self.exported = threading.Event()

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        del spans
        self.export_calls += 1
        self.exported.set()
        raise RuntimeError("langfuse down")

    def shutdown(self) -> None:
        self.shutdown_called = True

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        del timeout_millis
        return True


async def test_export_errors_never_break_run_and_shutdown_is_bounded() -> None:
    exporter = _RaisingExporter()
    runtime = build_tracing(
        _settings(),
        span_exporter=exporter,
        meter_provider=MeterProvider(),
        batch_schedule_delay_millis=10,
    )
    assert runtime.enabled is True
    script = _ScriptedModel([[("call_read", "read_tool", {"path": TOOL_ARG})]])
    harness = _TracingHarness(script, runtime)

    result = await harness.run()

    assert isinstance(result, AgentOutcome)
    assert await asyncio.to_thread(exporter.exported.wait, 3.0)
    assert exporter.export_calls >= 1
    started = time.monotonic()
    runtime.shutdown(500)
    elapsed = time.monotonic() - started
    assert elapsed < 2.0
    assert exporter.shutdown_called is True


async def test_unreachable_otlp_endpoint_does_not_break_run_or_block_shutdown() -> None:
    exporter = OTLPSpanExporter(
        endpoint="http://127.0.0.1:1/api/public/otel/v1/traces",
        headers=langfuse_otlp_headers("pk-lf-test", "sk-lf-test"),
        timeout=0.5,
    )
    runtime = build_tracing(
        _settings(langfuse_host="http://127.0.0.1:1"),
        span_exporter=exporter,
        meter_provider=MeterProvider(),
        batch_schedule_delay_millis=10,
    )
    script = _ScriptedModel([[("call_read", "read_tool", {"path": TOOL_ARG})]])
    harness = _TracingHarness(script, runtime)

    result = await harness.run()
    assert isinstance(result, AgentOutcome)
    started = time.monotonic()
    runtime.shutdown(500)
    elapsed = time.monotonic() - started
    assert elapsed < 5.0
