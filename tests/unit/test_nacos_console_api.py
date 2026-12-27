"""Behavior of the e2e Nacos Console client: bounded safe retries on transport errors."""

import httpx
import pytest
from tests.support import nacos_api as nacos_api_module
from tests.support.nacos_api import NacosConsoleApi


def _login_response() -> httpx.Response:
    return httpx.Response(200, json={"accessToken": "token-1", "tokenTtl": 18000})


def _ok_response() -> httpx.Response:
    return httpx.Response(200, json={"code": 0, "message": "success", "data": True})


def _config_response() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "code": 0,
            "message": "success",
            "data": {
                "dataId": "agent.profile.default",
                "groupName": "DEFAULT_GROUP",
                "namespaceId": "public",
                "content": "id: default",
                "md5": "abc123",
                "type": "yaml",
            },
        },
    )


def _client(
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[httpx.Response | Exception],
) -> tuple[NacosConsoleApi, list[httpx.Request]]:
    monkeypatch.setattr(nacos_api_module, "_RETRY_DELAY_S", 0.0)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    api = NacosConsoleApi(
        base_url="http://nacos.test",
        username="nacos",
        password="test-password",
        namespace="public",
        group="DEFAULT_GROUP",
        timeout_s=1.0,
        transport=httpx.MockTransport(handler),
    )
    return api, requests


def test_get_config_retries_once_after_transient_read_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, requests = _client(
        monkeypatch,
        [_login_response(), httpx.ReadError("connection aborted"), _config_response()],
    )

    config = api.get_config("agent.profile.default")
    api.close()

    assert config is not None
    assert config["content"] == "id: default"
    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", "/v3/auth/user/login"),
        ("GET", "/v3/console/cs/config"),
        ("GET", "/v3/console/cs/config"),
    ]


def test_get_config_gives_up_after_one_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    api, requests = _client(
        monkeypatch,
        [
            _login_response(),
            httpx.ReadError("connection aborted"),
            httpx.RemoteProtocolError("server closed connection"),
        ],
    )

    with pytest.raises(httpx.RemoteProtocolError):
        api.get_config("agent.profile.default")
    api.close()

    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", "/v3/auth/user/login"),
        ("GET", "/v3/console/cs/config"),
        ("GET", "/v3/console/cs/config"),
    ]


def test_post_mutation_retries_connect_error_but_not_read_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, requests = _client(
        monkeypatch,
        [_login_response(), httpx.ConnectError("connection refused"), _ok_response()],
    )
    api.publish_config("agent.profile.default", "id: default")
    api.close()
    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", "/v3/auth/user/login"),
        ("POST", "/v3/console/cs/config"),
        ("POST", "/v3/console/cs/config"),
    ]

    api, requests = _client(
        monkeypatch,
        [_login_response(), httpx.ReadError("connection aborted")],
    )
    with pytest.raises(httpx.ReadError):
        api.publish_config("agent.profile.default", "id: default")
    api.close()
    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", "/v3/auth/user/login"),
        ("POST", "/v3/console/cs/config"),
    ]


def test_login_retries_transient_read_error(monkeypatch: pytest.MonkeyPatch) -> None:
    api, requests = _client(
        monkeypatch,
        [httpx.ReadError("connection aborted"), _login_response(), _ok_response()],
    )

    api.publish_config("agent.profile.default", "id: default")
    api.close()

    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", "/v3/auth/user/login"),
        ("POST", "/v3/auth/user/login"),
        ("POST", "/v3/console/cs/config"),
    ]
