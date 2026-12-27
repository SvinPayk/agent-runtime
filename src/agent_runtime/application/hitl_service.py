"""HitlService: creates pending durable HITL requests and serves the operator queue."""

from collections.abc import Mapping
from datetime import datetime

from agent_runtime.application.ports import Clock, HitlRepository, IdGenerator
from agent_runtime.domain.hitl import (
    DEFAULT_APPROVAL_TTL,
    HitlDraft,
    HitlKind,
    HitlRequest,
    HitlRequestId,
    HitlStatus,
)
from agent_runtime.domain.json import sanitize_json_object
from agent_runtime.domain.ledger import LedgerKey
from agent_runtime.domain.runs import RunId


class HitlService:
    """Application service for durable human-in-the-loop requests."""

    def __init__(self, repository: HitlRepository, clock: Clock, ids: IdGenerator) -> None:
        self._repository = repository
        self._clock = clock
        self._ids = ids

    async def request_approval(
        self,
        *,
        run_id: RunId,
        tool_call_id: str,
        tool_name: str,
        args: Mapping[str, object],
    ) -> tuple[HitlRequest, bool]:
        """Create a pending approval request with the default 24h TTL (idempotent per call)."""
        return await self._create_pending(
            run_id=run_id,
            kind=HitlKind.APPROVAL,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            payload={"args": sanitize_json_object(args)},
            created_at=self._clock.now(),
        )

    async def request_verification(
        self,
        *,
        run_id: RunId,
        tool_name: str,
        args: Mapping[str, object],
        reason: str,
        error_code: str,
        idempotency_key: LedgerKey,
        tool_call_id: str | None = None,
    ) -> tuple[HitlRequest, bool]:
        """Create a pending verification request with the default 24h TTL (idempotent per call)."""
        resolved_call_id = (
            tool_call_id
            if tool_call_id is not None and tool_call_id.strip()
            else f"ledger:{idempotency_key}"
        )
        return await self._create_pending(
            run_id=run_id,
            kind=HitlKind.VERIFICATION,
            tool_call_id=resolved_call_id,
            tool_name=tool_name,
            payload={
                "tool": tool_name,
                "args": sanitize_json_object(args),
                "reason": reason,
                "error_code": error_code,
                "idempotency_key": str(idempotency_key),
            },
            created_at=self._clock.now(),
        )

    async def list_by_status(self, status: HitlStatus) -> list[HitlRequest]:
        """Return the operator queue for one HITL status, oldest first."""
        return await self._repository.list_by_status(status)

    async def _create_pending(
        self,
        *,
        run_id: RunId,
        kind: HitlKind,
        tool_call_id: str,
        tool_name: str,
        payload: Mapping[str, object],
        created_at: datetime,
    ) -> tuple[HitlRequest, bool]:
        draft = HitlDraft(
            id=HitlRequestId(self._ids.new_id()),
            run_id=run_id,
            kind=kind,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            payload=sanitize_json_object(payload),
            expires_at=created_at + DEFAULT_APPROVAL_TTL,
            created_at=created_at,
        )
        return await self._repository.create_if_absent(draft)
