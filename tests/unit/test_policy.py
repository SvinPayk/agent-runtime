"""Policy engine contract tests: deny-by-default, risk tiers and structured refusals."""

import pytest

from agent_runtime.domain.tools import (
    PolicyDecision,
    PolicyEngine,
    RiskTier,
    ToolRegistry,
    ToolSpec,
)


def _engine() -> PolicyEngine:
    return PolicyEngine(
        ToolRegistry(
            [
                ToolSpec(
                    name="read_notes",
                    server_id="filesystem",
                    risk_tier=RiskTier.READ_ONLY,
                    policy=PolicyDecision.ALLOW,
                ),
                ToolSpec(
                    name="create_note",
                    server_id="filesystem",
                    risk_tier=RiskTier.NON_IDEMPOTENT_WRITE,
                    policy=PolicyDecision.REQUIRE_APPROVAL,
                    verifier="read_notes",
                ),
                ToolSpec(
                    name="drop_note",
                    server_id="filesystem",
                    risk_tier=RiskTier.HUMAN_ONLY,
                    policy=PolicyDecision.DENY,
                ),
                ToolSpec(
                    name="denied_tool",
                    server_id="filesystem",
                    risk_tier=RiskTier.READ_ONLY,
                    policy=PolicyDecision.DENY,
                ),
                ToolSpec(
                    name="forbidden_allow",
                    server_id="filesystem",
                    risk_tier=RiskTier.HUMAN_ONLY,
                    policy=PolicyDecision.ALLOW,
                ),
                ToolSpec(
                    name="safe_write",
                    server_id="filesystem",
                    risk_tier=RiskTier.IDEMPOTENT_WRITE,
                    policy=PolicyDecision.ALLOW,
                    verifier="read_notes",
                ),
                ToolSpec(
                    name="memory_read",
                    server_id="memory",
                    risk_tier=RiskTier.READ_ONLY,
                    policy=PolicyDecision.ALLOW,
                ),
            ]
        )
    )


def test_unknown_tool_is_denied_by_default_and_has_structured_refusal() -> None:
    engine = _engine()

    evaluation = engine.evaluate("not_registered")

    assert evaluation.decision is PolicyDecision.DENY
    assert evaluation.reason == "unknown_tool"
    assert evaluation.risk_tier is None
    assert not engine.is_exposed("not_registered")
    refusal = engine.refusal(evaluation)
    assert refusal.tool_name == "not_registered"
    assert refusal.code == "unknown_tool"
    assert refusal.message
    assert refusal.next_action
    assert refusal.to_json() == {
        "tool": "not_registered",
        "code": "unknown_tool",
        "message": refusal.message,
        "next_action": refusal.next_action,
    }


def test_explicit_deny_and_human_only_are_never_exposed_or_allowed() -> None:
    engine = _engine()

    denied = engine.evaluate("denied_tool")
    human = engine.evaluate("drop_note")
    forced_human = engine.evaluate("forbidden_allow")

    assert denied.decision is PolicyDecision.DENY
    assert denied.reason == "policy_denied"
    assert engine.refusal(denied).code == "policy_denied"
    assert human.decision is PolicyDecision.HUMAN_ONLY
    assert human.reason == "human_only"
    assert engine.refusal(human).code == "human_only"
    # Risk tier human_only overrides an allow policy: the agent never gets such a tool.
    assert forced_human.decision is PolicyDecision.HUMAN_ONLY
    assert not engine.is_exposed("denied_tool")
    assert not engine.is_exposed("drop_note")
    assert not engine.is_exposed("forbidden_allow")


def test_allow_and_require_approval_are_exposed_but_only_allow_is_executable() -> None:
    engine = _engine()

    allowed = engine.evaluate("read_notes")
    approval = engine.evaluate("create_note")
    idempotent = engine.evaluate("safe_write")

    assert allowed.decision is PolicyDecision.ALLOW
    assert allowed.reason == "allowed"
    assert allowed.risk_tier is RiskTier.READ_ONLY
    assert approval.decision is PolicyDecision.REQUIRE_APPROVAL
    assert approval.reason == "approval_required"
    assert approval.risk_tier is RiskTier.NON_IDEMPOTENT_WRITE
    assert approval.spec is not None
    assert approval.spec.verifier == "read_notes"
    assert idempotent.decision is PolicyDecision.ALLOW
    assert engine.is_exposed("read_notes")
    assert engine.is_exposed("create_note")
    assert engine.is_exposed("safe_write")


def test_exposed_tool_names_are_scoped_per_server() -> None:
    engine = _engine()

    assert engine.exposed_tool_names("filesystem") == frozenset(
        {"read_notes", "create_note", "safe_write"}
    )
    assert engine.exposed_tool_names("memory") == frozenset({"memory_read"})
    assert engine.exposed_tool_names("unknown-server") == frozenset()


def test_registry_rejects_duplicate_tool_names_across_servers() -> None:
    spec = ToolSpec(
        name="duplicate",
        server_id="filesystem",
        risk_tier=RiskTier.READ_ONLY,
        policy=PolicyDecision.ALLOW,
    )
    other = ToolSpec(
        name="duplicate",
        server_id="memory",
        risk_tier=RiskTier.READ_ONLY,
        policy=PolicyDecision.ALLOW,
    )

    with pytest.raises(ValueError, match="duplicate"):
        ToolRegistry([spec, other])
