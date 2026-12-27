"""Nacos v3 adapters: shared transport, config, Prompt/Skill, Agent Registry, readiness."""

import asyncio
import io
import time
import zipfile
from typing import Literal, cast

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent_runtime.application.errors import (
    AgentConfigurationError,
    ConfigurationUnavailableError,
)
from agent_runtime.application.ports import (
    AgentCardRecord,
    AgentProviderInfo,
    AgentRegistryMetadata,
    ConfigDocument,
    ConfigurationSource,
    PromptDocument,
    SkillDocument,
)
from agent_runtime.domain.agent_config import AgentId, PromptVariable
from agent_runtime.domain.json import to_json_value

_CODE_SUCCESS = 0
_CODE_NOT_FOUND = 20004
_READINESS_PROBE_DATA_ID = "agent-runtime.readiness-probe"
_SKILL_FILE_NAME = "SKILL.md"


class NacosError(ConfigurationUnavailableError):
    """Nacos request failed or returned an unusable response."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class _Envelope(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: int
    message: str | None = None
    data: object | None = None


class _LoginResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    access_token: str = Field(alias="accessToken")
    token_ttl: int = Field(alias="tokenTtl", default=18000)


class _ConfigData(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    data_id: str = Field(alias="dataId")
    group_name: str = Field(alias="groupName")
    namespace_id: str = Field(alias="namespaceId")
    content: str
    md5: str | None = None
    config_type: str | None = Field(default=None, alias="type")


class _PromptVariableData(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    name: str
    default_value: str | None = Field(default=None, alias="defaultValue")
    description: str | None = None


class _PromptData(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    prompt_key: str | None = Field(default=None, alias="promptKey")
    version: str | None = None
    template: str = ""
    md5: str | None = None
    variables: list[_PromptVariableData] = Field(default_factory=list[_PromptVariableData])


class _AgentProviderData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    url: str | None = None


class _AgentSummaryData(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    display_name: str | None = Field(default=None, alias="displayName")
    description: str | None = None
    icon_url: str | None = Field(default=None, alias="iconUrl")
    provider: _AgentProviderData | None = None
    status: str | None = None


class _AgentOverviewData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    agent: _AgentSummaryData


class _AgentCallInterfaceData(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    protocol: str | None = None
    native_descriptor: object | None = Field(default=None, alias="nativeDescriptor")


class _AgentDiscoveryData(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    call_interfaces: list[_AgentCallInterfaceData] = Field(
        default_factory=list[_AgentCallInterfaceData], alias="callInterfaces"
    )


def _normalize_url(url: str) -> str:
    base = url.strip().rstrip("/")
    if base.endswith("/nacos"):
        base = base[: -len("/nacos")]
    if not base:
        raise ValueError("Nacos URL must not be empty")
    return base


def _require_data[T: BaseModel](envelope: _Envelope, *, expected: type[T]) -> T:
    if envelope.code != _CODE_SUCCESS:
        raise NacosError(
            f"Nacos request failed with code {envelope.code}: {envelope.message or 'unknown'}"
        )
    try:
        return expected.model_validate(envelope.data)
    except ValidationError as exc:
        raise NacosError("Nacos returned an unexpected response") from exc


class _NacosTransport:
    """Shared Nacos v3 transport: HTTP client, login/accessToken refresh and envelopes."""

    def __init__(
        self,
        *,
        url: str,
        username: str,
        password: str,
        timeout_s: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = _normalize_url(url)
        self._username = username
        self._password = password
        self._timeout_s = timeout_s
        # Do not reuse idle sockets: a Nacos restart must not leave the readiness/worker loop
        # talking to a stale pooled connection.
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_s),
            transport=transport,
            limits=httpx.Limits(max_keepalive_connections=0),
        )
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()

    async def aclose(self) -> None:
        """Close the underlying HTTP connection pool."""
        await self._http.aclose()

    async def request(
        self,
        method: Literal["GET", "POST"],
        path: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        authenticated: bool = True,
    ) -> _Envelope:
        response = await self.send_authorized(
            method, path, params=params, data=data, authenticated=authenticated
        )
        return self.parse_envelope(response)

    def parse_envelope(self, response: httpx.Response) -> _Envelope:
        try:
            payload: object = response.json()
        except ValueError as exc:
            raise NacosError("Nacos returned a non-JSON response") from exc
        if not isinstance(payload, dict):
            raise NacosError("Nacos returned an unexpected response body")
        try:
            return _Envelope.model_validate(cast(dict[str, object], payload))
        except ValidationError as exc:
            raise NacosError("Nacos returned an unexpected response body") from exc

    async def send_authorized(
        self,
        method: Literal["GET", "POST"],
        path: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        authenticated: bool = True,
    ) -> httpx.Response:
        token = await self._ensure_token() if authenticated else None
        response = await self._send(method, path, params=params, data=data, token=token)
        if authenticated and response.status_code in (401, 403):
            token = await self._relogin(stale_token=token or "")
            response = await self._send(method, path, params=params, data=data, token=token)
        # Nacos v3 returns HTTP 404 with a JSON envelope for missing resources.
        if response.status_code >= 400 and response.status_code != 404:
            raise NacosError(f"Nacos request failed with HTTP {response.status_code}")
        return response

    async def _send(
        self,
        method: Literal["GET", "POST"],
        path: str,
        *,
        params: dict[str, str] | None,
        data: dict[str, str] | None,
        token: str | None,
    ) -> httpx.Response:
        headers = {"accessToken": token} if token is not None else None
        try:
            return await self._http.request(
                method,
                f"{self._base_url}{path}",
                params=params,
                data=data,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise NacosError("Nacos is not reachable") from exc

    async def _ensure_token(self) -> str:
        async with self._token_lock:
            if self._token is not None and time.monotonic() < self._token_expires_at:
                return self._token
            return await self._login_locked()

    async def _relogin(self, *, stale_token: str) -> str:
        async with self._token_lock:
            if self._token is not None and self._token != stale_token:
                return self._token
            self._token = None
            self._token_expires_at = 0.0
            return await self._login_locked()

    async def _login_locked(self) -> str:
        response = await self._send(
            "POST",
            "/nacos/v3/auth/user/login",
            params=None,
            data={"username": self._username, "password": self._password},
            token=None,
        )
        if response.status_code >= 400:
            raise NacosError(f"Nacos login failed with HTTP {response.status_code}")
        try:
            payload: object = response.json()
            login = _LoginResponse.model_validate(payload)
        except (ValueError, ValidationError) as exc:
            raise NacosError("Nacos login returned an unexpected response") from exc
        margin = min(60.0, max(0.0, login.token_ttl / 10.0))
        self._token = login.access_token
        self._token_expires_at = time.monotonic() + max(0.0, login.token_ttl - margin)
        return self._token


class NacosConfigClient:
    """ConfigurationSource adapter backed by the Nacos v3 Client/Admin APIs."""

    def __init__(
        self,
        *,
        url: str,
        namespace: str,
        group: str,
        username: str,
        password: str,
        timeout_s: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._namespace = namespace
        self._group = group
        self._timeout_s = timeout_s
        self._transport = _NacosTransport(
            url=url,
            username=username,
            password=password,
            timeout_s=timeout_s,
            transport=transport,
        )

    async def aclose(self) -> None:
        """Close the underlying HTTP connection pool."""
        await self._transport.aclose()

    async def check_available(self) -> bool:
        """Return True when Nacos is ready and the configured credentials can read configs."""
        try:
            async with asyncio.timeout(self._timeout_s):
                readiness = await self._transport.request(
                    "GET", "/nacos/v3/admin/core/state/readiness"
                )
                if readiness.code != _CODE_SUCCESS or readiness.data != "ok":
                    return False
                probe = await self._transport.request(
                    "GET",
                    "/nacos/v3/admin/cs/config",
                    params={
                        "dataId": _READINESS_PROBE_DATA_ID,
                        "groupName": self._group,
                        "namespaceId": self._namespace,
                    },
                )
                return probe.code in (_CODE_SUCCESS, _CODE_NOT_FOUND)
        except (TimeoutError, httpx.HTTPError, NacosError, ValidationError):
            return False

    async def get_config(self, data_id: str) -> ConfigDocument | None:
        """Read a configuration entry via the Admin API v3, or None when absent."""
        envelope = await self._transport.request(
            "GET",
            "/nacos/v3/admin/cs/config",
            params={
                "dataId": data_id,
                "groupName": self._group,
                "namespaceId": self._namespace,
            },
        )
        if envelope.code == _CODE_NOT_FOUND:
            return None
        data = _require_data(envelope, expected=_ConfigData)
        return ConfigDocument(
            data_id=data.data_id,
            group=data.group_name,
            namespace=data.namespace_id,
            content=data.content,
            md5=data.md5,
            config_type=data.config_type,
        )

    async def get_prompt(
        self, prompt_key: str, *, version: str | None = None, label: str | None = None
    ) -> PromptDocument | None:
        """Read a published Prompt version from the AI Prompt Client API, or None when absent."""
        params: dict[str, str] = {"promptKey": prompt_key, "namespaceId": self._namespace}
        if version is not None:
            params["version"] = version
        elif label is not None:
            params["label"] = label
        envelope = await self._transport.request("GET", "/nacos/v3/client/ai/prompt", params=params)
        if envelope.code == _CODE_NOT_FOUND:
            return None
        data = _require_data(envelope, expected=_PromptData)
        resolved_version = data.version or version
        if resolved_version is None:
            raise NacosError("Nacos Prompt response is missing a version")
        return PromptDocument(
            key=data.prompt_key or prompt_key,
            version=resolved_version,
            template=data.template,
            md5=data.md5,
            variables=tuple(
                PromptVariable(
                    name=variable.name,
                    default_value=variable.default_value,
                    description=variable.description,
                )
                for variable in data.variables
            ),
        )

    async def get_skill(
        self, skill_name: str, *, version: str | None = None, label: str | None = None
    ) -> SkillDocument | None:
        """Read a published Skill ZIP from the AI Skill Client API, or None when absent."""
        params: dict[str, str] = {"name": skill_name, "namespaceId": self._namespace}
        if version is not None:
            params["version"] = version
        elif label is not None:
            params["label"] = label
        response = await self._transport.send_authorized(
            "GET", "/nacos/v3/client/ai/skills", params=params
        )
        if response.status_code == 404:
            return None
        content_type = response.headers.get("content-type", "")
        if "json" in content_type:
            envelope = self._transport.parse_envelope(response)
            if envelope.code == _CODE_NOT_FOUND:
                return None
            raise NacosError(
                f"Nacos Skill request failed with code {envelope.code}: "
                f"{envelope.message or 'unknown'}"
            )
        resolved_version = response.headers.get("X-Nacos-Skill-Resolved-Version") or version
        if resolved_version is None or not resolved_version.strip():
            raise NacosError("Nacos Skill response is missing a resolved version")
        return SkillDocument(
            name=skill_name,
            content=_extract_skill_md(response.content),
            version=resolved_version,
            md5=response.headers.get("X-Nacos-Skill-Md5"),
        )


class NacosAgentRegistryClient:
    """AgentCardSource adapter backed by the Nacos v3 Agent Registry discovery/admin APIs."""

    def __init__(
        self,
        *,
        url: str,
        namespace: str,
        username: str,
        password: str,
        timeout_s: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._namespace = namespace
        self._transport = _NacosTransport(
            url=url,
            username=username,
            password=password,
            timeout_s=timeout_s,
            transport=transport,
        )

    async def aclose(self) -> None:
        """Close the underlying HTTP connection pool."""
        await self._transport.aclose()

    async def get_agent_card_record(self, agent_id: AgentId) -> AgentCardRecord | None:
        """Read the latest published a2a Agent Registry record fresh from Nacos."""
        agent_name = str(agent_id)
        discovery_envelope = await self._transport.request(
            "GET",
            "/nacos/v3/client/ai/agents",
            params={
                "namespaceId": self._namespace,
                "agentName": agent_name,
                "label": "latest",
                "protocol": "a2a",
            },
        )
        if discovery_envelope.code == _CODE_NOT_FOUND:
            return None
        discovery = _require_data(discovery_envelope, expected=_AgentDiscoveryData)
        interface = next(
            (
                item
                for item in discovery.call_interfaces
                if item.protocol is not None and item.protocol.strip().lower() == "a2a"
            ),
            None,
        )
        if interface is None:
            return None

        metadata_envelope = await self._transport.request(
            "GET",
            "/nacos/v3/admin/ai/agents",
            params={"namespaceId": self._namespace, "agentName": agent_name},
        )
        if metadata_envelope.code == _CODE_NOT_FOUND:
            return None
        overview = _require_data(metadata_envelope, expected=_AgentOverviewData)
        summary = overview.agent
        status = (summary.status or "").strip().lower()
        if status in ("disable", "disabled"):
            return None
        provider = summary.provider
        try:
            native_descriptor = to_json_value(interface.native_descriptor)
        except ValueError as exc:
            raise AgentConfigurationError(
                "agent_card_invalid",
                "Nacos Agent Registry returned an invalid nativeDescriptor",
            ) from exc
        return AgentCardRecord(
            metadata=AgentRegistryMetadata(
                display_name=summary.display_name,
                description=summary.description,
                icon_url=summary.icon_url,
                provider=(
                    AgentProviderInfo(name=provider.name, url=provider.url)
                    if provider is not None
                    else None
                ),
            ),
            native_descriptor=native_descriptor,
        )


def _extract_skill_md(package: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(package)) as archive:
            candidates = [
                name for name in archive.namelist() if name.rsplit("/", 1)[-1] == _SKILL_FILE_NAME
            ]
            if not candidates:
                raise NacosError("Nacos Skill package does not contain SKILL.md")
            entry = min(candidates, key=lambda name: (name.count("/"), len(name)))
            return archive.read(entry).decode("utf-8-sig")
    except (zipfile.BadZipFile, UnicodeDecodeError, KeyError) as exc:
        raise NacosError("Nacos returned an invalid Skill package") from exc


class NacosReadinessProbe:
    """DependencyProbe adapter: Nacos is ready only when authenticated config access works."""

    def __init__(self, config_source: ConfigurationSource) -> None:
        self._config_source = config_source

    async def check(self) -> bool:
        """Return True when the Nacos-backed configuration source is available."""
        return await self._config_source.check_available()
