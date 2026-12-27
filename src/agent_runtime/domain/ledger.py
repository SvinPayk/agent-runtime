"""Pure Ledger domain rules: canonical JSON, idempotency keys, statuses and entries."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import NewType

from agent_runtime.domain.json import JsonValue, to_json_value
from agent_runtime.domain.runs import RunId

# LedgerKey is the SHA-256 Ledger idempotency key, distinct from the business task key typed as
# IdempotencyKey in domain/runs.py (persisted as runs.task_id).
LedgerKey = NewType("LedgerKey", str)
ArgsHash = NewType("ArgsHash", str)
LeaseOwnerId = NewType("LeaseOwnerId", str)


class LedgerStatus(StrEnum):
    """Lifecycle status of one Ledger idempotency key."""

    CLAIMED = "claimed"
    COMPLETED = "completed"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


class VerificationOutcome(StrEnum):
    """Result of checking external state after an expired Lease takeover."""

    APPLIED = "applied"
    NOT_APPLIED = "not_applied"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class VerificationResult:
    """Read-back verification outcome with an optional JSON read-back result."""

    outcome: VerificationOutcome
    result: JsonValue = None


def classify_presence(*, expected: int, present: int) -> VerificationOutcome:
    """Classify presence counts: all present -> applied, none -> not_applied, else unknown."""
    if expected <= 0 or present < 0:
        return VerificationOutcome.UNKNOWN
    if present == 0:
        return VerificationOutcome.NOT_APPLIED
    if present >= expected:
        return VerificationOutcome.APPLIED
    return VerificationOutcome.UNKNOWN


def canonical_json(value: object) -> str:
    """Serialize a JSON value canonically.

    Object keys are sorted recursively, separators are compact, non-ASCII text stays UTF-8,
    NaN/Infinity are rejected, and NUL characters are JSON-escaped as ``\\u0000``.
    """
    normalized = to_json_value(value)
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def compute_args_hash(args: Mapping[str, object]) -> ArgsHash:
    """Return lowercase SHA-256 hex of the canonical JSON representation of Tool args."""
    return ArgsHash(hashlib.sha256(canonical_json(dict(args)).encode("utf-8")).hexdigest())


def compute_idempotency_key(
    *, task_id: str, tool_name: str, args: Mapping[str, object]
) -> LedgerKey:
    """Return sha256(canonical_json({task_id, tool_name, args})) without any run_id input."""
    payload = {"task_id": task_id, "tool_name": tool_name, "args": dict(args)}
    return LedgerKey(hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest())


@dataclass(frozen=True, slots=True)
class LedgerDraft:
    """Fields needed to atomically claim a new Ledger key with a Lease."""

    idempotency_key: LedgerKey
    run_id: RunId
    task_id: str
    tool_name: str
    args_hash: ArgsHash
    owner_id: LeaseOwnerId
    lease_expires_at: datetime
    claimed_at: datetime


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    """Persisted `tool_ledger` row as seen by the application layer."""

    idempotency_key: LedgerKey
    run_id: RunId
    task_id: str
    tool_name: str
    args_hash: ArgsHash
    status: LedgerStatus
    owner_id: LeaseOwnerId | None
    attempt: int
    lease_expires_at: datetime | None
    result: JsonValue
    error: JsonValue
    claimed_at: datetime
    completed_at: datetime | None
