"""Domain vocabulary for the tool registry: risk tiers and policy decisions."""

from enum import StrEnum


class RiskTier(StrEnum):
    """Risk class of a Tool, driving how the runtime guards its calls."""

    READ_ONLY = "read_only"
    IDEMPOTENT_WRITE = "idempotent_write"
    NON_IDEMPOTENT_WRITE = "non_idempotent_write"
    HUMAN_ONLY = "human_only"


class PolicyDecision(StrEnum):
    """Outcome of evaluating a Tool against Policy."""

    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"
    HUMAN_ONLY = "human_only"
