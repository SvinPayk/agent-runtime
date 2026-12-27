"""HTTP contract tests for /runs and /ready using application-layer fakes."""

from datetime import UTC, datetime

import httpx
from fastapi import FastAPI
from tests.support.fakes import (
    FakeClock,
    FakeConfigSource,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
)

from agent_runtime.api.app import build_app
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.run_service import RunService
from agent_runtime.domain.audit import AuditEventType
from agent_runtime.domain.reports import NotesReport
from agent_runtime.domain.runs import JsonValue, RunError, RunId, RunStatus, RunUsage

VALID_REPORT: dict[str, object] = {
    "summary": "Notes cover books and recipes.",
    "entities": ["Dune", "Borscht"],
    "observations": ["Dune is a novel by Frank Herbert.", "Borscht is a beetroot soup."],
    "sources": [{"file": "/data/books.md", "quote": "Dune by Frank Herbert."}],
}


class StubReadinessProbe:
    """Readiness probe fake returning fixed dependency checks."""

    def __init__(self, checks: dict[str, bool]) -> None:
        self.checks = checks
        self.calls = 0

    async def check(self) -> dict[str, bool]:
        self.calls += 1
        return dict(self.checks)


class ApiHarness:
    """Assembles the HTTP app over an in-memory repository for tests."""

    def __init__(self, checks: dict[str, bool] | None = None) -> None:
        self.clock = FakeClock()
        self.repository = InMemoryRunRepository(self.clock)
        self.ids = SequentialIdGenerator()
        self.audit_repository = InMemoryAuditRepository()
        self.hitl_repository = InMemoryHitlRepository()
        self.audit_service = AuditService(self.audit_repository, self.clock)
        self.hitl_service = HitlService(self.hitl_repository, self.clock, self.ids)
        self.config_source = FakeConfigSource()
        self.run_service = RunService(
            self.repository, self.clock, self.ids, self.audit_service, self.config_source
        )
        self.probe = StubReadinessProbe(checks or {"database": True, "mcp": True})
        self.app: FastAPI = build_app(
            probe=self.probe,
            run_service=self.run_service,
            audit_service=self.audit_service,
            hitl_service=self.hitl_service,
        )

    def client(self) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=self.app)
        return httpx.AsyncClient(transport=transport, base_url="http://testserver")


async def test_submit_creates_queued_run_and_returns_202() -> None:
    harness = ApiHarness()

    async with harness.client() as client:
        response = await client.post(
            "/runs",
            json={"task": "  Read notes in /data  ", "idempotency_key": "notes-run-1"},
        )

    assert response.status_code == 202
    body = response.json()
    assert body == {"run_id": "00000000-0000-4000-8000-000000000001", "status": "queued"}
    stored = harness.repository.runs_by_id[RunId(body["run_id"])]
    assert stored.input == "Read notes in /data"
    assert stored.idempotency_key == "notes-run-1"
    assert stored.status is RunStatus.QUEUED
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.RUN_CREATED
    ]
    created_event = harness.audit_repository.events[0]
    assert created_event.actor == "user"
    assert created_event.run_id == stored.id
    assert created_event.task_id == "notes-run-1"


async def test_duplicate_idempotency_key_returns_200_same_run_without_duplicate() -> None:
    harness = ApiHarness()

    async with harness.client() as client:
        first = await client.post(
            "/runs", json={"task": "Read notes", "idempotency_key": "same-key"}
        )
        second = await client.post(
            "/runs", json={"task": "Another task text", "idempotency_key": "same-key"}
        )

    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json()["run_id"] == first.json()["run_id"]
    assert second.json()["status"] == "queued"
    assert len(harness.repository.runs_by_id) == 1
    stored = harness.repository.runs_by_id[RunId(first.json()["run_id"])]
    assert stored.input == "Read notes"
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.RUN_CREATED
    ]


async def test_duplicate_key_after_completion_returns_current_status() -> None:
    harness = ApiHarness()
    async with harness.client() as client:
        created = await client.post(
            "/runs", json={"task": "Read notes", "idempotency_key": "done-key"}
        )
        run_id = RunId(created.json()["run_id"])
        await harness.repository.claim_next_queued()
        finished = datetime(2026, 12, 27, 12, 5, 0, tzinfo=UTC)
        await harness.repository.complete(
            run_id,
            output=NotesReport.model_validate(VALID_REPORT),
            message_history=[],
            usage=RunUsage(steps=3, input_tokens=30, output_tokens=9, started_at=finished),
            finished_at=finished,
        )
        duplicate = await client.post(
            "/runs", json={"task": "Read notes", "idempotency_key": "done-key"}
        )

    assert duplicate.status_code == 200
    assert duplicate.json() == {"run_id": str(run_id), "status": "completed"}
    assert len(harness.repository.runs_by_id) == 1


async def test_submit_rejects_invalid_bodies_and_creates_nothing() -> None:
    harness = ApiHarness()
    invalid_bodies: list[object] = [
        {"task": "Read notes"},
        {"idempotency_key": "key-without-task"},
        {"task": "   ", "idempotency_key": "valid-key"},
        {"task": "Read notes", "idempotency_key": ""},
        {"task": "Read notes", "idempotency_key": "has space"},
        {"task": 123, "idempotency_key": "valid-key"},
        {"task": "Read notes", "idempotency_key": "valid-key", "extra": "field"},
        "not-an-object",
    ]

    async with harness.client() as client:
        responses = [await client.post("/runs", json=body) for body in invalid_bodies]

    assert [response.status_code for response in responses] == [422] * len(invalid_bodies)
    assert harness.repository.runs_by_id == {}


async def test_submit_fails_explicitly_when_nacos_is_unavailable_and_creates_nothing() -> None:
    harness = ApiHarness()
    harness.config_source.available = False

    async with harness.client() as client:
        response = await client.post(
            "/runs", json={"task": "Read notes", "idempotency_key": "nacos-down-key"}
        )

    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "nacos_unavailable",
            "message": "Nacos configuration source is unavailable",
        }
    }
    assert harness.config_source.availability_checks == 1
    assert harness.repository.runs_by_id == {}
    assert harness.audit_repository.events == []


async def test_submit_still_rejects_invalid_task_before_nacos_check() -> None:
    harness = ApiHarness()
    harness.config_source.available = False

    async with harness.client() as client:
        response = await client.post(
            "/runs", json={"task": "   ", "idempotency_key": "invalid-task-key"}
        )

    assert response.status_code == 422
    assert harness.config_source.availability_checks == 0


async def test_get_run_exposes_status_usage_output_and_error_fields() -> None:
    harness = ApiHarness()
    async with harness.client() as client:
        created = await client.post(
            "/runs", json={"task": "Read notes", "idempotency_key": "get-key"}
        )
        run_id = created.json()["run_id"]
        queued = await client.get(f"/runs/{run_id}")

        await harness.repository.claim_next_queued()
        finished = datetime(2026, 12, 27, 12, 5, 0, tzinfo=UTC)
        await harness.repository.complete(
            RunId(run_id),
            output=NotesReport.model_validate(VALID_REPORT),
            message_history=[],
            usage=RunUsage(steps=2, input_tokens=250, output_tokens=40, started_at=finished),
            finished_at=finished,
        )
        completed = await client.get(f"/runs/{run_id}")

    assert queued.status_code == 200
    assert queued.json()["status"] == "queued"
    assert queued.json()["output"] is None
    assert queued.json()["error"] is None
    assert set(queued.json()["usage"]) == {"steps", "input_tokens", "output_tokens", "started_at"}

    assert completed.status_code == 200
    body = completed.json()
    assert body["run_id"] == run_id
    assert body["status"] == "completed"
    assert body["output"] == VALID_REPORT
    assert body["error"] is None
    assert body["usage"]["steps"] == 2
    assert body["usage"]["input_tokens"] == 250
    assert body["usage"]["output_tokens"] == 40
    assert body["usage"]["started_at"] == finished.isoformat().replace("+00:00", "Z")
    assert body["finished_at"] == finished.isoformat().replace("+00:00", "Z")


async def test_get_run_returns_error_details_for_failed_run() -> None:
    harness = ApiHarness()
    async with harness.client() as client:
        created = await client.post(
            "/runs", json={"task": "Read notes", "idempotency_key": "fail-key"}
        )
        run_id = RunId(created.json()["run_id"])
        await harness.repository.claim_next_queued()
        finished = datetime(2026, 12, 27, 12, 5, 0, tzinfo=UTC)
        await harness.repository.fail(
            run_id,
            error=RunError(code="llm_unavailable", message="LLM endpoint is not reachable"),
            message_history=[],
            usage=RunUsage(started_at=finished),
            finished_at=finished,
        )
        response = await client.get(f"/runs/{run_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["output"] is None
    assert body["error"] == {"code": "llm_unavailable", "message": "LLM endpoint is not reachable"}


async def test_get_unknown_run_returns_404_and_malformed_id_returns_422() -> None:
    harness = ApiHarness()

    async with harness.client() as client:
        unknown = await client.get("/runs/00000000-0000-4000-8000-999999999999")
        malformed = await client.get("/runs/not-a-uuid")

    assert unknown.status_code == 404
    assert malformed.status_code == 422


async def test_ready_returns_200_when_database_and_mcp_are_available() -> None:
    harness = ApiHarness(checks={"database": True, "mcp": True})

    async with harness.client() as client:
        response = await client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"database": "ok", "mcp": "ok"},
    }
    assert harness.probe.calls == 1


async def test_ready_returns_503_when_mcp_or_database_is_unavailable() -> None:
    for checks, expected_checks in (
        ({"database": True, "mcp": False}, {"database": "ok", "mcp": "unavailable"}),
        ({"database": False, "mcp": True}, {"database": "unavailable", "mcp": "ok"}),
        ({"database": False, "mcp": False}, {"database": "unavailable", "mcp": "unavailable"}),
    ):
        harness = ApiHarness(checks=checks)
        async with harness.client() as client:
            response = await client.get("/ready")

        assert response.status_code == 503
        assert response.json() == {"status": "not_ready", "checks": expected_checks}

    async with ApiHarness().client() as client:
        assert (await client.get("/health")).json() == {"status": "ok"}


async def test_audit_endpoint_returns_ordered_chain_and_404_for_unknown_run() -> None:
    harness = ApiHarness()
    async with harness.client() as client:
        created = await client.post(
            "/runs", json={"task": "Read notes", "idempotency_key": "audit-key"}
        )
        run_id = created.json()["run_id"]
        await harness.audit_service.record_event(
            event_type="policy.denied",
            actor="runtime",
            run_id=RunId(run_id),
            task_id="audit-key",
            tool_name="delete_entities",
            payload={"reason": "unknown_tool", "decision": "deny", "risk_tier": None},
        )
        response = await client.get(f"/runs/{run_id}/audit")
        unknown = await client.get("/runs/00000000-0000-4000-8000-999999999999/audit")
        malformed = await client.get("/runs/not-a-uuid/audit")

    assert response.status_code == 200
    events = response.json()
    assert [event["event_type"] for event in events] == ["run.created", "policy.denied"]
    assert [event["id"] for event in events] == sorted(event["id"] for event in events)
    assert events[0]["actor"] == "user"
    assert events[1]["tool_name"] == "delete_entities"
    assert events[1]["payload"] == {
        "reason": "unknown_tool",
        "decision": "deny",
        "risk_tier": None,
    }
    assert set(events[1]) == {
        "id",
        "occurred_at",
        "run_id",
        "task_id",
        "event_type",
        "actor",
        "tool_name",
        "hitl_request_id",
        "payload",
    }
    assert unknown.status_code == 404
    assert malformed.status_code == 422


async def test_hitl_endpoint_returns_pending_queue_and_rejects_unknown_status() -> None:
    harness = ApiHarness()
    async with harness.client() as client:
        created = await client.post(
            "/runs", json={"task": "Save Dune", "idempotency_key": "hitl-key"}
        )
        run_id = RunId(created.json()["run_id"])
        args: dict[str, JsonValue] = {
            "entities": [{"name": "Dune", "entityType": "book", "observations": []}]
        }
        request, created = await harness.hitl_service.request_approval(
            run_id=run_id,
            tool_call_id="call_write_1",
            tool_name="create_entities",
            args=args,
        )
        pending = await client.get("/hitl", params={"status": "pending"})
        default_pending = await client.get("/hitl")
        resolved = await client.get("/hitl", params={"status": "resolved"})
        invalid = await client.get("/hitl", params={"status": "unknown"})

    assert created is True
    assert request.id in harness.hitl_repository.requests
    assert pending.status_code == 200
    items = pending.json()
    assert len(items) == 1
    item = items[0]
    assert item["id"] == request.id
    assert item["run_id"] == run_id
    assert item["kind"] == "approval"
    assert item["status"] == "pending"
    assert item["tool_call_id"] == "call_write_1"
    assert item["tool_name"] == "create_entities"
    assert item["payload"] == {
        "args": {"entities": [{"name": "Dune", "entityType": "book", "observations": []}]}
    }
    assert item["response"] is None
    assert item["decided_by"] is None
    assert isinstance(item["expires_at"], str)
    assert isinstance(item["created_at"], str)
    assert item["resolved_at"] is None
    assert default_pending.json() == items
    assert resolved.json() == []
    assert invalid.status_code == 422
