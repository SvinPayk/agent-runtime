"""HTTP contract tests for /runs and /ready using application-layer fakes."""

import json
from datetime import UTC, datetime, timedelta
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from tests.support.fakes import (
    FakeClock,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryLedgerRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
    make_test_config_source,
    make_test_resolver,
)
from tests.support.fixtures import (
    TEST_AGENT_ID,
    TEST_COMPOSED_INSTRUCTIONS,
    TEST_OUTPUT_SCHEMA,
    TEST_PROMPT_KEY,
    TEST_PROMPT_TEMPLATE,
    TEST_SKILL_A_CONTENT,
    TEST_SKILL_A_NAME,
    TEST_SKILL_B_CONTENT,
    TEST_SKILL_B_NAME,
    build_profile_yaml,
)

from agent_runtime.api.app import build_app
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ledger_service import LedgerService
from agent_runtime.application.ports import ConfigDocument
from agent_runtime.application.run_service import RunService
from agent_runtime.domain.audit import AuditEventType
from agent_runtime.domain.budgets import BudgetLimit
from agent_runtime.domain.ledger import (
    LedgerKey,
    VerificationOutcome,
    VerificationResult,
)
from agent_runtime.domain.runs import (
    InvalidParentRunError,
    JsonValue,
    RunBudget,
    RunError,
    RunId,
    RunStatus,
    RunUsage,
)

VALID_OUTPUT: dict[str, JsonValue] = {
    "answer": "Arbitrary validated JSON object",
    "items": [1, True, None, {"nested": "value"}],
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

    def __init__(
        self,
        checks: dict[str, bool] | None = None,
        *,
        default_budget: RunBudget | None = None,
    ) -> None:
        self.clock = FakeClock()
        self.hitl_repository = InMemoryHitlRepository()
        self.audit_repository = InMemoryAuditRepository()
        self.ledger_repository = InMemoryLedgerRepository()
        self.repository = InMemoryRunRepository(
            self.clock,
            hitl_repository=self.hitl_repository,
            audit_repository=self.audit_repository,
            ledger_repository=self.ledger_repository,
        )
        self.ids = SequentialIdGenerator()
        self.audit_service = AuditService(self.audit_repository, self.clock)
        self.hitl_service = HitlService(
            self.hitl_repository,
            self.clock,
            self.ids,
            audit=self.audit_service,
            runs=self.repository,
        )
        self.config_source = make_test_config_source()
        self.run_service = RunService(
            self.repository,
            self.clock,
            self.ids,
            self.audit_service,
            self.config_source,
            make_test_resolver(self.config_source),
            TEST_AGENT_ID,
            default_budget=default_budget,
            hitl=self.hitl_service,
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
    assert created_event.payload["agent_id"] == "default"
    assert stored.profile_snapshot is not None
    assert stored.profile_snapshot.instructions == TEST_COMPOSED_INSTRUCTIONS
    assert stored.profile_snapshot.output_schema == TEST_OUTPUT_SCHEMA
    snapshot_summary = cast(dict[str, object], created_event.payload["profile_snapshot"])
    assert snapshot_summary["hash"] == stored.profile_snapshot.digest
    assert snapshot_summary["output_schema_sha256"] == stored.profile_snapshot.output_schema_sha256
    prompt_summary = cast(dict[str, object], snapshot_summary["prompt"])
    assert prompt_summary["key"] == TEST_PROMPT_KEY
    assert prompt_summary["version"] == "1.0.0"
    skills_summary = cast(list[object], snapshot_summary["skills"])
    assert [cast(dict[str, object], item)["name"] for item in skills_summary] == [
        TEST_SKILL_A_NAME,
        TEST_SKILL_B_NAME,
    ]
    audit_text = json.dumps(created_event.payload, ensure_ascii=False)
    assert TEST_PROMPT_TEMPLATE not in audit_text
    assert TEST_SKILL_A_CONTENT not in audit_text
    assert TEST_SKILL_B_CONTENT not in audit_text
    assert "properties" not in audit_text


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
        await harness.repository.claim_next_queued(agent_id=TEST_AGENT_ID)
        finished = datetime(2026, 12, 27, 12, 5, 0, tzinfo=UTC)
        await harness.repository.complete(
            run_id,
            output=VALID_OUTPUT,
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


async def test_submit_stores_budget_overrides_and_get_exposes_budget() -> None:
    harness = ApiHarness(default_budget=RunBudget(max_steps=9, max_tokens=500))

    async with harness.client() as client:
        created = await client.post(
            "/runs",
            json={
                "task": "Read notes",
                "idempotency_key": "budget-key",
                "budget": {"max_steps": 3, "max_wall_clock_s": 12.5},
            },
        )
        defaulted = await client.post(
            "/runs",
            json={"task": "Read notes", "idempotency_key": "default-budget-key"},
        )
        created_body = await client.get(f"/runs/{created.json()['run_id']}")
        defaulted_body = await client.get(f"/runs/{defaulted.json()['run_id']}")

    assert created.status_code == 202
    assert defaulted.status_code == 202
    created_run = harness.repository.runs_by_id[RunId(created.json()["run_id"])]
    assert created_run.budget == RunBudget(max_steps=3, max_tokens=500, max_wall_clock_s=12.5)
    assert created_body.json()["budget"] == {
        "max_steps": 3,
        "max_tokens": 500,
        "max_wall_clock_s": 12.5,
    }
    defaulted_run = harness.repository.runs_by_id[RunId(defaulted.json()["run_id"])]
    assert defaulted_run.budget == RunBudget(max_steps=9, max_tokens=500)
    assert defaulted_body.json()["budget"] == {
        "max_steps": 9,
        "max_tokens": 500,
        "max_wall_clock_s": None,
    }


@pytest.mark.parametrize(
    "budget",
    [
        {"max_steps": 0},
        {"max_tokens": 0},
        {"max_wall_clock_s": 0},
        {"max_steps": "two"},
        {"max_steps": True},
        {"max_tokens": True},
        {"max_wall_clock_s": True},
        {"unknown": 1},
    ],
)
async def test_submit_rejects_invalid_budget_without_creating_run(budget: object) -> None:
    harness = ApiHarness()

    async with harness.client() as client:
        response = await client.post(
            "/runs",
            json={
                "task": "Read notes",
                "idempotency_key": "bad-budget-key",
                "budget": budget,
            },
        )

    assert response.status_code == 422
    assert harness.repository.runs_by_id == {}


async def test_get_run_exposes_budget_exceeded_partial_output_error_and_usage() -> None:
    harness = ApiHarness()
    async with harness.client() as client:
        created = await client.post(
            "/runs", json={"task": "Read notes", "idempotency_key": "over-budget-key"}
        )
        run_id = RunId(created.json()["run_id"])
        await harness.repository.claim_next_queued(agent_id=TEST_AGENT_ID)
        finished = datetime(2026, 12, 27, 12, 5, 0, tzinfo=UTC)
        await harness.repository.budget_exceeded(
            run_id,
            output={"partial": True, "text": "halfway report"},
            error=RunError(
                code="token_limit_exceeded",
                message="Run exceeded the maximum token budget (max_tokens=10)",
            ),
            message_history=[],
            usage=RunUsage(
                steps=2,
                input_tokens=8,
                output_tokens=4,
                started_at=datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC),
            ),
            finished_at=finished,
            audit_event=harness.audit_service.budget_exceeded_event(
                run_id=run_id,
                task_id="over-budget-key",
                limit=BudgetLimit.TOKENS,
                budget=harness.repository.runs_by_id[run_id].budget,
                usage=RunUsage(steps=2, input_tokens=8, output_tokens=4),
                error_code="token_limit_exceeded",
            ),
        )
        response = await client.get(f"/runs/{run_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "budget_exceeded"
    assert body["output"] == {"partial": True, "text": "halfway report"}
    assert body["error"] == {
        "code": "token_limit_exceeded",
        "message": "Run exceeded the maximum token budget (max_tokens=10)",
    }
    assert body["usage"]["steps"] == 2
    assert body["usage"]["input_tokens"] == 8
    assert body["usage"]["output_tokens"] == 4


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

        await harness.repository.claim_next_queued(agent_id=TEST_AGENT_ID)
        finished = datetime(2026, 12, 27, 12, 5, 0, tzinfo=UTC)
        await harness.repository.complete(
            RunId(run_id),
            output=VALID_OUTPUT,
            message_history=[],
            usage=RunUsage(steps=2, input_tokens=250, output_tokens=40, started_at=finished),
            finished_at=finished,
        )
        completed = await client.get(f"/runs/{run_id}")

    assert queued.status_code == 200
    assert queued.json()["status"] == "queued"
    assert queued.json()["agent_id"] == "default"
    assert queued.json()["output"] is None
    assert queued.json()["error"] is None
    assert set(queued.json()["usage"]) == {"steps", "input_tokens", "output_tokens", "started_at"}

    assert completed.status_code == 200
    body = completed.json()
    assert body["run_id"] == run_id
    assert body["agent_id"] == "default"
    assert body["status"] == "completed"
    assert body["output"] == VALID_OUTPUT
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
        await harness.repository.claim_next_queued(agent_id=TEST_AGENT_ID)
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


def _add_agent_config(harness: ApiHarness, agent_id: str) -> None:
    harness.config_source.configs[f"agent.profile.{agent_id}"] = ConfigDocument(
        data_id=f"agent.profile.{agent_id}",
        group="DEFAULT_GROUP",
        namespace="public",
        content=build_profile_yaml(
            agent_id=agent_id,
            name="Second agent",
            prompt={"key": "unit-prompt", "label": "latest"},
            skills=[{"name": "unit-skill-a", "label": "latest"}],
            output_schema=TEST_OUTPUT_SCHEMA,
        ),
        md5=f"md5-profile-{agent_id}",
        config_type="yaml",
    )


async def test_agent_id_is_optional_and_idempotency_key_is_scoped_by_agent() -> None:
    harness = ApiHarness()
    _add_agent_config(harness, "second-agent")

    async with harness.client() as client:
        default_created = await client.post(
            "/runs",
            json={"task": "Read notes", "idempotency_key": "shared-key"},
        )
        second_created = await client.post(
            "/runs",
            json={
                "task": "Read notes",
                "idempotency_key": "shared-key",
                "agent_id": "second-agent",
            },
        )
        default_replay = await client.post(
            "/runs",
            json={
                "task": "Other text",
                "idempotency_key": "shared-key",
                "agent_id": "default",
            },
        )
        second_replay = await client.post(
            "/runs",
            json={
                "task": "Other text",
                "idempotency_key": "shared-key",
                "agent_id": "second-agent",
            },
        )
        default_run = await client.get(f"/runs/{default_created.json()['run_id']}")
        second_run = await client.get(f"/runs/{second_created.json()['run_id']}")

    assert default_created.status_code == 202
    assert second_created.status_code == 202
    assert default_replay.status_code == 200
    assert second_replay.status_code == 200
    assert default_replay.json()["run_id"] == default_created.json()["run_id"]
    assert second_replay.json()["run_id"] == second_created.json()["run_id"]
    assert default_created.json()["run_id"] != second_created.json()["run_id"]
    assert len(harness.repository.runs_by_id) == 2
    assert default_run.json()["agent_id"] == "default"
    assert second_run.json()["agent_id"] == "second-agent"
    assert [event.payload["agent_id"] for event in harness.audit_repository.events] == [
        "default",
        "second-agent",
    ]


async def test_child_run_exposes_parent_run_id_in_get_and_run_created_audit() -> None:
    harness = ApiHarness()
    parent = await harness.run_service.submit(
        task="Parent task", idempotency_key="parent-key", agent_id="default"
    )

    async with harness.client() as client:
        parent_response = await client.get(f"/runs/{parent.run.id}")
        child = await harness.run_service.submit(
            task="Child task",
            idempotency_key="child-key",
            agent_id="default",
            parent_run_id=str(parent.run.id),
        )
        child_response = await client.get(f"/runs/{child.run.id}")

    assert parent_response.json()["parent_run_id"] is None
    assert child.run.parent_run_id == parent.run.id
    assert child_response.status_code == 200
    assert child_response.json()["parent_run_id"] == str(parent.run.id)
    created_payloads = [
        event.payload
        for event in harness.audit_repository.events
        if event.event_type is AuditEventType.RUN_CREATED
    ]
    assert "parent_run_id" not in created_payloads[0]
    assert created_payloads[1]["agent_id"] == "default"
    assert created_payloads[1]["parent_run_id"] == str(parent.run.id)


async def test_submit_rejects_invalid_or_missing_parent_run_without_creating_child() -> None:
    harness = ApiHarness()

    with pytest.raises(InvalidParentRunError):
        await harness.run_service.submit(
            task="Child task",
            idempotency_key="bad-parent-shape",
            agent_id="default",
            parent_run_id="not-a-uuid",
        )
    with pytest.raises(InvalidParentRunError):
        await harness.run_service.submit(
            task="Child task",
            idempotency_key="missing-parent",
            agent_id="default",
            parent_run_id="00000000-0000-4000-8000-999999999999",
        )

    assert harness.repository.runs_by_id == {}
    assert harness.audit_repository.events == []


async def test_invalid_agent_id_returns_422_without_creating_a_run() -> None:
    harness = ApiHarness()

    async with harness.client() as client:
        response = await client.post(
            "/runs",
            json={"task": "Read notes", "idempotency_key": "bad-agent", "agent_id": "Bad/Id"},
        )

    assert response.status_code == 422
    assert harness.config_source.availability_checks == 0
    assert harness.repository.runs_by_id == {}


async def test_missing_or_invalid_agent_profile_returns_structured_503() -> None:
    harness = ApiHarness()

    async with harness.client() as client:
        missing_profile = await client.post(
            "/runs",
            json={
                "task": "Read notes",
                "idempotency_key": "missing-profile",
                "agent_id": "missing-agent",
            },
        )
        harness.config_source.configs["agent.profile.default"] = ConfigDocument(
            data_id="agent.profile.default",
            group="DEFAULT_GROUP",
            namespace="public",
            content="id: default\nprompt: [\n",
            md5="bad",
            config_type="yaml",
        )
        invalid_profile = await client.post(
            "/runs",
            json={"task": "Read notes", "idempotency_key": "invalid-profile"},
        )
        harness.config_source.configs["agent.profile.default"] = ConfigDocument(
            data_id="agent.profile.default",
            group="DEFAULT_GROUP",
            namespace="public",
            content=build_profile_yaml(
                agent_id="default",
                name="Bad schema",
                prompt={"key": "unit-prompt", "label": "latest"},
                skills=[],
                output_schema={
                    "type": "object",
                    "properties": {"x": {"oneOf": [{"type": "string"}]}},
                },
            ),
            md5="bad-schema",
            config_type="yaml",
        )
        invalid_schema = await client.post(
            "/runs",
            json={"task": "Read notes", "idempotency_key": "invalid-schema"},
        )
        del harness.config_source.prompts[(TEST_PROMPT_KEY, "1.0.0")]
        harness.config_source.configs["agent.profile.default"] = ConfigDocument(
            data_id="agent.profile.default",
            group="DEFAULT_GROUP",
            namespace="public",
            content=build_profile_yaml(
                agent_id="default",
                name="Missing prompt",
                prompt={"key": "unit-prompt", "label": "latest"},
                skills=[],
                output_schema=TEST_OUTPUT_SCHEMA,
            ),
            md5="ok",
            config_type="yaml",
        )
        missing_prompt = await client.post(
            "/runs",
            json={"task": "Read notes", "idempotency_key": "missing-prompt"},
        )

    assert missing_profile.status_code == 503
    assert missing_profile.json()["error"]["code"] == "agent_profile_not_found"
    assert "agent.profile.missing-agent" in missing_profile.json()["error"]["message"]
    assert invalid_profile.status_code == 503
    assert invalid_profile.json()["error"]["code"] == "agent_profile_invalid"
    assert invalid_schema.status_code == 503
    assert invalid_schema.json()["error"]["code"] == "output_schema_invalid"
    assert "agent.profile.default" in invalid_schema.json()["error"]["message"]
    assert missing_prompt.status_code == 503
    assert missing_prompt.json()["error"]["code"] == "prompt_not_found"
    assert TEST_PROMPT_KEY in missing_prompt.json()["error"]["message"]
    assert harness.repository.runs_by_id == {}
    assert harness.audit_repository.events == []


async def test_cancel_queued_run_returns_cancelled_run_and_audit_event() -> None:
    harness = ApiHarness()

    async with harness.client() as client:
        created = await client.post(
            "/runs", json={"task": "Read notes", "idempotency_key": "cancel-queued-key"}
        )
        run_id = created.json()["run_id"]
        cancelled = await client.post(f"/runs/{run_id}/cancel")
        fetched = await client.get(f"/runs/{run_id}")

    assert cancelled.status_code == 200, cancelled.text
    body = cancelled.json()
    assert body["run_id"] == run_id
    assert body["status"] == "cancelled"
    assert body["output"] is None
    assert body["error"] is None
    assert body["finished_at"] is not None
    assert fetched.json()["status"] == "cancelled"
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.RUN_CREATED,
        AuditEventType.RUN_CANCELLED,
    ]
    event = harness.audit_repository.events[-1]
    assert event.actor == "user"
    assert event.run_id == run_id
    assert event.task_id == "cancel-queued-key"
    assert event.payload["status"] == "cancelled"


async def test_cancel_waiting_hitl_run_closes_pending_requests() -> None:
    harness = ApiHarness()
    run_id, hitl_id = await _waiting_approval(harness, key="cancel-hitl-key")

    async with harness.client() as client:
        cancelled = await client.post(f"/runs/{run_id}/cancel")
        pending = await client.get("/hitl", params={"status": "pending"})
        closed = await client.get("/hitl", params={"status": "cancelled"})
        late_resolve = await client.post(f"/hitl/{hitl_id}/resolve", json={"approved": True})

    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    assert pending.json() == []
    assert [item["id"] for item in closed.json()] == [hitl_id]
    assert closed.json()[0]["status"] == "cancelled"
    assert late_resolve.status_code == 409
    stored = harness.hitl_repository.requests[hitl_id]
    assert stored.status.value == "cancelled"
    assert stored.resolved_at is not None


async def test_cancel_running_run_releases_claimed_ledger_lease() -> None:
    harness = ApiHarness()
    async with harness.client() as client:
        created = await client.post(
            "/runs", json={"task": "Save Dune", "idempotency_key": "cancel-running-key"}
        )
        run_id = RunId(created.json()["run_id"])
        await harness.repository.claim_next_queued(agent_id=TEST_AGENT_ID)
        ledger_service = LedgerService(
            harness.ledger_repository, harness.audit_service, harness.clock, harness.ids
        )
        claim = await ledger_service.claim(
            run_id=run_id,
            task_id="cancel-running-key",
            tool_name="create_entities",
            args={"entities": [{"name": "Dune"}]},
        )
        assert claim.owner_id is not None
        key = claim.entry.idempotency_key
        owner = claim.owner_id

        cancelled = await client.post(f"/runs/{run_id}/cancel")

    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    entry = harness.ledger_repository.entries[key]
    assert entry.status.value == "claimed"
    assert entry.owner_id is None
    assert entry.lease_expires_at is not None
    assert entry.lease_expires_at <= harness.clock.now()
    # The released Lease is immediately take-overable with a new attempt.
    takeover = await harness.ledger_repository.takeover(
        idempotency_key=key,
        run_id=run_id,
        task_id="cancel-running-key",
        tool_name="create_entities",
        args_hash=entry.args_hash,
        owner_id=type(owner)("new-owner"),
        now=harness.clock.now(),
        lease_expires_at=harness.clock.now() + timedelta(seconds=60),
    )
    assert takeover is not None
    assert takeover.attempt == 2


async def test_cancel_terminal_or_unknown_run_returns_409_404_422() -> None:
    harness = ApiHarness()
    async with harness.client() as client:
        created = await client.post(
            "/runs", json={"task": "Read notes", "idempotency_key": "cancel-terminal-key"}
        )
        run_id = RunId(created.json()["run_id"])
        await harness.repository.claim_next_queued(agent_id=TEST_AGENT_ID)
        finished = datetime(2026, 12, 27, 12, 5, 0, tzinfo=UTC)
        await harness.repository.complete(
            run_id,
            output=VALID_OUTPUT,
            message_history=[],
            usage=RunUsage(steps=1, input_tokens=10, output_tokens=2, started_at=finished),
            finished_at=finished,
        )
        terminal = await client.post(f"/runs/{run_id}/cancel")
        unknown = await client.post("/runs/00000000-0000-4000-8000-999999999999/cancel")
        malformed = await client.post("/runs/not-a-uuid/cancel")

        second_created = await client.post(
            "/runs", json={"task": "Read notes", "idempotency_key": "cancel-twice-key"}
        )
        second_id = second_created.json()["run_id"]
        first_cancel = await client.post(f"/runs/{second_id}/cancel")
        second_cancel = await client.post(f"/runs/{second_id}/cancel")

    assert terminal.status_code == 409
    assert unknown.status_code == 404
    assert malformed.status_code == 422
    assert first_cancel.status_code == 200
    assert second_cancel.status_code == 409
    cancelled_events = [
        event
        for event in harness.audit_repository.events
        if event.event_type is AuditEventType.RUN_CANCELLED
    ]
    assert len(cancelled_events) == 1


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


async def _waiting_approval(harness: ApiHarness, *, key: str = "approval-key") -> tuple[RunId, str]:
    async with harness.client() as client:
        created = await client.post("/runs", json={"task": "Save Dune", "idempotency_key": key})
    run_id = RunId(created.json()["run_id"])
    await harness.repository.claim_next_queued(agent_id=TEST_AGENT_ID)
    await harness.repository.pause_for_hitl(
        run_id,
        conversation={"messages": [], "deferred_tool_requests": {"approvals": []}},
        message_history=[],
        usage=RunUsage(),
        updated_at=harness.clock.now(),
    )
    request, created_ok = await harness.hitl_service.request_approval(
        run_id=run_id,
        tool_call_id="call_write_1",
        tool_name="create_entities",
        args={"entities": [{"name": "Dune"}]},
    )
    assert created_ok is True
    return run_id, request.id


async def test_resolve_hitl_approves_once_updates_run_queue_and_audit() -> None:
    harness = ApiHarness()
    run_id, hitl_id = await _waiting_approval(harness)

    async with harness.client() as client:
        response = await client.post(
            f"/hitl/{hitl_id}/resolve",
            json={"approved": True, "comment": "  save it  "},
        )
        resolved_queue = await client.get("/hitl", params={"status": "resolved"})
        pending_queue = await client.get("/hitl", params={"status": "pending"})
        repeat = await client.post(f"/hitl/{hitl_id}/resolve", json={"approved": False})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == hitl_id
    assert body["run_id"] == str(run_id)
    assert body["kind"] == "approval"
    assert body["status"] == "resolved"
    assert body["response"] == {"approved": True, "comment": "save it"}
    assert body["decided_by"] == "user"
    assert isinstance(body["resolved_at"], str)
    assert [item["id"] for item in resolved_queue.json()] == [hitl_id]
    assert pending_queue.json() == []

    assert repeat.status_code == 409
    stored = harness.hitl_repository.requests[hitl_id]
    assert stored.response == {"approved": True, "comment": "save it"}
    resolved_events = [
        event
        for event in harness.audit_repository.events
        if event.event_type == AuditEventType.HITL_RESOLVED
    ]
    assert len(resolved_events) == 1
    event = resolved_events[0]
    assert event.run_id == run_id
    assert event.task_id == "approval-key"
    assert event.hitl_request_id == hitl_id
    assert event.payload["decision"] == "approved"
    assert event.payload["tool_name"] == "create_entities"
    assert "Dune" not in str(event.payload)


async def test_resolve_hitl_rejects_approval_once() -> None:
    harness = ApiHarness()
    _run_id, hitl_id = await _waiting_approval(harness, key="reject-key")

    async with harness.client() as client:
        response = await client.post(
            f"/hitl/{hitl_id}/resolve", json={"approved": False, "comment": "нельзя"}
        )
        repeat = await client.post(f"/hitl/{hitl_id}/resolve", json={"approved": True})

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "resolved"
    assert response.json()["response"] == {"approved": False, "comment": "нельзя"}
    assert repeat.status_code == 409
    event = harness.audit_repository.events[-1]
    assert event.event_type == AuditEventType.HITL_RESOLVED
    assert event.payload["decision"] == "rejected"


async def test_resolve_hitl_expires_after_ttl_fails_waiting_run_and_returns_409() -> None:
    harness = ApiHarness()
    run_id, hitl_id = await _waiting_approval(harness, key="expired-key")
    harness.clock.advance(timedelta(hours=24))

    async with harness.client() as client:
        response = await client.post(f"/hitl/{hitl_id}/resolve", json={"approved": True})
        expired_queue = await client.get("/hitl", params={"status": "expired"})
        repeat = await client.post(f"/hitl/{hitl_id}/resolve", json={"approved": True})
        run_response = await client.get(f"/runs/{run_id}")

    assert response.status_code == 409
    assert "expired" in response.json()["detail"]
    assert repeat.status_code == 409
    assert [item["id"] for item in expired_queue.json()] == [hitl_id]
    assert expired_queue.json()[0]["status"] == "expired"
    run = run_response.json()
    assert run["status"] == "failed"
    assert run["error"] == {
        "code": "hitl_expired",
        "message": run["error"]["message"],
    }
    assert "expired" in run["error"]["message"]
    assert [event.event_type for event in harness.audit_repository.events] == [
        AuditEventType.RUN_CREATED,
        AuditEventType.HITL_EXPIRED,
    ]
    assert harness.audit_repository.events[-1].actor == "runtime"


async def test_resolve_hitl_returns_404_422_and_rejects_unsupported_kind() -> None:
    harness = ApiHarness()
    run_id, hitl_id = await _waiting_approval(harness, key="validation-key")
    verification, _ = await harness.hitl_service.request_verification(
        run_id=run_id,
        tool_name="create_entities",
        args={"x": 1},
        reason="ambiguous",
        error_code="verification_unknown",
        idempotency_key=LedgerKey("a" * 64),
    )

    async with harness.client() as client:
        unknown = await client.post(
            "/hitl/00000000-0000-4000-8000-999999999999/resolve",
            json={"approved": True},
        )
        malformed = await client.post("/hitl/not-a-uuid/resolve", json={"approved": True})
        missing = await client.post(f"/hitl/{hitl_id}/resolve", json={})
        wrong_type = await client.post(f"/hitl/{hitl_id}/resolve", json={"approved": "yes"})
        extra_field = await client.post(
            f"/hitl/{hitl_id}/resolve", json={"approved": True, "confirmed": True}
        )
        unsupported = await client.post(f"/hitl/{verification.id}/resolve", json={"approved": True})
        text_with_comment = await client.post(
            f"/hitl/{verification.id}/resolve", json={"text": "answer", "comment": "extra"}
        )

    assert unknown.status_code == 404
    assert malformed.status_code == 422
    assert missing.status_code == 422
    assert wrong_type.status_code == 422
    assert extra_field.status_code == 422
    assert unsupported.status_code == 422
    assert text_with_comment.status_code == 422
    assert harness.hitl_repository.requests[hitl_id].status.value == "pending"


async def test_resolve_hitl_answers_input_request_once_and_returns_text() -> None:
    harness = ApiHarness()
    run_id, _approval_id = await _waiting_approval(harness, key="input-key")
    question, _created = await harness.hitl_service.request_input(
        run_id=run_id, tool_call_id="call_ask_1", question="Which token?"
    )

    async with harness.client() as client:
        wrong = await client.post(f"/hitl/{question.id}/resolve", json={"approved": True})
        response = await client.post(f"/hitl/{question.id}/resolve", json={"text": "  Dune  "})
        repeat = await client.post(f"/hitl/{question.id}/resolve", json={"text": "again"})
        pending_queue = await client.get("/hitl", params={"status": "pending"})

    assert wrong.status_code == 422
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "input"
    assert body["status"] == "resolved"
    assert body["response"] == {"text": "Dune"}
    assert body["decided_by"] == "user"
    assert repeat.status_code == 409
    assert all(item["id"] != question.id for item in pending_queue.json())
    event = harness.audit_repository.events[-1]
    assert event.event_type == AuditEventType.HITL_RESOLVED
    assert event.payload["kind"] == "input"
    assert event.payload["decision"] == "answered"


async def test_resolve_hitl_confirms_or_rejects_verification_once() -> None:
    harness = ApiHarness()
    run_id, _approval_id = await _waiting_approval(harness, key="verification-key")
    first, _ = await harness.hitl_service.request_post_action_verification(
        run_id=run_id,
        tool_call_id="call_write_verify_1",
        tool_name="create_entities",
        args={"entities": [{"name": "Dune"}]},
        idempotency_key=LedgerKey("b" * 64),
        read_back=VerificationResult(
            outcome=VerificationOutcome.APPLIED, result={"entities": [{"name": "Dune"}]}
        ),
    )
    second, _ = await harness.hitl_service.request_post_action_verification(
        run_id=run_id,
        tool_call_id="call_write_verify_2",
        tool_name="add_observations",
        args={"observations": []},
        idempotency_key=LedgerKey("c" * 64),
        read_back=VerificationResult(outcome=VerificationOutcome.UNKNOWN),
    )

    async with harness.client() as client:
        wrong_kind = await client.post(f"/hitl/{first.id}/resolve", json={"approved": True})
        confirmed = await client.post(
            f"/hitl/{first.id}/resolve", json={"confirmed": True, "comment": "ok"}
        )
        repeat = await client.post(f"/hitl/{first.id}/resolve", json={"confirmed": False})
        rejected = await client.post(
            f"/hitl/{second.id}/resolve",
            json={"confirmed": False, "comment": "wrong graph"},
        )
        run_response = await client.get(f"/runs/{run_id}")

    assert wrong_kind.status_code == 422
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["kind"] == "verification"
    assert confirmed.json()["response"] == {"confirmed": True, "comment": "ok"}
    assert repeat.status_code == 409
    assert rejected.status_code == 200, rejected.text
    rejected_body = rejected.json()
    assert rejected_body["response"] == {"confirmed": False, "comment": "wrong graph"}
    run = run_response.json()
    assert run["status"] == "failed"
    assert run["error"]["code"] == "verification_rejected"
    assert "wrong graph" in run["error"]["message"]
    decisions_events = [
        event
        for event in harness.audit_repository.events
        if event.event_type == AuditEventType.HITL_RESOLVED
    ]
    assert [event.payload["decision"] for event in decisions_events] == [
        "confirmed",
        "rejected",
    ]
    assert all("wrong graph" not in str(event.payload) for event in decisions_events)
