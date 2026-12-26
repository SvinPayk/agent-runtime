"""Domain vocabulary and pure rules for the tool registry: risk tiers, policy decisions."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from agent_runtime.domain.runs import JsonValue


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


class RefusalCode(StrEnum):
    """Stable machine-readable codes of a structured Tool refusal returned to the model."""

    UNKNOWN_TOOL = "unknown_tool"
    POLICY_DENIED = "policy_denied"
    HUMAN_ONLY = "human_only"
    TOOL_UNAVAILABLE = "tool_unavailable"


WRITE_RISK_TIERS = frozenset({RiskTier.IDEMPOTENT_WRITE, RiskTier.NON_IDEMPOTENT_WRITE})
RESERVED_TOOL_NAMES = frozenset({"final_result", "policy_refusal"})
_EXPOSED_DECISIONS = frozenset({PolicyDecision.ALLOW, PolicyDecision.REQUIRE_APPROVAL})

NEXT_ACTION_FOR_REFUSAL = (
    "Do not call this tool again. Use only the tools listed in the tool definitions, "
    "or finish the task with final_result."
)


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Registry entry of a single Tool: owner MCP Server, risk tier, policy and verifier."""

    name: str
    server_id: str
    risk_tier: RiskTier
    policy: PolicyDecision
    verifier: str | None = None


class ToolRegistry:
    """Immutable registry of Tool specs with globally unique tool names."""

    def __init__(self, tools: Iterable[ToolSpec]) -> None:
        specs = tuple(tools)
        by_name: dict[str, ToolSpec] = {}
        by_server: dict[str, list[ToolSpec]] = {}
        for spec in specs:
            if not spec.name:
                raise ValueError("tool name must not be blank")
            if spec.name in by_name:
                raise ValueError(f"duplicate tool name in registry: {spec.name}")
            by_name[spec.name] = spec
            by_server.setdefault(spec.server_id, []).append(spec)
        self._by_name = by_name
        self._by_server = {server: tuple(items) for server, items in by_server.items()}
        self._server_ids = tuple(by_server)

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        """All registered tool specs in registration order."""
        return tuple(self._by_name.values())

    @property
    def server_ids(self) -> tuple[str, ...]:
        """MCP Server ids present in the registry, in registration order."""
        return self._server_ids

    def get(self, tool_name: str) -> ToolSpec | None:
        """Return the spec of a registered tool, or None for an unknown tool."""
        return self._by_name.get(tool_name)

    def for_server(self, server_id: str) -> tuple[ToolSpec, ...]:
        """Return all registered tools of a server, or an empty tuple for an unknown server."""
        return self._by_server.get(server_id, ())


@dataclass(frozen=True, slots=True)
class PolicyEvaluation:
    """Pure result of evaluating a Tool name against the registry policy rules."""

    tool_name: str
    decision: PolicyDecision
    reason: str
    risk_tier: RiskTier | None
    policy: PolicyDecision | None
    spec: ToolSpec | None


@dataclass(frozen=True, slots=True)
class ToolRefusal:
    """Structured refusal object returned to the model when a Tool call is not allowed."""

    tool_name: str
    code: RefusalCode
    message: str
    next_action: str = NEXT_ACTION_FOR_REFUSAL

    def to_json(self) -> dict[str, JsonValue]:
        """Serialize the refusal as a plain JSON object for the model."""
        return {
            "tool": self.tool_name,
            "code": self.code.value,
            "message": self.message,
            "next_action": self.next_action,
        }


class PolicyEngine:
    """Pure policy rules over a ToolRegistry; deny by default for anything unregistered."""

    def __init__(self, registry: ToolRegistry) -> None:
        self._registry = registry

    def evaluate(self, tool_name: str) -> PolicyEvaluation:
        """Evaluate one Tool name: unknown/deny/human_only never execute, writes may defer."""
        spec = self._registry.get(tool_name)
        if spec is None:
            return PolicyEvaluation(
                tool_name=tool_name,
                decision=PolicyDecision.DENY,
                reason="unknown_tool",
                risk_tier=None,
                policy=None,
                spec=None,
            )
        if spec.risk_tier is RiskTier.HUMAN_ONLY or spec.policy is PolicyDecision.HUMAN_ONLY:
            return self._evaluation(tool_name, spec, PolicyDecision.HUMAN_ONLY, "human_only")
        if spec.policy is PolicyDecision.DENY:
            return self._evaluation(tool_name, spec, PolicyDecision.DENY, "policy_denied")
        if spec.policy is PolicyDecision.REQUIRE_APPROVAL:
            return self._evaluation(
                tool_name, spec, PolicyDecision.REQUIRE_APPROVAL, "approval_required"
            )
        return self._evaluation(tool_name, spec, PolicyDecision.ALLOW, "allowed")

    def is_exposed(self, tool_name: str) -> bool:
        """Whether the Tool may be shown to the model (allow or require_approval)."""
        return self.evaluate(tool_name).decision in _EXPOSED_DECISIONS

    def exposed_tool_names(self, server_id: str) -> frozenset[str]:
        """Return tools of a server that may be shown to the model and reach the gate."""
        return frozenset(
            spec.name
            for spec in self._registry.for_server(server_id)
            if self.evaluate(spec.name).decision in _EXPOSED_DECISIONS
        )

    def refusal(self, evaluation: PolicyEvaluation) -> ToolRefusal:
        """Build the structured refusal for a non-allowed policy evaluation."""
        name = evaluation.tool_name
        if evaluation.spec is None:
            return ToolRefusal(
                tool_name=name,
                code=RefusalCode.UNKNOWN_TOOL,
                message=f"Tool {name!r} is not registered in the tool policy registry.",
            )
        if evaluation.decision is PolicyDecision.HUMAN_ONLY:
            return ToolRefusal(
                tool_name=name,
                code=RefusalCode.HUMAN_ONLY,
                message=f"Tool {name!r} is reserved for humans and cannot be called by the agent.",
            )
        if evaluation.decision is PolicyDecision.DENY:
            return ToolRefusal(
                tool_name=name,
                code=RefusalCode.POLICY_DENIED,
                message=f"Tool {name!r} is denied by policy.",
            )
        return ToolRefusal(
            tool_name=name,
            code=RefusalCode.TOOL_UNAVAILABLE,
            message=f"Tool {name!r} is not available in the current runtime configuration.",
        )

    @staticmethod
    def _evaluation(
        tool_name: str,
        spec: ToolSpec,
        decision: PolicyDecision,
        reason: str,
    ) -> PolicyEvaluation:
        return PolicyEvaluation(
            tool_name=tool_name,
            decision=decision,
            reason=reason,
            risk_tier=spec.risk_tier,
            policy=spec.policy,
            spec=spec,
        )
