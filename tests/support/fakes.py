"""Deterministic in-memory fakes for application and API tests."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from agent_runtime.application.agent_config import AgentConfigResolver
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import HitlStateConflictError, RunStateConflictError
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ports import (
    A2ADelegationResult,
    Clock,
    ConfigDocument,
    PromptDocument,
    SkillDocument,
)
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.domain.audit import AuditEvent, AuditEventDraft
from agent_runtime.domain.budgets import RunBudget, RunUsage
from agent_runtime.domain.errors import RunError
from agent_runtime.domain.hitl import (
    HitlDraft,
    HitlKind,
    HitlRequest,
    HitlRequestId,
    HitlStatus,
    is_post_action_verification,
    require_hitl_transition,
)
from agent_runtime.domain.ledger import (
    ArgsHash,
    LeaseOwnerId,
    LedgerDraft,
    LedgerEntry,
    LedgerKey,
    LedgerStatus,
)
from agent_runtime.domain.runs import (
    IdempotencyKey,
    JsonValue,
    Run,
    RunDraft,
    RunId,
    RunStatus,
    parse_task,
    require_transition,
)


class FakeClock:
    """Clock that advances by a fixed tick on every read so ordering is deterministic."""

    def __init__(self, start: datetime | None = None, tick_s: float = 1.0) -> None:
        self._now = start or datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
        self._tick = timedelta(seconds=tick_s)

    def now(self) -> datetime:
        current = self._now
        self._now = self._now + self._tick
        return current

    def advance(self, delta: timedelta) -> None:
        """Move the clock forward explicitly for Lease/heartbeat tests."""
        self._now = self._now + delta


class SequentialIdGenerator:
    """Deterministic UUID-like id generator."""

    def __init__(self) -> None:
        self._counter = 0

    def new_id(self) -> str:
        self._counter += 1
        return f"00000000-0000-4000-8000-{self._counter:012d}"


class InMemoryRunRepository:
    """In-memory RunRepository fake preserving idempotency and status invariants."""

    def __init__(
        self,
        clock: Clock | None = None,
        *,
        hitl_repository: "InMemoryHitlRepository | None" = None,
        audit_repository: "InMemoryAuditRepository | None" = None,
        ledger_repository: "InMemoryLedgerRepository | None" = None,
    ) -> None:
        self.runs_by_id: dict[str, Run] = {}
        self.runs_by_key: dict[tuple[str, str], str] = {}
        self.hitl_repository = (
            hitl_repository if hitl_repository is not None else InMemoryHitlRepository()
        )
        self.audit_repository = (
            audit_repository if audit_repository is not None else InMemoryAuditRepository()
        )
        self.ledger_repository = ledger_repository
        self._clock = clock or FakeClock()

    async def create_if_absent(self, draft: RunDraft) -> tuple[Run, bool]:
        conflict_key = (str(draft.agent_id), str(draft.idempotency_key))
        existing_id = self.runs_by_key.get(conflict_key)
        if existing_id is not None:
            return self.runs_by_id[existing_id], False
        run = Run(
            id=draft.id,
            agent_id=draft.agent_id,
            idempotency_key=draft.idempotency_key,
            input=draft.input,
            status=RunStatus.QUEUED,
            output=None,
            error=None,
            message_history=[],
            budget=draft.budget,
            usage=RunUsage(),
            created_at=draft.created_at,
            updated_at=draft.created_at,
            finished_at=None,
            profile_snapshot=draft.profile_snapshot,
            parent_run_id=draft.parent_run_id,
        )
        self.runs_by_id[draft.id] = run
        self.runs_by_key[conflict_key] = draft.id
        return run, True

    async def get(self, run_id: RunId) -> Run | None:
        return self.runs_by_id.get(run_id)

    async def get_status(self, run_id: RunId) -> RunStatus | None:
        run = self.runs_by_id.get(run_id)
        return None if run is None else run.status

    async def cancel_run(
        self,
        run_id: RunId,
        *,
        cancelled_at: datetime,
        audit_event: AuditEventDraft,
    ) -> Run | None:
        current = self.runs_by_id.get(run_id)
        if current is None or current.status.is_terminal:
            return None
        require_transition(current.status, RunStatus.CANCELLED)
        cancelled = replace(
            current,
            status=RunStatus.CANCELLED,
            output=None,
            error=None,
            updated_at=cancelled_at,
            finished_at=cancelled_at,
        )
        for request in list(self.hitl_repository.requests.values()):
            if request.run_id != run_id or request.status is not HitlStatus.PENDING:
                continue
            require_hitl_transition(request.status, HitlStatus.CANCELLED)
            self.hitl_repository.requests[request.id] = replace(
                request,
                status=HitlStatus.CANCELLED,
                response=None,
                decided_by=None,
                resolved_at=cancelled_at,
            )
        if self.ledger_repository is not None:
            for key, entry in list(self.ledger_repository.entries.items()):
                if entry.run_id != run_id or entry.status is not LedgerStatus.CLAIMED:
                    continue
                self.ledger_repository.entries[key] = replace(
                    entry, owner_id=None, lease_expires_at=cancelled_at
                )
        await self.audit_repository.append(audit_event)
        self.runs_by_id[run_id] = cancelled
        return cancelled

    async def get_by_idempotency_key(
        self, *, agent_id: AgentId, idempotency_key: IdempotencyKey
    ) -> Run | None:
        existing_id = self.runs_by_key.get((str(agent_id), str(idempotency_key)))
        return None if existing_id is None else self.runs_by_id.get(existing_id)

    async def claim_next_queued(self, *, agent_id: AgentId) -> Run | None:
        queued = sorted(
            (
                run
                for run in self.runs_by_id.values()
                if run.status is RunStatus.QUEUED and run.agent_id == agent_id
            ),
            key=lambda run: (run.created_at, run.id),
        )
        if not queued:
            return None
        current = queued[0]
        require_transition(current.status, RunStatus.RUNNING)
        claimed = replace(current, status=RunStatus.RUNNING, updated_at=self._clock.now())
        self.runs_by_id[claimed.id] = claimed
        return claimed

    async def claim_next_resumable(self, *, agent_id: AgentId, now: datetime) -> Run | None:
        hitl = self.hitl_repository
        candidates = sorted(
            (
                run
                for run in self.runs_by_id.values()
                if run.status is RunStatus.WAITING_HITL and run.agent_id == agent_id
            ),
            key=lambda run: (run.updated_at, run.id),
        )
        for current in candidates:
            requests = [
                request for request in hitl.requests.values() if request.run_id == current.id
            ]
            if any(request.status is HitlStatus.PENDING for request in requests):
                continue
            if any(request.status is HitlStatus.EXPIRED for request in requests):
                continue
            if not any(_is_resumable_decision(request) for request in requests):
                continue
            require_transition(current.status, RunStatus.RUNNING)
            claimed = replace(current, status=RunStatus.RUNNING, updated_at=now)
            self.runs_by_id[claimed.id] = claimed
            return claimed
        return None

    async def recover_interrupted_runs(self, *, agent_id: AgentId, updated_at: datetime) -> None:
        for current in list(self.runs_by_id.values()):
            if current.agent_id != agent_id or current.status is not RunStatus.RUNNING:
                continue
            target = (
                RunStatus.WAITING_HITL if current.conversation is not None else RunStatus.QUEUED
            )
            require_transition(current.status, target)
            self.runs_by_id[current.id] = replace(current, status=target, updated_at=updated_at)

    async def list_waiting_hitl_with_expired_hitl(self) -> list[Run]:
        expired_run_ids = {
            request.run_id
            for request in self.hitl_repository.requests.values()
            if request.status is HitlStatus.EXPIRED
        }
        return sorted(
            (
                run
                for run in self.runs_by_id.values()
                if run.status is RunStatus.WAITING_HITL and run.id in expired_run_ids
            ),
            key=lambda run: (run.updated_at, run.id),
        )

    async def update_usage(self, run_id: RunId, *, usage: RunUsage, updated_at: datetime) -> None:
        current = self._require_running(run_id)
        self.runs_by_id[run_id] = replace(current, usage=usage, updated_at=updated_at)

    async def pause_for_hitl(
        self,
        run_id: RunId,
        *,
        conversation: JsonValue,
        message_history: JsonValue,
        usage: RunUsage,
        updated_at: datetime,
    ) -> None:
        current = self._require_running(run_id)
        require_transition(current.status, RunStatus.WAITING_HITL)
        self.runs_by_id[run_id] = replace(
            current,
            status=RunStatus.WAITING_HITL,
            output=None,
            error=None,
            message_history=message_history,
            conversation=conversation,
            usage=usage,
            updated_at=updated_at,
            finished_at=None,
        )

    async def fail_waiting_hitl(
        self,
        run_id: RunId,
        *,
        error: RunError,
        finished_at: datetime,
    ) -> Run | None:
        current = self.runs_by_id.get(run_id)
        if current is None or current.status is not RunStatus.WAITING_HITL:
            return None
        require_transition(current.status, RunStatus.FAILED)
        failed = replace(
            current,
            status=RunStatus.FAILED,
            output=None,
            error=error,
            updated_at=finished_at,
            finished_at=finished_at,
        )
        self.runs_by_id[run_id] = failed
        return failed

    async def resolve_rejected_verification(
        self,
        hitl_id: HitlRequestId,
        *,
        response: JsonValue,
        decided_by: str | None,
        resolved_at: datetime,
        now: datetime,
        error: RunError,
        finished_at: datetime,
    ) -> HitlRequest | None:
        current = self.hitl_repository.requests.get(hitl_id)
        if current is None or current.status is not HitlStatus.PENDING:
            return None
        if current.expires_at is not None and current.expires_at <= now:
            return None
        require_hitl_transition(current.status, HitlStatus.RESOLVED)
        resolved = replace(
            current,
            status=HitlStatus.RESOLVED,
            response=response,
            decided_by=decided_by,
            resolved_at=resolved_at,
        )
        run = self.runs_by_id.get(current.run_id)
        if run is not None and run.status is RunStatus.WAITING_HITL:
            require_transition(run.status, RunStatus.FAILED)
            self.runs_by_id[run.id] = replace(
                run,
                status=RunStatus.FAILED,
                output=None,
                error=error,
                updated_at=finished_at,
                finished_at=finished_at,
            )
        self.hitl_repository.requests[hitl_id] = resolved
        return resolved

    async def release_resumed(self, run_id: RunId, *, updated_at: datetime) -> None:
        current = self._require_running(run_id)
        require_transition(current.status, RunStatus.WAITING_HITL)
        self.runs_by_id[run_id] = replace(
            current, status=RunStatus.WAITING_HITL, updated_at=updated_at
        )

    async def complete(
        self,
        run_id: RunId,
        *,
        output: dict[str, JsonValue],
        message_history: JsonValue,
        usage: RunUsage,
        finished_at: datetime,
    ) -> None:
        current = self._require_running(run_id)
        require_transition(current.status, RunStatus.COMPLETED)
        self.runs_by_id[run_id] = replace(
            current,
            status=RunStatus.COMPLETED,
            output=output,
            error=None,
            message_history=message_history,
            usage=usage,
            updated_at=finished_at,
            finished_at=finished_at,
        )

    async def fail(
        self,
        run_id: RunId,
        *,
        error: RunError,
        message_history: JsonValue,
        usage: RunUsage,
        finished_at: datetime,
    ) -> None:
        current = self._require_running(run_id)
        require_transition(current.status, RunStatus.FAILED)
        self.runs_by_id[run_id] = replace(
            current,
            status=RunStatus.FAILED,
            output=None,
            error=error,
            message_history=message_history,
            usage=usage,
            updated_at=finished_at,
            finished_at=finished_at,
        )

    async def budget_exceeded(
        self,
        run_id: RunId,
        *,
        output: dict[str, JsonValue] | None,
        error: RunError,
        message_history: JsonValue,
        usage: RunUsage,
        finished_at: datetime,
        audit_event: AuditEventDraft,
    ) -> None:
        current = self._require_running(run_id)
        require_transition(current.status, RunStatus.BUDGET_EXCEEDED)
        # Append the audit event before mutating the Run so an append failure leaves it running.
        await self.audit_repository.append(audit_event)
        self.runs_by_id[run_id] = replace(
            current,
            status=RunStatus.BUDGET_EXCEEDED,
            output=output,
            error=error,
            message_history=message_history,
            usage=usage,
            updated_at=finished_at,
            finished_at=finished_at,
        )

    async def requeue(self, run_id: RunId, *, updated_at: datetime) -> None:
        current = self._require_running(run_id)
        require_transition(current.status, RunStatus.QUEUED)
        self.runs_by_id[run_id] = replace(current, status=RunStatus.QUEUED, updated_at=updated_at)

    def _require_running(self, run_id: RunId) -> Run:
        current = self.runs_by_id.get(run_id)
        if current is None:
            raise RunStateConflictError(f"run {run_id} was not found")
        if current.status is not RunStatus.RUNNING:
            raise RunStateConflictError(f"run {run_id} is not running ({current.status})")
        return current


def _verification_confirmed(request: HitlRequest) -> bool:
    response = request.response
    return isinstance(response, dict) and response.get("confirmed") is True


def _is_resumable_decision(request: HitlRequest) -> bool:
    if request.status is not HitlStatus.RESOLVED:
        return False
    if request.kind is not HitlKind.VERIFICATION:
        return True
    return _verification_confirmed(request) and is_post_action_verification(request)


class InMemoryAuditRepository:
    """Append-only in-memory AuditRepository fake."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    async def append(self, draft: AuditEventDraft) -> AuditEvent:
        event = AuditEvent(
            id=len(self.events) + 1,
            occurred_at=draft.occurred_at,
            run_id=draft.run_id,
            task_id=draft.task_id,
            event_type=draft.event_type,
            actor=draft.actor,
            tool_name=draft.tool_name,
            hitl_request_id=draft.hitl_request_id,
            payload=dict(draft.payload),
        )
        self.events.append(event)
        return event

    async def list_for_run(self, run_id: RunId) -> list[AuditEvent]:
        return [event for event in self.events if event.run_id == run_id]


class InMemoryHitlRepository:
    """In-memory HitlRepository fake preserving the (run, kind, tool_call_id) uniqueness."""

    def __init__(self) -> None:
        self.requests: dict[str, HitlRequest] = {}

    async def create_if_absent(self, draft: HitlDraft) -> tuple[HitlRequest, bool]:
        for existing in self.requests.values():
            if (
                existing.run_id == draft.run_id
                and existing.kind is draft.kind
                and existing.tool_call_id == draft.tool_call_id
            ):
                return existing, False
        request = HitlRequest(
            id=draft.id,
            run_id=draft.run_id,
            kind=draft.kind,
            tool_call_id=draft.tool_call_id,
            tool_name=draft.tool_name,
            payload=dict(draft.payload),
            status=HitlStatus.PENDING,
            response=None,
            decided_by=None,
            expires_at=draft.expires_at,
            created_at=draft.created_at,
            resolved_at=None,
        )
        existing_same_id = self.requests.get(draft.id)
        if existing_same_id is not None:
            raise HitlStateConflictError(f"HITL request {draft.id} already exists")
        self.requests[draft.id] = request
        return request, True

    async def get(self, hitl_id: HitlRequestId) -> HitlRequest | None:
        return self.requests.get(hitl_id)

    async def list_by_status(self, status: HitlStatus) -> list[HitlRequest]:
        return sorted(
            (request for request in self.requests.values() if request.status is status),
            key=lambda request: (request.created_at, request.id),
        )

    async def list_by_run(self, run_id: RunId) -> list[HitlRequest]:
        return sorted(
            (request for request in self.requests.values() if request.run_id == run_id),
            key=lambda request: (request.created_at, request.id),
        )

    async def resolve_if_pending(
        self,
        hitl_id: HitlRequestId,
        *,
        response: JsonValue,
        decided_by: str | None,
        resolved_at: datetime,
        now: datetime,
    ) -> HitlRequest | None:
        current = self.requests.get(hitl_id)
        if current is None or current.status is not HitlStatus.PENDING:
            return None
        if current.expires_at is not None and current.expires_at <= now:
            return None
        require_hitl_transition(current.status, HitlStatus.RESOLVED)
        resolved = replace(
            current,
            status=HitlStatus.RESOLVED,
            response=response,
            decided_by=decided_by,
            resolved_at=resolved_at,
        )
        self.requests[hitl_id] = resolved
        return resolved

    async def expire_if_pending(
        self, hitl_id: HitlRequestId, *, now: datetime
    ) -> HitlRequest | None:
        current = self.requests.get(hitl_id)
        if current is None or current.status is not HitlStatus.PENDING:
            return None
        if current.expires_at is None or current.expires_at > now:
            return None
        require_hitl_transition(current.status, HitlStatus.EXPIRED)
        expired = replace(
            current,
            status=HitlStatus.EXPIRED,
            response=None,
            decided_by=None,
            resolved_at=now,
        )
        self.requests[hitl_id] = expired
        return expired

    async def expire_due(self, *, now: datetime) -> list[HitlRequest]:
        due = sorted(
            (
                request
                for request in self.requests.values()
                if request.status is HitlStatus.PENDING
                and request.expires_at is not None
                and request.expires_at <= now
            ),
            key=lambda request: (request.created_at, request.id),
        )
        expired: list[HitlRequest] = []
        for current in due:
            require_hitl_transition(current.status, HitlStatus.EXPIRED)
            updated = replace(
                current,
                status=HitlStatus.EXPIRED,
                response=None,
                decided_by=None,
                resolved_at=now,
            )
            self.requests[current.id] = updated
            expired.append(updated)
        return expired


class InMemoryLedgerRepository:
    """In-memory LedgerRepository fake mirroring atomic claim, takeover and owner checks."""

    def __init__(self) -> None:
        self.entries: dict[LedgerKey, LedgerEntry] = {}

    async def insert_claim(self, draft: LedgerDraft) -> LedgerEntry | None:
        if draft.idempotency_key in self.entries:
            return None
        entry = LedgerEntry(
            idempotency_key=draft.idempotency_key,
            run_id=draft.run_id,
            task_id=draft.task_id,
            tool_name=draft.tool_name,
            args_hash=draft.args_hash,
            status=LedgerStatus.CLAIMED,
            owner_id=draft.owner_id,
            attempt=1,
            lease_expires_at=draft.lease_expires_at,
            result=None,
            error=None,
            claimed_at=draft.claimed_at,
            completed_at=None,
        )
        self.entries[draft.idempotency_key] = entry
        return entry

    async def get(self, idempotency_key: LedgerKey) -> LedgerEntry | None:
        return self.entries.get(idempotency_key)

    async def takeover(
        self,
        *,
        idempotency_key: LedgerKey,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        args_hash: ArgsHash,
        owner_id: LeaseOwnerId,
        now: datetime,
        lease_expires_at: datetime,
    ) -> LedgerEntry | None:
        current = self.entries.get(idempotency_key)
        if current is None or current.status is not LedgerStatus.CLAIMED:
            return None
        if current.lease_expires_at is None or not current.lease_expires_at < now:
            return None
        taken = replace(
            current,
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            args_hash=args_hash,
            owner_id=owner_id,
            attempt=current.attempt + 1,
            lease_expires_at=lease_expires_at,
            result=None,
            error=None,
            claimed_at=now,
            completed_at=None,
        )
        self.entries[idempotency_key] = taken
        return taken

    async def heartbeat(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        lease_expires_at: datetime,
    ) -> LedgerEntry | None:
        current = self.entries.get(idempotency_key)
        if current is None or current.status is not LedgerStatus.CLAIMED:
            return None
        if current.owner_id != owner_id:
            return None
        renewed = replace(current, lease_expires_at=lease_expires_at)
        self.entries[idempotency_key] = renewed
        return renewed

    async def release_lease(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        released_at: datetime,
    ) -> LedgerEntry | None:
        current = self.entries.get(idempotency_key)
        if current is None or current.status is not LedgerStatus.CLAIMED:
            return None
        if current.owner_id != owner_id:
            return None
        released = replace(current, owner_id=None, lease_expires_at=released_at)
        self.entries[idempotency_key] = released
        return released

    async def complete(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        result: JsonValue,
        completed_at: datetime,
    ) -> LedgerEntry | None:
        return self._finish(
            idempotency_key=idempotency_key,
            owner_id=owner_id,
            status=LedgerStatus.COMPLETED,
            result=result,
            error=None,
            completed_at=completed_at,
        )

    async def fail(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        error: JsonValue,
        completed_at: datetime,
    ) -> LedgerEntry | None:
        return self._finish(
            idempotency_key=idempotency_key,
            owner_id=owner_id,
            status=LedgerStatus.FAILED,
            result=None,
            error=error,
            completed_at=completed_at,
        )

    async def mark_uncertain(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        error: JsonValue,
        completed_at: datetime,
    ) -> LedgerEntry | None:
        return self._finish(
            idempotency_key=idempotency_key,
            owner_id=owner_id,
            status=LedgerStatus.UNCERTAIN,
            result=None,
            error=error,
            completed_at=completed_at,
        )

    def _finish(
        self,
        *,
        idempotency_key: LedgerKey,
        owner_id: LeaseOwnerId,
        status: LedgerStatus,
        result: JsonValue,
        error: JsonValue,
        completed_at: datetime,
    ) -> LedgerEntry | None:
        current = self.entries.get(idempotency_key)
        if current is None or current.status is not LedgerStatus.CLAIMED:
            return None
        if current.owner_id != owner_id:
            return None
        finished = replace(
            current,
            status=status,
            result=result,
            error=error,
            completed_at=completed_at,
            lease_expires_at=None,
        )
        self.entries[idempotency_key] = finished
        return finished


class RecordingA2AClient:
    """Fake A2ADelegationClient that records every outbound SendMessage call."""

    def __init__(
        self,
        *,
        result: A2ADelegationResult | None = None,
        error: Exception | None = None,
    ) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict[str, object]] = []

    async def send_message(
        self,
        *,
        agent_card_url: str,
        message_id: str,
        text: str,
        metadata: Mapping[str, str],
    ) -> A2ADelegationResult:
        self.calls.append(
            {
                "agent_card_url": agent_card_url,
                "message_id": message_id,
                "text": text,
                "metadata": dict(metadata),
            }
        )
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


def make_profile_document(agent_id: str, content: str, *, md5: str | None = None) -> ConfigDocument:
    """Build a Nacos Agent Profile ConfigDocument fixture."""
    data_id = f"agent.profile.{agent_id}"
    return ConfigDocument(
        data_id=data_id,
        group="DEFAULT_GROUP",
        namespace="public",
        content=content,
        md5=md5,
        config_type="yaml",
    )


class FakeConfigSource:
    """In-memory ConfigurationSource fake with a controllable availability flag."""

    def __init__(
        self,
        *,
        available: bool = True,
        configs: dict[str, ConfigDocument] | None = None,
        prompts: dict[tuple[str, str], PromptDocument] | None = None,
        prompt_labels: dict[tuple[str, str], str] | None = None,
        skills: dict[tuple[str, str], SkillDocument] | None = None,
        skill_labels: dict[tuple[str, str], str] | None = None,
    ) -> None:
        self.available = available
        self.configs = configs or {}
        self.prompts = prompts or {}
        self.prompt_labels = prompt_labels or {}
        self.skills = skills or {}
        self.skill_labels = skill_labels or {}
        self.availability_checks = 0

    def add_prompt(self, prompt: PromptDocument, *, label: str | None = None) -> None:
        self.prompts[(prompt.key, prompt.version)] = prompt
        if label is not None:
            self.prompt_labels[(prompt.key, label)] = prompt.version

    def add_skill(self, skill: SkillDocument, *, label: str | None = None) -> None:
        assert skill.version is not None
        self.skills[(skill.name, skill.version)] = skill
        if label is not None:
            self.skill_labels[(skill.name, label)] = skill.version

    def _resolve_version(
        self,
        table: Mapping[tuple[str, str], object],
        labels: dict[tuple[str, str], str],
        name: str,
        version: str | None,
        label: str | None,
    ) -> str | None:
        if version is not None:
            return version if (name, version) in table else None
        if label is not None:
            resolved = labels.get((name, label))
            if resolved is not None:
                return resolved
            if label != "latest":
                return None
        versions = sorted(key[1] for key in table if key[0] == name)
        return versions[-1] if versions else None

    async def check_available(self) -> bool:
        self.availability_checks += 1
        return self.available

    async def get_config(self, data_id: str) -> ConfigDocument | None:
        if not self.available:
            return None
        return self.configs.get(data_id)

    async def get_prompt(
        self, prompt_key: str, *, version: str | None = None, label: str | None = None
    ) -> PromptDocument | None:
        if not self.available:
            return None
        resolved = self._resolve_version(
            self.prompts, self.prompt_labels, prompt_key, version, label
        )
        if resolved is None:
            return None
        return self.prompts.get((prompt_key, resolved))

    async def get_skill(
        self, skill_name: str, *, version: str | None = None, label: str | None = None
    ) -> SkillDocument | None:
        if not self.available:
            return None
        resolved = self._resolve_version(self.skills, self.skill_labels, skill_name, version, label)
        if resolved is None:
            return None
        return self.skills.get((skill_name, resolved))


def make_test_resolver(source: FakeConfigSource) -> AgentConfigResolver:
    """Build an AgentConfigResolver wired with the standard unit-test registry/endpoints."""
    from tests.support.fixtures import TEST_DEFAULT_MODEL, TEST_MCP_SERVERS, TEST_REGISTRY

    return AgentConfigResolver(
        source,
        registry=TEST_REGISTRY,
        default_model=TEST_DEFAULT_MODEL,
        mcp_servers=TEST_MCP_SERVERS,
    )


def make_test_config_source(*, available: bool = True) -> FakeConfigSource:
    """Build a FakeConfigSource seeded with the standard unit-test profile/prompt/skills."""
    from tests.support.fixtures import (
        TEST_AGENT_ID,
        TEST_PROFILE_MD5,
        TEST_PROFILE_YAML,
        TEST_PROMPT_KEY,
        TEST_PROMPT_MD5,
        TEST_PROMPT_TEMPLATE,
        TEST_PROMPT_VARIABLES,
        TEST_PROMPT_VERSION,
        TEST_SKILL_A_CONTENT,
        TEST_SKILL_A_NAME,
        TEST_SKILL_B_CONTENT,
        TEST_SKILL_B_NAME,
        TEST_SKILL_VERSION,
    )

    source = FakeConfigSource(available=available)
    source.configs[f"agent.profile.{TEST_AGENT_ID}"] = ConfigDocument(
        data_id=f"agent.profile.{TEST_AGENT_ID}",
        group="DEFAULT_GROUP",
        namespace="public",
        content=TEST_PROFILE_YAML,
        md5=TEST_PROFILE_MD5,
        config_type="yaml",
    )
    source.add_prompt(
        PromptDocument(
            key=TEST_PROMPT_KEY,
            version=TEST_PROMPT_VERSION,
            template=TEST_PROMPT_TEMPLATE,
            md5=TEST_PROMPT_MD5,
            variables=TEST_PROMPT_VARIABLES,
        ),
        label="latest",
    )
    source.add_skill(
        SkillDocument(
            name=TEST_SKILL_A_NAME,
            content=TEST_SKILL_A_CONTENT,
            version=TEST_SKILL_VERSION,
            md5="md5-unit-skill-0",
        ),
        label="latest",
    )
    source.add_skill(
        SkillDocument(
            name=TEST_SKILL_B_NAME,
            content=TEST_SKILL_B_CONTENT,
            version=TEST_SKILL_VERSION,
            md5="md5-unit-skill-1",
        ),
        label="latest",
    )
    return source


def make_hitl_service(
    clock: FakeClock,
    *,
    hitl_repository: InMemoryHitlRepository | None = None,
    audit_repository: InMemoryAuditRepository | None = None,
    run_repository: InMemoryRunRepository | None = None,
) -> HitlService:
    """Build a HitlService wired to in-memory audit, HITL and Run repositories."""
    hitl = hitl_repository if hitl_repository is not None else InMemoryHitlRepository()
    audit = audit_repository if audit_repository is not None else InMemoryAuditRepository()
    runs = (
        run_repository
        if run_repository is not None
        else InMemoryRunRepository(clock, hitl_repository=hitl)
    )
    return HitlService(
        hitl,
        clock,
        SequentialIdGenerator(),
        audit=AuditService(audit, clock),
        runs=runs,
    )


def make_keyed_draft(run_id: str, key: str, task: str, clock: FakeClock) -> RunDraft:
    """Build a RunDraft for repository fakes in worker tests."""
    from tests.support.fixtures import TEST_AGENT_ID, make_test_snapshot

    spec = parse_task(task=task, idempotency_key=key)
    return RunDraft(
        id=RunId(run_id),
        idempotency_key=IdempotencyKey(spec.idempotency_key),
        input=spec.task,
        agent_id=TEST_AGENT_ID,
        profile_snapshot=make_test_snapshot(),
        budget=RunBudget(),
        created_at=clock.now(),
    )


__all__ = [
    "FakeClock",
    "FakeConfigSource",
    "HitlRequestId",
    "InMemoryAuditRepository",
    "InMemoryHitlRepository",
    "InMemoryLedgerRepository",
    "InMemoryRunRepository",
    "RecordingA2AClient",
    "SequentialIdGenerator",
    "make_hitl_service",
    "make_keyed_draft",
    "make_profile_document",
    "make_test_config_source",
    "make_test_resolver",
]
