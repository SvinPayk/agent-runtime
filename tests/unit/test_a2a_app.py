"""A2A app endpoint: fresh Agent Registry card reads and structured 503 errors."""

import httpx
from a2a.server.tasks import InMemoryTaskStore
from tests.support.fakes import (
    FakeClock,
    InMemoryAuditRepository,
    InMemoryHitlRepository,
    InMemoryRunRepository,
    SequentialIdGenerator,
    make_test_config_source,
    make_test_resolver,
)

from agent_runtime.application.a2a import A2AService
from agent_runtime.application.audit_service import AuditService
from agent_runtime.application.hitl_service import HitlService
from agent_runtime.application.ports import AgentCardRecord, AgentRegistryMetadata
from agent_runtime.application.run_service import RunService
from agent_runtime.domain.agent_config import AgentId
from agent_runtime.infrastructure.a2a.app import create_a2a_app
from agent_runtime.infrastructure.nacos import NacosError


def _service() -> A2AService:
    clock = FakeClock()
    ids = SequentialIdGenerator()
    repository = InMemoryRunRepository(clock)
    audit = AuditService(InMemoryAuditRepository(), clock)
    HitlService(InMemoryHitlRepository(), clock, ids)
    source = make_test_config_source()
    run_service = RunService(
        repository,
        clock,
        ids,
        audit,
        source,
        make_test_resolver(source),
        AgentId("default"),
    )
    return A2AService(run_service=run_service, repository=repository, poll_interval_s=0.0)


class FakeCardSource:
    def __init__(self) -> None:
        self.record: AgentCardRecord | None = None
        self.error: Exception | None = None
        self.calls: list[AgentId] = []

    async def get_agent_card_record(self, agent_id: AgentId) -> AgentCardRecord | None:
        self.calls.append(agent_id)
        if self.error is not None:
            raise self.error
        return self.record


def _record(
    *,
    display_name: str = "Minimal schema agent",
    description: str = "MINIMAL_AGENT_CARD_DESCRIPTION: minimal-schema A2A agent.",
    skill_id: str = "minimal",
    skill_description: str = "Answer with the minimal schema.",
) -> AgentCardRecord:
    return AgentCardRecord(
        agent_name="minimal",
        version="1.0.0",
        metadata=AgentRegistryMetadata(
            display_name=display_name,
            description=description,
            provider_name="Agent Runtime",
            provider_url="https://example.test",
        ),
        native_descriptor={
            "skills": [
                {
                    "id": skill_id,
                    "name": "Minimal answers",
                    "description": skill_description,
                    "tags": ["minimal"],
                    "examples": ["MINIMAL_OUTPUT: answer."],
                }
            ]
        },
    )


def _app(card_source: FakeCardSource):
    return create_a2a_app(
        service=_service(),
        task_store=InMemoryTaskStore(),
        card_source=card_source,
        agent_id=AgentId("minimal"),
        rpc_url="http://agent-minimal:8001/a2a",
        rpc_path="/a2a",
        version="0.1.0",
        clock=FakeClock(),
    )


def _assert_error(response: httpx.Response, code: str) -> None:
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == code
    assert isinstance(error["message"], str)
    assert error["message"]


async def test_agent_card_reads_fresh_registry_record_on_every_request() -> None:
    source = FakeCardSource()
    source.record = _record()
    app = _app(source)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        first = await client.get("/.well-known/agent-card.json")
        source.record = _record(
            display_name="Renamed agent",
            description="Updated description from Nacos Agent Registry.",
            skill_id="renamed-skill",
            skill_description="Updated skill from a new online version.",
        )
        second = await client.get("/.well-known/agent-card.json")

    assert first.status_code == 200
    assert first.json()["name"] == "Minimal schema agent"
    assert first.json()["skills"][0]["id"] == "minimal"
    assert second.status_code == 200
    body = second.json()
    assert body["name"] == "Renamed agent"
    assert body["description"] == "Updated description from Nacos Agent Registry."
    assert body["skills"][0]["id"] == "renamed-skill"
    assert body["skills"][0]["description"] == "Updated skill from a new online version."
    assert body["supportedInterfaces"] == [
        {
            "url": "http://agent-minimal:8001/a2a",
            "protocolBinding": "JSONRPC",
            "protocolVersion": "1.0",
        }
    ]
    assert body["version"] == "0.1.0"
    assert body["capabilities"]["streaming"] is False
    assert body["capabilities"]["pushNotifications"] is False
    assert body["defaultInputModes"] == ["text/plain"]
    assert body["defaultOutputModes"] == ["application/json"]
    assert body["skills"][0]["inputModes"] == ["text/plain"]
    assert body["skills"][0]["outputModes"] == ["application/json"]
    assert source.calls == [AgentId("minimal"), AgentId("minimal")]


async def test_agent_card_returns_503_not_found_when_record_is_missing() -> None:
    source = FakeCardSource()
    app = _app(source)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/.well-known/agent-card.json")

    _assert_error(response, "agent_card_not_found")
    assert "minimal" in response.json()["error"]["message"]


async def test_agent_card_returns_503_invalid_for_bad_native_descriptor() -> None:
    source = FakeCardSource()
    source.record = AgentCardRecord(
        agent_name="minimal",
        version="1.0.0",
        metadata=AgentRegistryMetadata(display_name="Agent", description="Description"),
        native_descriptor={"skills": []},
    )
    app = _app(source)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/.well-known/agent-card.json")

    _assert_error(response, "agent_card_invalid")


async def test_agent_card_returns_503_nacos_unavailable_when_registry_fails() -> None:
    source = FakeCardSource()
    source.error = NacosError("Nacos is not reachable")
    app = _app(source)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/.well-known/agent-card.json")

    _assert_error(response, "nacos_unavailable")


def test_no_profile_card_port_remains() -> None:
    import agent_runtime.application.ports as ports

    assert not hasattr(ports, "AgentCardProfile")
