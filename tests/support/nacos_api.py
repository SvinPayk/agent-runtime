"""Nacos 3.3.1 Console API client used by e2e tests (same contract as the console UI)."""

from __future__ import annotations

import io
import os
import time
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

import httpx

from agent_runtime.domain.agent_config import AgentId, PromptVariable
from tests.support.fixtures import (
    COORDINATOR_PROMPT_KEY,
    COORDINATOR_PROMPT_TEMPLATE,
    COORDINATOR_PROMPT_VARIABLES,
    COORDINATOR_PROMPT_VERSION,
    DEMO_AGENT_CARDS,
    DEMO_PROFILE_YAMLS,
    DEMO_PROMPT_KEY,
    DEMO_PROMPT_TEMPLATE,
    DEMO_PROMPT_VARIABLES,
    DEMO_PROMPT_VERSION,
    DEMO_SKILL_VERSION,
    DEMO_SKILLS,
    MINIMAL_PROMPT_KEY,
    MINIMAL_PROMPT_TEMPLATE,
    MINIMAL_PROMPT_VARIABLES,
    MINIMAL_PROMPT_VERSION,
    MINIMAL_SKILL_BODY,
    MINIMAL_SKILL_NAME,
    DemoAgentCard,
    demo_skill_markdown,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
_CODE_SUCCESS = 0
_CODE_NOT_FOUND = 20004
_RETRY_DELAY_S = 1.0


def _dotenv_value(name: str) -> str | None:
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        return None
    for line in env_file.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        if key.strip() == name:
            return value.strip()
    return None


def setting(name: str, default: str | None = None) -> str:
    """Resolve a setting like pydantic-settings: process env wins over .env."""
    env_value = os.environ.get(name)
    if env_value is not None and env_value != "":
        return env_value
    dotenv_value = _dotenv_value(name)
    if dotenv_value is not None and dotenv_value != "":
        return dotenv_value
    if default is not None:
        return default
    raise AssertionError(f"{name} must be set in the environment or .env for e2e")


def console_url() -> str:
    port = setting("NACOS_CONSOLE_PORT", "8080")
    return setting("NACOS_CONSOLE_URL", f"http://127.0.0.1:{port}").rstrip("/")


def _as_dict(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise AssertionError(f"{field} must be a JSON object")
    return {str(key): item for key, item in cast(Mapping[object, object], value).items()}


def _as_list(value: object, field: str) -> list[object]:
    if not isinstance(value, list):
        raise AssertionError(f"{field} must be a JSON array")
    return list(cast(list[object], value))


def _find_version_entry(items: object, version: str) -> dict[str, object] | None:
    for item in _as_list(items, "versions"):
        entry = _as_dict(item, "version entry")
        if entry.get("version") == version:
            return entry
    return None


class NacosConsoleApi:
    """Thin client for Nacos Console API v3: configs, Prompt Registry and Skill Registry."""

    def __init__(
        self,
        *,
        base_url: str,
        username: str,
        password: str,
        namespace: str,
        group: str,
        timeout_s: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.namespace = namespace
        self.group = group
        self.timeout_s = timeout_s
        self._username = username
        self._password = password
        self._token: str | None = None
        # E2E tests restart the Nacos container mid-session; never reuse a pooled connection
        # that may have gone stale across the restart.
        self._http = httpx.Client(
            timeout=timeout_s,
            transport=transport,
            limits=httpx.Limits(max_keepalive_connections=0),
        )

    @classmethod
    def from_env(cls) -> NacosConsoleApi:
        return cls(
            base_url=console_url(),
            username=setting("NACOS_USERNAME", "nacos"),
            password=setting("NACOS_PASSWORD"),
            namespace=setting("NACOS_NAMESPACE", "public"),
            group=setting("NACOS_GROUP", "DEFAULT_GROUP"),
        )

    def close(self) -> None:
        self._http.close()

    def _login(self) -> str:
        response = self._send_with_retry(
            "POST",
            f"{self.base_url}/v3/auth/user/login",
            data={"username": self._username, "password": self._password},
            retry_read_errors=True,
        )
        if response.status_code != 200:
            raise AssertionError(
                f"Nacos console login failed: {response.status_code} {response.text}"
            )
        body = _as_dict(response.json(), "login response")
        token = body.get("accessToken")
        if not isinstance(token, str) or not token:
            raise AssertionError(f"Nacos login response has no accessToken: {body}")
        self._token = token
        return token

    def _headers(self) -> dict[str, str]:
        token = self._token or self._login()
        return {"accessToken": token}

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        data: Mapping[str, str] | None = None,
        files: Mapping[str, tuple[str, bytes, str]] | None = None,
    ) -> httpx.Response:
        return self._send_with_retry(
            method,
            f"{self.base_url}{path}",
            headers=self._headers(),
            params=params,
            data=data,
            files=files,
        )

    def _send_with_retry(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        data: Mapping[str, str] | None = None,
        files: Mapping[str, tuple[str, bytes, str]] | None = None,
        retry_read_errors: bool = False,
    ) -> httpx.Response:
        """Send a console request, retrying once after a pre-response transport error.

        Connection setup failures are safe for every method because the request never reached
        Nacos. Read/protocol errors may happen after Nacos accepted a request, so they are
        retried only for idempotent methods (GET/DELETE) or login (which has no side effects).
        """
        retry_after_read = retry_read_errors or method in ("GET", "DELETE")
        for attempt in (0, 1):
            try:
                return self._http.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    data=data,
                    files=files,
                )
            except (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError) as exc:
                can_retry = isinstance(exc, httpx.ConnectError) or retry_after_read
                if attempt == 1 or not can_retry:
                    raise
                time.sleep(_RETRY_DELAY_S)
        raise AssertionError("unreachable")

    def _envelope(
        self,
        response: httpx.Response,
        *,
        action: str,
        allow_not_found: bool = False,
    ) -> dict[str, object] | None:
        if allow_not_found and response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise AssertionError(f"{action} failed: HTTP {response.status_code} {response.text}")
        try:
            body = _as_dict(response.json(), action)
        except ValueError as exc:
            raise AssertionError(f"{action} returned non-JSON: {response.text}") from exc
        code = body.get("code")
        if allow_not_found and code == _CODE_NOT_FOUND:
            return None
        if code != _CODE_SUCCESS:
            raise AssertionError(f"{action} failed: {body}")
        return body

    # --- Config Center (Agent Profile) ---

    def get_config(self, data_id: str) -> dict[str, object] | None:
        response = self._request(
            "GET",
            "/v3/console/cs/config",
            params={
                "dataId": data_id,
                "groupName": self.group,
                "namespaceId": self.namespace,
            },
        )
        body = self._envelope(response, action=f"get config {data_id}", allow_not_found=True)
        if body is None:
            return None
        data = body.get("data")
        return None if data is None else _as_dict(data, "config data")

    def publish_config(self, data_id: str, content: str, *, config_type: str = "yaml") -> None:
        response = self._request(
            "POST",
            "/v3/console/cs/config",
            data={
                "dataId": data_id,
                "groupName": self.group,
                "namespaceId": self.namespace,
                "content": content,
                "type": config_type,
            },
        )
        self._envelope(response, action=f"publish config {data_id}")

    def delete_config(self, data_id: str) -> None:
        response = self._request(
            "DELETE",
            "/v3/console/cs/config",
            params={
                "dataId": data_id,
                "groupName": self.group,
                "namespaceId": self.namespace,
            },
        )
        self._envelope(response, action=f"delete config {data_id}", allow_not_found=True)

    def publish_agent_profile(self, agent_id: str, content: str) -> None:
        """Publish an Agent Profile YAML (with its required output_schema) to Nacos Config."""
        self.publish_config(f"agent.profile.{agent_id}", content)

    # --- Prompt Registry ---

    def get_prompt_governance(self, prompt_key: str) -> dict[str, object] | None:
        response = self._request(
            "GET",
            "/v3/console/ai/prompt/governance",
            params={"namespaceId": self.namespace, "promptKey": prompt_key},
        )
        body = self._envelope(
            response, action=f"get prompt governance {prompt_key}", allow_not_found=True
        )
        if body is None:
            return None
        data = body.get("data")
        return None if data is None else _as_dict(data, "prompt governance")

    def get_prompt_version(self, prompt_key: str, version: str) -> dict[str, object]:
        response = self._request(
            "GET",
            "/v3/console/ai/prompt/version",
            params={
                "namespaceId": self.namespace,
                "promptKey": prompt_key,
                "version": version,
            },
        )
        body = self._envelope(response, action=f"get prompt {prompt_key}@{version}")
        assert body is not None
        return _as_dict(body.get("data"), "prompt version")

    def create_prompt_draft(
        self,
        prompt_key: str,
        *,
        version: str,
        template: str,
        variables: Sequence[Mapping[str, object]],
        description: str | None = None,
        commit_msg: str | None = None,
    ) -> str:
        form: dict[str, str] = {
            "namespaceId": self.namespace,
            "promptKey": prompt_key,
            "targetVersion": version,
            "template": template,
            "variables": _json_dumps([dict(variable) for variable in variables]),
        }
        if description is not None:
            form["description"] = description
        if commit_msg is not None:
            form["commitMsg"] = commit_msg
        response = self._request("POST", "/v3/console/ai/prompt/draft", data=form)
        body = self._envelope(response, action=f"create prompt draft {prompt_key}@{version}")
        assert body is not None
        created = body.get("data")
        return created if isinstance(created, str) else version

    def submit_prompt_version(self, prompt_key: str, version: str) -> None:
        response = self._request(
            "POST",
            "/v3/console/ai/prompt/submit",
            data={
                "namespaceId": self.namespace,
                "promptKey": prompt_key,
                "version": version,
            },
        )
        self._envelope(response, action=f"submit prompt {prompt_key}@{version}")

    def publish_prompt_version(self, prompt_key: str, version: str) -> dict[str, object] | None:
        """Try the normal publish; return None when the pipeline still requires reviewing."""
        response = self._request(
            "POST",
            "/v3/console/ai/prompt/publish",
            data={
                "namespaceId": self.namespace,
                "promptKey": prompt_key,
                "version": version,
            },
        )
        if response.status_code == 200:
            body = _as_dict(response.json(), "publish prompt")
            if body.get("code") == _CODE_SUCCESS:
                return body
        return None

    def create_and_publish_prompt(
        self,
        prompt_key: str,
        *,
        version: str,
        template: str,
        variables: Sequence[Mapping[str, object]],
        description: str | None = None,
        commit_msg: str | None = None,
        timeout_s: float = 90.0,
    ) -> None:
        self.create_prompt_draft(
            prompt_key,
            version=version,
            template=template,
            variables=variables,
            description=description,
            commit_msg=commit_msg,
        )
        self.submit_prompt_version(prompt_key, version)
        self.wait_prompt_published(prompt_key, version, timeout_s=timeout_s)

    def wait_prompt_published(
        self, prompt_key: str, version: str, *, timeout_s: float = 90.0
    ) -> dict[str, object]:
        deadline = time.monotonic() + timeout_s
        last: object = None
        while time.monotonic() < deadline:
            governance = self.get_prompt_governance(prompt_key)
            if governance is not None:
                last = governance
                entry = _find_version_entry(governance.get("versionDetails"), version)
                if entry is not None:
                    status = entry.get("status")
                    if status == "online":
                        return governance
                    if status == "reviewed":
                        published = self.publish_prompt_version(prompt_key, version)
                        if published is not None:
                            continue
                    if status in ("rejected", "failed"):
                        raise AssertionError(
                            f"Prompt {prompt_key}@{version} pipeline rejected: {entry}"
                        )
            time.sleep(0.5)
        raise AssertionError(
            f"Prompt {prompt_key}@{version} was not published in {timeout_s}s; last: {last}"
        )

    # --- Skill Registry ---

    def get_skill_detail(self, skill_name: str) -> dict[str, object] | None:
        response = self._request(
            "GET",
            "/v3/console/ai/skills",
            params={"namespaceId": self.namespace, "skillName": skill_name},
        )
        body = self._envelope(response, action=f"get skill {skill_name}", allow_not_found=True)
        if body is None:
            return None
        data = body.get("data")
        return None if data is None else _as_dict(data, "skill detail")

    def get_skill_version(self, skill_name: str, version: str) -> dict[str, object]:
        response = self._request(
            "GET",
            "/v3/console/ai/skills/version",
            params={
                "namespaceId": self.namespace,
                "skillName": skill_name,
                "version": version,
            },
        )
        body = self._envelope(response, action=f"get skill {skill_name}@{version}")
        assert body is not None
        return _as_dict(body.get("data"), "skill version")

    def upload_skill_zip(
        self,
        skill_name: str,
        skill_md: str,
        *,
        extra_files: Mapping[str, str] | None = None,
        target_version: str | None = None,
        commit_msg: str | None = None,
    ) -> str:
        payload = build_skill_zip(skill_name, skill_md, extra_files=extra_files)
        form: dict[str, str] = {"namespaceId": self.namespace, "overwrite": "true"}
        if target_version is not None:
            form["targetVersion"] = target_version
        if commit_msg is not None:
            form["commitMsg"] = commit_msg
        response = self._request(
            "POST",
            "/v3/console/ai/skills/upload",
            data=form,
            files={"file": (f"{skill_name}.zip", payload, "application/zip")},
        )
        body = self._envelope(response, action=f"upload skill {skill_name}")
        assert body is not None
        uploaded = body.get("data")
        return uploaded if isinstance(uploaded, str) else skill_name

    def submit_skill_version(self, skill_name: str, version: str) -> None:
        response = self._request(
            "POST",
            "/v3/console/ai/skills/submit",
            data={
                "namespaceId": self.namespace,
                "skillName": skill_name,
                "version": version,
            },
        )
        self._envelope(response, action=f"submit skill {skill_name}@{version}")

    def publish_skill_version(self, skill_name: str, version: str) -> None:
        response = self._request(
            "POST",
            "/v3/console/ai/skills/publish",
            data={
                "namespaceId": self.namespace,
                "skillName": skill_name,
                "version": version,
            },
        )
        if response.status_code == 200:
            body = _as_dict(response.json(), "publish skill")
            if body.get("code") == _CODE_SUCCESS:
                return
        raise RuntimeError(f"publish skill not ready: {response.status_code} {response.text}")

    def wait_skill_published(
        self, skill_name: str, version: str, *, timeout_s: float = 120.0
    ) -> dict[str, object]:
        deadline = time.monotonic() + timeout_s
        last: object = None
        while time.monotonic() < deadline:
            detail = self.get_skill_detail(skill_name)
            if detail is not None:
                last = detail
                entry = _find_version_entry(detail.get("versions"), version)
                if entry is not None:
                    status = entry.get("status")
                    if status == "online":
                        return detail
                    if status == "reviewed":
                        try:
                            self.publish_skill_version(skill_name, version)
                            continue
                        except RuntimeError:
                            pass
                    if status in ("rejected", "failed"):
                        raise AssertionError(
                            f"Skill {skill_name}@{version} pipeline rejected: {entry}"
                        )
            time.sleep(0.5)
        raise AssertionError(
            f"Skill {skill_name}@{version} was not published in {timeout_s}s; last: {last}"
        )

    def create_and_publish_skill(
        self,
        skill_name: str,
        skill_md: str,
        *,
        version: str,
        extra_files: Mapping[str, str] | None = None,
        timeout_s: float = 120.0,
    ) -> None:
        self.upload_skill_zip(skill_name, skill_md, extra_files=extra_files, target_version=version)
        self.submit_skill_version(skill_name, version)
        self.wait_skill_published(skill_name, version, timeout_s=timeout_s)

    def delete_skill(self, skill_name: str) -> None:
        response = self._request(
            "DELETE",
            "/v3/console/ai/skills",
            params={"namespaceId": self.namespace, "skillName": skill_name},
        )
        self._envelope(response, action=f"delete skill {skill_name}", allow_not_found=True)

    def delete_prompt(self, prompt_key: str) -> None:
        response = self._request(
            "DELETE",
            "/v3/console/ai/prompt",
            params={"namespaceId": self.namespace, "promptKey": prompt_key},
        )
        self._envelope(response, action=f"delete prompt {prompt_key}", allow_not_found=True)

    # --- Agent Registry (A2A Agent Card records) ---

    def get_agent(self, agent_name: str) -> dict[str, object] | None:
        response = self._request(
            "GET",
            "/v3/console/ai/agents",
            params={"namespaceId": self.namespace, "agentName": agent_name},
        )
        body = self._envelope(response, action=f"get agent {agent_name}", allow_not_found=True)
        if body is None:
            return None
        data = body.get("data")
        if data is None:
            return None
        overview = _as_dict(data, "agent overview")
        agent = overview.get("agent")
        return None if agent is None else _as_dict(agent, "agent summary")

    def get_agent_version(self, agent_name: str, version: str) -> dict[str, object]:
        response = self._request(
            "GET",
            "/v3/console/ai/agents/version",
            params={
                "namespaceId": self.namespace,
                "agentName": agent_name,
                "version": version,
            },
        )
        body = self._envelope(response, action=f"get agent version {agent_name}@{version}")
        assert body is not None
        return _as_dict(body.get("data"), "agent version detail")

    def create_agent_draft(
        self,
        agent_name: str,
        *,
        version: str,
        call_interfaces: Sequence[Mapping[str, object]],
        display_name: str | None = None,
        description: str | None = None,
        icon_url: str | None = None,
        provider: Mapping[str, object] | None = None,
        tags: Sequence[str] | None = None,
        extensions: Mapping[str, object] | None = None,
        author: str = "e2e",
        change_description: str | None = None,
        based_on_version: str | None = None,
    ) -> None:
        form: dict[str, str] = {
            "namespaceId": self.namespace,
            "agentName": agent_name,
            "version": version,
            "author": author,
            "changeDescription": change_description or f"{agent_name}@{version}",
        }
        if call_interfaces:
            form["callInterfaces"] = _json_dumps([dict(item) for item in call_interfaces])
        if based_on_version is not None:
            form["basedOnVersion"] = based_on_version
        if display_name is not None:
            form["displayName"] = display_name
        if description is not None:
            form["description"] = description
        if icon_url is not None:
            form["iconUrl"] = icon_url
        if provider is not None:
            form["provider"] = _json_dumps(dict(provider))
        if tags is not None:
            form["tags"] = _json_dumps(list(tags))
        if extensions is not None:
            form["extensions"] = _json_dumps(dict(extensions))
        response = self._request("POST", "/v3/console/ai/agents/draft", data=form)
        self._envelope(response, action=f"create agent draft {agent_name}@{version}")

    def update_agent_draft(
        self,
        agent_name: str,
        *,
        version: str,
        call_interfaces: Sequence[Mapping[str, object]],
        change_description: str | None = None,
    ) -> None:
        response = self._request(
            "PUT",
            "/v3/console/ai/agents/draft",
            data={
                "namespaceId": self.namespace,
                "agentName": agent_name,
                "version": version,
                "callInterfaces": _json_dumps([dict(item) for item in call_interfaces]),
                "changeDescription": change_description or f"update draft {agent_name}@{version}",
            },
        )
        self._envelope(response, action=f"update agent draft {agent_name}@{version}")

    def submit_agent_version(self, agent_name: str, version: str) -> None:
        response = self._request(
            "POST",
            "/v3/console/ai/agents/submit",
            data={
                "namespaceId": self.namespace,
                "agentName": agent_name,
                "version": version,
            },
        )
        self._envelope(response, action=f"submit agent {agent_name}@{version}")

    def offline_agent_version(self, agent_name: str, version: str) -> None:
        response = self._request(
            "POST",
            "/v3/console/ai/agents/offline",
            data={
                "namespaceId": self.namespace,
                "agentName": agent_name,
                "version": version,
            },
        )
        self._envelope(response, action=f"offline agent {agent_name}@{version}")

    def publish_agent_version(self, agent_name: str, version: str) -> bool:
        """Publish after submit; tolerate Nacos moving the version straight to online."""
        response = self._request(
            "POST",
            "/v3/console/ai/agents/publish",
            data={
                "namespaceId": self.namespace,
                "agentName": agent_name,
                "version": version,
            },
        )
        if response.status_code == 200:
            try:
                body = _as_dict(response.json(), "publish agent")
            except ValueError as exc:
                raise AssertionError(f"publish agent returned non-JSON: {response.text}") from exc
            if body.get("code") == _CODE_SUCCESS:
                return True
            raise AssertionError(f"publish agent {agent_name}@{version} failed: {body}")
        if response.status_code == 400:
            detail = self.get_agent_version(agent_name, version)
            if detail.get("status") == "online":
                return False
        raise AssertionError(
            f"publish agent {agent_name}@{version} failed: "
            f"HTTP {response.status_code} {response.text}"
        )

    def update_agent_metadata(
        self,
        agent_name: str,
        *,
        display_name: str,
        description: str,
        icon_url: str | None,
        provider: Mapping[str, object] | None,
        tags: Sequence[str] = (),
        extensions: Mapping[str, object] | None = None,
        status: str = "enable",
    ) -> None:
        form: dict[str, str] = {
            "namespaceId": self.namespace,
            "agentName": agent_name,
            "displayName": display_name,
            "description": description,
            "status": status,
        }
        if icon_url is not None:
            form["iconUrl"] = icon_url
        if provider is not None:
            form["provider"] = _json_dumps(dict(provider))
        form["tags"] = _json_dumps(list(tags))
        form["extensions"] = _json_dumps(dict(extensions or {}))
        response = self._request("PUT", "/v3/console/ai/agents", data=form)
        self._envelope(response, action=f"update agent metadata {agent_name}")

    def delete_agent(self, agent_name: str) -> None:
        response = self._request(
            "DELETE",
            "/v3/console/ai/agents",
            params={"namespaceId": self.namespace, "agentName": agent_name},
        )
        self._envelope(response, action=f"delete agent {agent_name}", allow_not_found=True)

    def list_agent_versions(self, agent_name: str) -> list[dict[str, object]]:
        response = self._request(
            "GET",
            "/v3/console/ai/agents/versions",
            params={
                "namespaceId": self.namespace,
                "agentName": agent_name,
                "pageNo": "1",
                "pageSize": "100",
            },
        )
        body = self._envelope(
            response, action=f"list agent versions {agent_name}", allow_not_found=True
        )
        if body is None:
            return []
        data = _as_dict(body.get("data"), "agent versions page")
        items = _as_list(data.get("pageItems", []), "agent version items")
        return [_as_dict(item, "agent version summary") for item in items]

    def next_agent_version(self, agent_name: str, *, base_version: str = "1.0.0") -> str:
        used = {
            str(entry["version"])
            for entry in self.list_agent_versions(agent_name)
            if isinstance(entry.get("version"), str)
        }
        parts = base_version.split(".")
        prefix = ".".join(parts[:2]) if len(parts) >= 3 else base_version
        patch = 0
        while f"{prefix}.{patch}" in used:
            patch += 1
        return f"{prefix}.{patch}"

    def create_and_publish_agent_card(
        self,
        agent_name: str,
        *,
        version: str,
        native_descriptor: Mapping[str, object],
        display_name: str | None = None,
        description: str | None = None,
        icon_url: str | None = None,
        provider: Mapping[str, object] | None = None,
        tags: Sequence[str] | None = None,
        extensions: Mapping[str, object] | None = None,
        endpoint_url: str | None = None,
        protocol: str = "a2a",
    ) -> None:
        """Publish an Agent Card version through draft -> submit -> publish."""
        existing = self.get_agent(agent_name)
        call_interfaces = build_agent_call_interfaces(
            native_descriptor, protocol=protocol, endpoint_url=endpoint_url
        )
        if existing is None:
            self.create_agent_draft(
                agent_name,
                version=version,
                call_interfaces=call_interfaces,
                display_name=display_name,
                description=description,
                icon_url=icon_url,
                provider=provider,
                tags=tags,
                extensions=extensions if extensions is not None else {},
                change_description=f"publish {agent_name}@{version}",
            )
        else:
            # Nacos only accepts directory metadata when creating the very first draft.
            self.create_agent_draft(
                agent_name,
                version=version,
                call_interfaces=call_interfaces,
                change_description=f"publish {agent_name}@{version}",
            )
        self.submit_agent_version(agent_name, version)
        self.publish_agent_version(agent_name, version)

    def ensure_demo_agent_card(self, agent_id: str) -> None:
        """Ensure one demo Agent Card matches fixtures.py in the Agent Registry."""
        card = DEMO_AGENT_CARDS[agent_id]
        existing = self.get_agent(agent_id)
        if existing is None:
            version = card.version
            self.create_and_publish_agent_card(
                agent_id,
                version=version,
                native_descriptor=card.native_descriptor(agent_id, version=version),
                display_name=card.display_name,
                description=card.description,
                icon_url=card.icon_url,
                provider=card.provider(),
                tags=card.tags,
                endpoint_url=f"http://agent-{agent_id}:8001/a2a",
            )
            return
        if not _agent_metadata_matches(existing, card):
            self.update_agent_metadata(
                agent_id,
                display_name=card.display_name,
                description=card.description,
                icon_url=card.icon_url,
                provider=card.provider(),
                tags=card.tags,
                extensions={},
                status="enable",
            )
        latest = _agent_latest_version(existing)
        if latest is not None:
            detail = self.get_agent_version(agent_id, latest)
            actual = _agent_a2a_descriptor(detail)
            expected = card.native_descriptor(agent_id, version=latest)
            if (
                detail.get("status") == "online"
                and actual is not None
                and _descriptor_matches(actual, expected)
            ):
                return
        version = self.next_agent_version(agent_id, base_version=card.version)
        self.create_and_publish_agent_card(
            agent_id,
            version=version,
            native_descriptor=card.native_descriptor(agent_id, version=version),
            endpoint_url=f"http://agent-{agent_id}:8001/a2a",
        )

    def restore_demo_agent(self, agent_id: str) -> None:
        """Restore a demo Agent Registry card after a test replaced or edited it."""
        self.ensure_demo_agent_card(agent_id)

    # --- Demo notes fixtures (seed the same content documented in GUIDE.md) ---

    def ensure_demo_agents(self) -> None:
        """Ensure demo Prompts, Skills, Agent Profiles and Agent Cards are online."""
        self._ensure_prompt(
            DEMO_PROMPT_KEY,
            DEMO_PROMPT_TEMPLATE,
            DEMO_PROMPT_VARIABLES,
            version=DEMO_PROMPT_VERSION,
            description="Demo notes base prompt",
        )
        self._ensure_prompt(
            MINIMAL_PROMPT_KEY,
            MINIMAL_PROMPT_TEMPLATE,
            MINIMAL_PROMPT_VARIABLES,
            version=MINIMAL_PROMPT_VERSION,
            description="Minimal schema agent prompt",
        )
        self._ensure_prompt(
            COORDINATOR_PROMPT_KEY,
            COORDINATOR_PROMPT_TEMPLATE,
            COORDINATOR_PROMPT_VARIABLES,
            version=COORDINATOR_PROMPT_VERSION,
            description="Coordinator agent prompt",
        )
        for name, description, body in DEMO_SKILLS:
            self._ensure_skill(
                name,
                demo_skill_markdown(name, description, body),
                version=DEMO_SKILL_VERSION,
            )
        self._ensure_skill(
            MINIMAL_SKILL_NAME,
            demo_skill_markdown(
                MINIMAL_SKILL_NAME,
                "Minimal schema agent skill",
                MINIMAL_SKILL_BODY,
                version="1.0.0",
            ),
            version="1.0.0",
        )
        for agent_id, profile_yaml in DEMO_PROFILE_YAMLS.items():
            self.publish_agent_profile(agent_id, profile_yaml)
        for agent_id in DEMO_AGENT_CARDS:
            self.ensure_demo_agent_card(agent_id)

    def restore_demo_profile(self, agent_id: AgentId) -> None:
        """Restore a fixed compose agent profile after a test temporarily replaced it."""
        self.publish_agent_profile(agent_id, DEMO_PROFILE_YAMLS[agent_id])

    def _ensure_prompt(
        self,
        prompt_key: str,
        template: str,
        prompt_variables: Sequence[PromptVariable],
        *,
        version: str,
        description: str,
    ) -> None:
        variables: list[dict[str, object]] = []
        for variable in prompt_variables:
            variables.append(
                {
                    "name": variable.name,
                    "defaultValue": variable.default_value,
                    "description": variable.description,
                }
            )
        governance = self.get_prompt_governance(prompt_key)
        if governance is not None:
            latest = governance.get("latestVersion")
            if isinstance(latest, str) and latest:
                detail = self.get_prompt_version(prompt_key, latest)
                if detail.get("template") == template:
                    return
        self.create_and_publish_prompt(
            prompt_key,
            version=version,
            template=template,
            variables=variables,
            description=description,
            commit_msg=description,
        )

    def _ensure_skill(self, skill_name: str, skill_md: str, *, version: str) -> None:
        detail = self.get_skill_detail(skill_name)
        if detail is not None:
            labels = detail.get("labels")
            latest = (
                cast(Mapping[str, object], labels).get("latest")
                if isinstance(labels, Mapping)
                else None
            )
            if isinstance(latest, str) and latest:
                skill_version = self.get_skill_version(skill_name, latest)
                if skill_version.get("skillMd") == skill_md:
                    return
        self.create_and_publish_skill(
            skill_name,
            skill_md,
            version=version,
        )


def build_agent_call_interfaces(
    native_descriptor: Mapping[str, object],
    *,
    protocol: str = "a2a",
    endpoint_url: str | None = None,
) -> list[dict[str, object]]:
    """Build the Nacos 3.3.1 callInterfaces payload for one Agent Card descriptor."""
    endpoint_sets: list[dict[str, object]] = []
    if endpoint_url is not None:
        endpoint_sets.append(
            {
                "source": "DECLARED",
                "endpoints": [{"uri": endpoint_url, "transport": "JSONRPC"}],
            }
        )
    return [
        {
            "protocol": protocol,
            "protocolVersion": "1.0",
            "descriptorMediaType": "application/json",
            "nativeDescriptor": dict(native_descriptor),
            "endpointSourceOrder": ["DECLARED", "RUNTIME"],
            "endpointSets": endpoint_sets,
        }
    ]


def _agent_latest_version(agent: Mapping[str, object]) -> str | None:
    version_info = agent.get("versionInfo")
    if not isinstance(version_info, Mapping):
        return None
    labels = cast(Mapping[str, object], version_info).get("labels")
    if not isinstance(labels, Mapping):
        return None
    latest = cast(Mapping[str, object], labels).get("latest")
    return latest if isinstance(latest, str) and latest.strip() else None


def _agent_a2a_descriptor(detail: Mapping[str, object]) -> dict[str, object] | None:
    interfaces = detail.get("callInterfaces")
    if not isinstance(interfaces, list):
        return None
    for item in cast(list[object], interfaces):
        if not isinstance(item, Mapping):
            continue
        interface = cast(Mapping[str, object], item)
        if str(interface.get("protocol", "")).strip().lower() != "a2a":
            continue
        native = interface.get("nativeDescriptor")
        if isinstance(native, Mapping):
            return {str(key): value for key, value in cast(Mapping[object, object], native).items()}
    return None


def _descriptor_matches(actual: Mapping[str, object], expected: Mapping[str, object]) -> bool:
    return all(actual.get(key) == value for key, value in expected.items())


def _agent_metadata_matches(agent: Mapping[str, object], card: DemoAgentCard) -> bool:
    if agent.get("displayName") != card.display_name:
        return False
    if agent.get("description") != card.description:
        return False
    if agent.get("iconUrl") != card.icon_url:
        return False
    if agent.get("status") != "enable":
        return False
    provider = agent.get("provider")
    if not isinstance(provider, Mapping):
        return False
    provider_map = cast(Mapping[str, object], provider)
    if (
        provider_map.get("name") != card.provider_name
        or provider_map.get("url") != card.provider_url
    ):
        return False
    tags = agent.get("tags")
    if isinstance(tags, list):
        if [str(tag) for tag in cast(list[object], tags)] != list(card.tags):
            return False
    elif card.tags:
        return False
    return True


def _json_dumps(value: object) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


def build_skill_zip(
    skill_name: str, skill_md: str, *, extra_files: Mapping[str, str] | None = None
) -> bytes:
    """Build an Agent Skills ZIP package with SKILL.md and optional extra files."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{skill_name}/SKILL.md", skill_md)
        for name, content in (extra_files or {}).items():
            archive.writestr(f"{skill_name}/{name}", content)
    return buffer.getvalue()
