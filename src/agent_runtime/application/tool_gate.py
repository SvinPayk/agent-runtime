"""ToolGate: the single application gate every Tool call must pass before MCP execution."""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.errors import (
    ConfirmedToolFailure,
    LedgerLeaseConflictError,
    LedgerUncertainError,
    PolicyViolationError,
)
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ledger_service import LedgerClaimKind, LedgerService
from agent_runtime.application.ports import WriteVerifier
from agent_runtime.application.tracing import NULL_TRACING, TraceValue, Tracing
from agent_runtime.domain.hitl import HitlRequest, HitlRequestId
from agent_runtime.domain.json import JsonValue, to_json_value
from agent_runtime.domain.ledger import (
    LeaseOwnerId,
    LedgerKey,
    VerificationOutcome,
    VerificationResult,
)
from agent_runtime.domain.runs import RunId
from agent_runtime.domain.tools import (
    WRITE_RISK_TIERS,
    PolicyDecision,
    PolicyEngine,
    PolicyEvaluation,
    RefusalCode,
    RiskTier,
    ToolRefusal,
    ToolSelection,
    ToolSpec,
)

logger = logging.getLogger(__name__)


UNCERTAIN_HITL_MARKER_KEY = "ledger_uncertain"

_UNCERTAIN_REASONS: dict[str, str] = {
    "verification_unknown": (
        "Read-after-crash verification could not determine whether the write was applied."
    ),
    "tool_outcome_uncertain": ("Write Tool invocation ended ambiguously after the Ledger claim."),
    "tool_result_not_serializable": ("Write Tool applied but its result could not be serialized."),
}


@dataclass(frozen=True, slots=True)
class ToolExecution:
    """Result of executing a write Tool through the Ledger plus whether MCP was invoked."""

    result: JsonValue
    invoked: bool
    completed_idempotency_key: LedgerKey | None = None


@dataclass(frozen=True, slots=True)
class UncertainHitlMarker:
    """Minimal conversation marker persisted when a Run pauses on an uncertain write."""

    tool_name: str
    idempotency_key: LedgerKey
    error_code: str
    hitl_request_id: HitlRequestId | None
    message: str

    @classmethod
    def from_error(cls, error: LedgerUncertainError) -> "UncertainHitlMarker":
        """Capture typed pause error fields for durable conversation storage."""
        return cls(
            tool_name=error.tool_name,
            idempotency_key=error.idempotency_key,
            error_code=error.error_code,
            hitl_request_id=error.hitl_request_id,
            message=error.message,
        )

    def to_json(self) -> dict[str, JsonValue]:
        """Serialize under the stable ``ledger_uncertain`` conversation key."""
        return {
            UNCERTAIN_HITL_MARKER_KEY: {
                "tool_name": self.tool_name,
                "idempotency_key": str(self.idempotency_key),
                "error_code": self.error_code,
                "hitl_request_id": (
                    str(self.hitl_request_id) if self.hitl_request_id is not None else None
                ),
                "message": self.message,
            }
        }


class ToolGate:
    """Evaluates Policy for each Tool call, audits decisions and defers writes for Approval."""

    def __init__(
        self,
        policy: PolicyEngine,
        audit: AuditService,
        hitl: HitlService,
        ledger: LedgerService | None = None,
        verifier: WriteVerifier | None = None,
        tracing: Tracing = NULL_TRACING,
    ) -> None:
        self._policy = policy
        self._audit = audit
        self._hitl = hitl
        self._ledger = ledger
        self._verifier = verifier
        self._tracing = tracing

    def scoped(self, selection: ToolSelection) -> "ToolGate":
        """Return a ToolGate narrowed to one Agent Profile's Tool selection."""
        return ToolGate(
            policy=self._policy.with_selection(selection),
            audit=self._audit,
            hitl=self._hitl,
            ledger=self._ledger,
            verifier=self._verifier,
            tracing=self._tracing,
        )

    def annotate_tool_call(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        evaluation: PolicyEvaluation | None = None,
    ) -> None:
        """Attach Run, Task, Tool and Risk tier attributes to the active tool span.

        ``evaluation`` lets callers that already evaluated the Policy for the same Tool pass
        it in instead of evaluating twice.
        """
        resolved = self._policy.evaluate(tool_name) if evaluation is None else evaluation
        attributes: dict[str, TraceValue] = {
            "run.id": str(run_id),
            "task.id": task_id,
            "tool.name": tool_name,
        }
        if resolved.risk_tier is not None:
            attributes["tool.risk_tier"] = resolved.risk_tier.value
        self._tracing.annotate_current_span(attributes)

    def uses_ledger(self, tool_name: str) -> bool:
        """Whether a Tool call goes through the Ledger.

        Ledger covers MCP-backed write Tools after Policy allows execution. Runtime-owned Tools
        keep their own idempotency semantics (for example A2A delegation keys).
        """
        if self._ledger is None:
            return False
        spec = self._mcp_tool_spec(tool_name)
        return spec is not None and spec.risk_tier in WRITE_RISK_TIERS

    def requires_post_action_verification(self, tool_name: str) -> bool:
        """Whether a successful Tool call must pause for human receipt verification."""
        spec = self._mcp_tool_spec(tool_name)
        return spec is not None and spec.risk_tier is RiskTier.NON_IDEMPOTENT_WRITE

    def _mcp_tool_spec(self, tool_name: str) -> ToolSpec | None:
        spec = self._policy.evaluate(tool_name).spec
        if spec is None or spec.runtime:
            return None
        return spec

    async def execute_write(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        args: Mapping[str, object],
        invoke: Callable[[], Awaitable[object]],
        tool_call_id: str | None = None,
    ) -> ToolExecution:
        """Execute an authorized write Tool: claim -> invoke -> complete/fail, or replay.

        A completed key returns the stored result without calling invoke; an active Lease returns
        a structured refusal without calling invoke; failed/uncertain keys are never retried.
        After taking over an expired claimed Lease, the configured WriteVerifier runs first:
        applied completes with the read-back result without invoking MCP, not_applied retries
        under the new attempt, and unknown escalates to a human verification HITL request.
        A periodic heartbeat renews the Lease from before verification through completion and is
        always stopped in a finally block. Only a confirmed Tool failure marks the key ``failed``;
        ambiguous post-effect failures are recorded as ``uncertain``, escalated to HITL, and never
        automatically retried.
        """
        ledger = self._ledger
        if ledger is None:
            raise RuntimeError("Ledger is not configured for this ToolGate")
        self._tracing.annotate_current_span({"ledger.replayed": False})
        claim = await ledger.claim(run_id=run_id, task_id=task_id, tool_name=tool_name, args=args)
        if claim.kind is LedgerClaimKind.CLAIMED:
            owner_id = claim.owner_id
            if owner_id is None:
                raise RuntimeError("Claimed Ledger row has no Lease owner")
            key = claim.entry.idempotency_key
            heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(ledger=ledger, key=key, owner_id=owner_id)
            )
            try:
                if claim.recovering:
                    verification = await self._verify_read_back(
                        run_id=run_id, tool_name=tool_name, args=args
                    )
                    if verification.outcome is VerificationOutcome.APPLIED:
                        await ledger.complete(
                            idempotency_key=key,
                            owner_id=owner_id,
                            result=verification.result,
                        )
                        return ToolExecution(
                            result=verification.result,
                            invoked=False,
                            completed_idempotency_key=key,
                        )
                    if verification.outcome is VerificationOutcome.UNKNOWN:
                        error = await self._escalate_uncertain(
                            ledger=ledger,
                            key=key,
                            owner_id=owner_id,
                            run_id=run_id,
                            task_id=task_id,
                            tool_name=tool_name,
                            args=args,
                            error_code="verification_unknown",
                            error_type=None,
                            tool_call_id=tool_call_id,
                        )
                        raise error
                try:
                    raw_result = await invoke()
                except ConfirmedToolFailure as exc:
                    with contextlib.suppress(LedgerLeaseConflictError):
                        await ledger.fail(
                            idempotency_key=key,
                            owner_id=owner_id,
                            error={
                                "code": "tool_execution_failed",
                                "error_type": exc.error_type,
                            },
                        )
                    cause = exc.__cause__
                    if isinstance(cause, Exception):
                        raise cause from None
                    raise
                except Exception as exc:
                    # A transport/timeout failure may happen after MCP applied the side effect.
                    error = await self._escalate_uncertain(
                        ledger=ledger,
                        key=key,
                        owner_id=owner_id,
                        run_id=run_id,
                        task_id=task_id,
                        tool_name=tool_name,
                        args=args,
                        error_code="tool_outcome_uncertain",
                        error_type=type(exc).__name__,
                        tool_call_id=tool_call_id,
                    )
                    raise error from exc
                try:
                    result_value = to_json_value(raw_result)
                except Exception as exc:
                    # The side effect succeeded; only serialization failed. Never mark failed.
                    error = await self._escalate_uncertain(
                        ledger=ledger,
                        key=key,
                        owner_id=owner_id,
                        run_id=run_id,
                        task_id=task_id,
                        tool_name=tool_name,
                        args=args,
                        error_code="tool_result_not_serializable",
                        error_type=type(exc).__name__,
                        tool_call_id=tool_call_id,
                    )
                    raise error from exc
                # Complete the Ledger before emitting tool.called: a lease conflict must not leave a
                # chain with tool.called but no Ledger outcome, and a later audit failure cannot
                # cause the completed side effect to be invoked again.
                await ledger.complete(
                    idempotency_key=key,
                    owner_id=owner_id,
                    result=result_value,
                )
                await self.record_tool_called(run_id=run_id, task_id=task_id, tool_name=tool_name)
                return ToolExecution(
                    result=result_value,
                    invoked=True,
                    completed_idempotency_key=key,
                )
            except asyncio.CancelledError:
                # Worker shutdown or Run cancellation interrupted the Tool call: release the
                # Lease immediately so a later attempt can take over with read-after-crash.
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await ledger.release_lease(idempotency_key=key, owner_id=owner_id)
                raise
            finally:
                await _stop_heartbeat(heartbeat_task)
        if claim.kind is LedgerClaimKind.REPLAYED:
            self._tracing.annotate_current_span({"ledger.replayed": True})
            return ToolExecution(
                result=claim.entry.result,
                invoked=False,
                completed_idempotency_key=claim.entry.idempotency_key,
            )
        if claim.kind is LedgerClaimKind.IN_PROGRESS:
            return ToolExecution(
                result=_ledger_refusal(tool_name, RefusalCode.LEDGER_IN_PROGRESS), invoked=False
            )
        if claim.kind is LedgerClaimKind.FAILED:
            return ToolExecution(
                result=_ledger_refusal(tool_name, RefusalCode.LEDGER_FAILED), invoked=False
            )
        return ToolExecution(
            result=_ledger_refusal(tool_name, RefusalCode.LEDGER_UNCERTAIN), invoked=False
        )

    async def _heartbeat_loop(
        self,
        *,
        ledger: LedgerService,
        key: LedgerKey,
        owner_id: LeaseOwnerId,
    ) -> None:
        interval_s = ledger.heartbeat_interval.total_seconds()
        while True:
            await asyncio.sleep(interval_s)
            try:
                await ledger.heartbeat(idempotency_key=key, owner_id=owner_id)
            except LedgerLeaseConflictError:
                return
            except Exception as exc:
                logger.error(
                    "ledger_heartbeat_failed",
                    extra={"idempotency_key": key, "error_type": type(exc).__name__},
                )

    async def _verify_read_back(
        self,
        *,
        run_id: RunId,
        tool_name: str,
        args: Mapping[str, object],
    ) -> VerificationResult:
        if self._verifier is None:
            return VerificationResult(outcome=VerificationOutcome.UNKNOWN)
        evaluation = self._policy.evaluate(tool_name)
        spec = evaluation.spec
        verifier_name = spec.verifier if spec is not None else None
        if verifier_name is None:
            return VerificationResult(outcome=VerificationOutcome.UNKNOWN)
        try:
            return await self._verifier.verify(
                run_id=run_id,
                tool_name=tool_name,
                verifier=verifier_name,
                args=args,
            )
        except Exception as exc:
            logger.error(
                "ledger_write_verifier_failed",
                extra={
                    "run_id": str(run_id),
                    "tool_name": tool_name,
                    "verifier": verifier_name,
                    "error_type": type(exc).__name__,
                },
            )
            return VerificationResult(outcome=VerificationOutcome.UNKNOWN)

    async def _escalate_uncertain(
        self,
        *,
        ledger: LedgerService,
        key: LedgerKey,
        owner_id: LeaseOwnerId,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        args: Mapping[str, object],
        error_code: str,
        error_type: str | None,
        tool_call_id: str | None,
    ) -> LedgerUncertainError:
        error: dict[str, object] = {"code": error_code}
        if error_type is not None:
            error["error_type"] = error_type
        # Only escalate after this Lease owner actually marked the key uncertain: a lease conflict
        # must propagate instead of creating a HITL request while the key stays claimed.
        await ledger.mark_uncertain(
            idempotency_key=key,
            owner_id=owner_id,
            error=error,
        )
        request = await self.request_verification(
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            args=args,
            reason=_uncertain_reason(error_code),
            error_code=error_code,
            idempotency_key=key,
            tool_call_id=tool_call_id,
        )
        return LedgerUncertainError(
            tool_name=tool_name,
            idempotency_key=key,
            error_code=error_code,
            hitl_request_id=request.id,
        )

    async def request_verification(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        args: Mapping[str, object],
        reason: str,
        error_code: str,
        idempotency_key: LedgerKey,
        tool_call_id: str | None = None,
    ) -> HitlRequest:
        """Create an idempotent pending verification HITL request and audit when created."""
        request, created = await self._hitl.request_verification(
            run_id=run_id,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            args=args,
            reason=reason,
            error_code=error_code,
            idempotency_key=idempotency_key,
        )
        if created:
            await self._audit.record_hitl_requested(run_id=run_id, task_id=task_id, request=request)
        return request

    def evaluate(self, tool_name: str) -> PolicyEvaluation:
        """Evaluate the Policy for a Tool name."""
        return self._policy.evaluate(tool_name)

    def is_exposed(self, tool_name: str) -> bool:
        """Whether a Tool may be shown to the model."""
        return self._policy.is_exposed(tool_name)

    def exposed_tool_names(self, server_id: str) -> frozenset[str]:
        """Return the Tools of a server that may be shown to the model."""
        return self._policy.exposed_tool_names(server_id)

    async def authorize_call(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        args: Mapping[str, object],
        approved: bool = False,
    ) -> ToolRefusal | None:
        """Return None when the call may execute; otherwise audit denial and return a refusal.

        Unapproved require_approval Tools never reach MCP through this method: the adapter must
        defer them via Pydantic AI, and a direct call fails closed with a refusal.
        """
        evaluation = self._policy.evaluate(tool_name)
        self.annotate_tool_call(
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            evaluation=evaluation,
        )
        if evaluation.decision is PolicyDecision.ALLOW:
            return None
        if evaluation.decision is PolicyDecision.REQUIRE_APPROVAL and approved:
            return None
        if evaluation.decision is PolicyDecision.REQUIRE_APPROVAL:
            await self._audit.record_policy_denied(
                run_id=run_id,
                task_id=task_id,
                evaluation=evaluation,
                reason="approval_required_without_approval",
            )
            return ToolRefusal(
                tool_name=tool_name,
                code=RefusalCode.POLICY_DENIED,
                message=f"Tool {tool_name!r} requires human approval before execution.",
            )
        refusal = self._policy.refusal(evaluation)
        await self._audit.record_policy_denied(
            run_id=run_id,
            task_id=task_id,
            evaluation=evaluation,
            reason=evaluation.reason,
        )
        return refusal

    async def refuse_attempt(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        reason: str | None = None,
    ) -> dict[str, JsonValue]:
        """Audit policy.denied and return a structured refusal for an attempted Tool call."""
        evaluation = self._policy.evaluate(tool_name)
        if evaluation.decision in (PolicyDecision.ALLOW, PolicyDecision.REQUIRE_APPROVAL):
            refusal = ToolRefusal(
                tool_name=tool_name,
                code=RefusalCode.TOOL_UNAVAILABLE,
                message=(
                    f"Tool {tool_name!r} is not available in the current runtime configuration."
                ),
            )
            effective_reason = reason or "tool_unavailable"
        else:
            refusal = self._policy.refusal(evaluation)
            effective_reason = reason or evaluation.reason
        await self._audit.record_policy_denied(
            run_id=run_id,
            task_id=task_id,
            evaluation=evaluation,
            reason=effective_reason,
        )
        return refusal.to_json()

    async def record_tool_called(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        details: Mapping[str, object] | None = None,
    ) -> None:
        """Record audit tool.called after an allowed Tool invocation."""
        evaluation = self._policy.evaluate(tool_name)
        await self._audit.record_tool_called(
            run_id=run_id,
            task_id=task_id,
            tool_name=tool_name,
            risk_tier=evaluation.risk_tier,
            details=details,
        )

    async def request_input(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_call_id: str,
        question: str,
    ) -> HitlRequest:
        """Create an idempotent pending input-required HITL request and audit when created."""
        request, created = await self._hitl.request_input(
            run_id=run_id,
            tool_call_id=tool_call_id,
            question=question,
        )
        if created:
            await self._audit.record_hitl_requested(run_id=run_id, task_id=task_id, request=request)
        return request

    async def request_post_action_verification(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_name: str,
        args: Mapping[str, object],
        idempotency_key: LedgerKey,
        tool_call_id: str | None = None,
    ) -> HitlRequest:
        """Read back a successful write and create its pending verification receipt request."""
        read_back = await self._verify_read_back(
            run_id=run_id,
            tool_name=tool_name,
            args=args,
        )
        request, created = await self._hitl.request_post_action_verification(
            run_id=run_id,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            args=args,
            idempotency_key=idempotency_key,
            read_back=read_back,
        )
        if created:
            await self._audit.record_hitl_requested(run_id=run_id, task_id=task_id, request=request)
        return request

    async def request_approval(
        self,
        *,
        run_id: RunId,
        task_id: str,
        tool_call_id: str,
        tool_name: str,
        args: Mapping[str, object],
    ) -> HitlRequest:
        """Create a pending approval HITL request and audit the policy decision.

        Nothing is executed here: the MCP Tool is not invoked until a human approves (S4).
        """
        evaluation = self._policy.evaluate(tool_name)
        if evaluation.decision is not PolicyDecision.REQUIRE_APPROVAL:
            raise PolicyViolationError(tool_name=tool_name, decision=evaluation.decision.value)
        request, created = await self._hitl.request_approval(
            run_id=run_id,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            args=args,
        )
        if created:
            await self._audit.record_policy_approval_required(
                run_id=run_id,
                task_id=task_id,
                evaluation=evaluation,
                tool_call_id=tool_call_id,
                hitl_request_id=request.id,
            )
            await self._audit.record_hitl_requested(run_id=run_id, task_id=task_id, request=request)
        return request


def _uncertain_reason(error_code: str) -> str:
    return _UNCERTAIN_REASONS.get(error_code, "Write Tool outcome is uncertain.")


async def _stop_heartbeat(task: asyncio.Task[None]) -> None:
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def _ledger_refusal(tool_name: str, code: RefusalCode) -> dict[str, JsonValue]:
    messages = {
        RefusalCode.LEDGER_IN_PROGRESS: (
            f"Tool {tool_name!r} is already in progress for the same idempotency key; "
            "do not execute it again while the Lease is active."
        ),
        RefusalCode.LEDGER_FAILED: (
            f"Tool {tool_name!r} previously failed for the same idempotency key and is not "
            "executed again."
        ),
        RefusalCode.LEDGER_UNCERTAIN: (
            f"Tool {tool_name!r} has an uncertain outcome for the same idempotency key; "
            "human confirmation is required before any retry."
        ),
    }
    return ToolRefusal(tool_name=tool_name, code=code, message=messages[code]).to_json()
