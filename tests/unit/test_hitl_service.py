"""HitlService verification escalation behavior over in-memory fakes."""

from datetime import timedelta

from tests.support.fakes import FakeClock, InMemoryHitlRepository, SequentialIdGenerator

from agent_runtime.application.hitl_service import HitlService
from agent_runtime.domain.hitl import HitlKind, HitlStatus
from agent_runtime.domain.ledger import LedgerKey
from agent_runtime.domain.runs import RunId

RUN_ID = RunId("00000000-0000-4000-8000-0000000000c1")
ARGS: dict[str, object] = {"entity": "Dune", "note": "secret-note\x00content"}
KEY = LedgerKey("a" * 64)


async def test_request_verification_creates_pending_24h_request_with_deterministic_fallback() -> (
    None
):
    clock = FakeClock(tick_s=0)
    repository = InMemoryHitlRepository()
    service = HitlService(repository, clock, SequentialIdGenerator())

    request, created = await service.request_verification(
        run_id=RUN_ID,
        tool_name="write_tool",
        args=ARGS,
        reason="ambiguous outcome",
        error_code="verification_unknown",
        idempotency_key=KEY,
    )

    assert created is True
    assert request.kind is HitlKind.VERIFICATION
    assert request.status is HitlStatus.PENDING
    assert request.tool_name == "write_tool"
    assert request.tool_call_id == f"ledger:{KEY}"
    assert request.expires_at is not None
    assert request.expires_at - request.created_at == timedelta(hours=24)
    assert request.payload == {
        "tool": "write_tool",
        "args": {"entity": "Dune", "note": "secret-notecontent"},
        "reason": "ambiguous outcome",
        "error_code": "verification_unknown",
        "idempotency_key": str(KEY),
    }

    repeat, created_again = await service.request_verification(
        run_id=RUN_ID,
        tool_name="write_tool",
        args=ARGS,
        reason="ambiguous outcome",
        error_code="verification_unknown",
        idempotency_key=KEY,
    )
    assert created_again is False
    assert repeat.id == request.id
    assert len(repository.requests) == 1

    explicit, explicit_created = await service.request_verification(
        run_id=RUN_ID,
        tool_name="write_tool",
        tool_call_id="call_write_1",
        args={"note": "other"},
        reason="ambiguous outcome",
        error_code="tool_outcome_uncertain",
        idempotency_key=LedgerKey("b" * 64),
    )
    assert explicit_created is True
    assert explicit.tool_call_id == "call_write_1"
    assert explicit.id != request.id
