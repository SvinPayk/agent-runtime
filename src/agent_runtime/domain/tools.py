"""Domain vocabulary and pure rules for the tool registry: risk tiers, policy decisions."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from agent_runtime.domain.json import JsonValue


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
    LEDGER_IN_PROGRESS = "ledger_in_progress"
    LEDGER_FAILED = "ledger_failed"
    LEDGER_UNCERTAIN = "ledger_uncertain"


class DecisionReason(StrEnum):
    """Stable reason explaining an effective Tool Policy decision."""

    ALLOWED = "allowed"
    APPROVAL_REQUIRED = "approval_required"
    POLICY_DENIED = "policy_denied"
    HUMAN_ONLY = "human_only"
    UNKNOWN_TOOL = "unknown_tool"
    NOT_SELECTED_BY_PROFILE = "not_selected_by_profile"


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
    runtime: bool = False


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
        self._runtime_server_ids = frozenset(
            server
            for server, items in self._by_server.items()
            if any(item.runtime for item in items)
        )

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        """All registered tool specs in registration order."""
        return tuple(self._by_name.values())

    @property
    def server_ids(self) -> tuple[str, ...]:
        """Server ids present in the registry, in registration order."""
        return self._server_ids

    @property
    def runtime_server_ids(self) -> frozenset[str]:
        """Server ids whose Tools are provided in-process by the runtime, not MCP."""
        return self._runtime_server_ids

    def get(self, tool_name: str) -> ToolSpec | None:
        """Return the spec of a registered tool, or None for an unknown tool."""
        return self._by_name.get(tool_name)

    def for_server(self, server_id: str) -> tuple[ToolSpec, ...]:
        """Return all registered tools of a server, or an empty tuple for an unknown server."""
        return self._by_server.get(server_id, ())


@dataclass(frozen=True, slots=True)
class ToolSelection:
    """Tools selected by an Agent Profile: whole MCP Servers and/or individual tool names."""

    servers: frozenset[str] = frozenset()
    tools: frozenset[str] = frozenset()

    def selects(self, spec: ToolSpec) -> bool:
        """Whether this selection includes the given Tool.

        Runtime-owned Tools are selected only by explicit tool name, never by server id.
        """
        if spec.runtime:
            return spec.name in self.tools
        return spec.server_id in self.servers or spec.name in self.tools


@dataclass(frozen=True, slots=True)
class ToolDecision:
    """Effective Policy decision for one registered Tool under an Agent Profile selection."""

    name: str
    server_id: str
    risk_tier: RiskTier
    policy: PolicyDecision
    selected: bool
    decision: PolicyDecision
    reason: DecisionReason


@dataclass(frozen=True, slots=True)
class PolicyEvaluation:
    """Pure result of evaluating a Tool name against the registry policy rules."""

    tool_name: str
    decision: PolicyDecision
    reason: DecisionReason
    risk_tier: RiskTier | None
    policy: PolicyDecision | None
    spec: ToolSpec | None
    selected: bool = True


def required_server_ids(registry: ToolRegistry, selection: ToolSelection) -> tuple[str, ...]:
    """Return MCP Server ids needed to serve the selection, in registry order.

    Runtime-owned servers (such as the in-process delegation Tool) never need an MCP
    endpoint or readiness probe, so they are excluded.
    """
    required: list[str] = []
    for server_id in registry.server_ids:
        if server_id in registry.runtime_server_ids:
            continue
        if server_id in selection.servers or any(
            spec.name in selection.tools for spec in registry.for_server(server_id)
        ):
            required.append(server_id)
    return tuple(required)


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
    """Pure policy rules over a ToolRegistry; deny by default for anything unregistered.

    An optional ToolSelection scopes the engine to an Agent Profile: a Tool is exposed only
    when the Profile selects it AND the git Policy already allows exposing it. A Profile can
    never weaken deny/human_only/require_approval decisions from the git registry.
    """

    def __init__(self, registry: ToolRegistry, selection: ToolSelection | None = None) -> None:
        self._registry = registry
        self._selection = selection

    def with_selection(self, selection: ToolSelection) -> "PolicyEngine":
        """Return an engine scoped to one Agent Profile selection."""
        return PolicyEngine(self._registry, selection)

    def evaluate(self, tool_name: str) -> PolicyEvaluation:
        """Evaluate one Tool name: unknown/deny/human_only/unselected never execute."""
        spec = self._registry.get(tool_name)
        if spec is None:
            return PolicyEvaluation(
                tool_name=tool_name,
                decision=PolicyDecision.DENY,
                reason=DecisionReason.UNKNOWN_TOOL,
                risk_tier=None,
                policy=None,
                spec=None,
                selected=False,
            )
        selected = self._selection is None or self._selection.selects(spec)
        if spec.risk_tier is RiskTier.HUMAN_ONLY or spec.policy is PolicyDecision.HUMAN_ONLY:
            return self._evaluation(
                tool_name, spec, PolicyDecision.HUMAN_ONLY, DecisionReason.HUMAN_ONLY, selected
            )
        if spec.policy is PolicyDecision.DENY:
            return self._evaluation(
                tool_name, spec, PolicyDecision.DENY, DecisionReason.POLICY_DENIED, selected
            )
        if not selected:
            # Selection is a narrowing layer: it can hide an allowed Tool but never grant one.
            return self._evaluation(
                tool_name, spec, PolicyDecision.DENY, DecisionReason.NOT_SELECTED_BY_PROFILE, False
            )
        if spec.policy is PolicyDecision.REQUIRE_APPROVAL:
            return self._evaluation(
                tool_name,
                spec,
                PolicyDecision.REQUIRE_APPROVAL,
                DecisionReason.APPROVAL_REQUIRED,
                True,
            )
        return self._evaluation(tool_name, spec, PolicyDecision.ALLOW, DecisionReason.ALLOWED, True)

    def decisions(self) -> tuple[ToolDecision, ...]:
        """Return effective Policy decisions for every registered Tool in registry order."""
        decisions: list[ToolDecision] = []
        for spec in self._registry.specs:
            evaluation = self.evaluate(spec.name)
            decisions.append(
                ToolDecision(
                    name=spec.name,
                    server_id=spec.server_id,
                    risk_tier=spec.risk_tier,
                    policy=spec.policy,
                    selected=evaluation.selected,
                    decision=evaluation.decision,
                    reason=evaluation.reason,
                )
            )
        return tuple(decisions)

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
        if evaluation.reason is DecisionReason.NOT_SELECTED_BY_PROFILE:
            return ToolRefusal(
                tool_name=name,
                code=RefusalCode.TOOL_UNAVAILABLE,
                message=f"Tool {name!r} is not selected by the Agent Profile.",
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
        reason: DecisionReason,
        selected: bool,
    ) -> PolicyEvaluation:
        return PolicyEvaluation(
            tool_name=tool_name,
            decision=decision,
            reason=reason,
            risk_tier=spec.risk_tier,
            policy=spec.policy,
            spec=spec,
            selected=selected,
        )
