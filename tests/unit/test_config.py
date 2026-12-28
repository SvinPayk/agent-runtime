"""Settings behavior tests: environment-driven configuration and .env.example contract."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_runtime.infrastructure.config import Settings, load_settings

REPO_ROOT = Path(__file__).resolve().parents[2]

_REQUIRED_ENV = {
    "POSTGRES_USER": "agent_runtime",
    "POSTGRES_PASSWORD": "test-password",
    "POSTGRES_APP_USER": "agent_runtime_app",
    "POSTGRES_APP_PASSWORD": "test-app-password",
    "POSTGRES_DB": "agent_runtime",
    "NACOS_PASSWORD": "test-nacos-password",
}
_ALL_ENV_NAMES = (
    "AGENT_RUNTIME_PORT",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_APP_USER",
    "POSTGRES_APP_PASSWORD",
    "POSTGRES_DB",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "READINESS_TIMEOUT_S",
    "LLM_BASE_URL",
    "LLM_API_KEY",
    "LLM_MODEL",
    "LLM_THINKING",
    "LLM_TEMPERATURE",
    "MCP_SERVERS",
    "TOOLS_CONFIG_PATH",
    "WORKER_POLL_INTERVAL_S",
    "RUN_BUDGET_MAX_STEPS",
    "RUN_BUDGET_MAX_TOKENS",
    "RUN_BUDGET_MAX_WALL_CLOCK_S",
    "AGENT_ID",
    "A2A_PORT",
    "A2A_PUBLIC_URL",
    "A2A_CLIENT_TIMEOUT_S",
    "A2A_LOCAL_CARD_URL_TEMPLATE",
    "LANGFUSE_TRACING_ENABLED",
    "LANGFUSE_HOST",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_CAPTURE_CONTENT",
    "NACOS_URL",
    "NACOS_NAMESPACE",
    "NACOS_GROUP",
    "NACOS_USERNAME",
    "NACOS_PASSWORD",
    "NACOS_CONSOLE_PORT",
    "NACOS_AUTH_TOKEN",
    "NACOS_AUTH_IDENTITY_KEY",
    "NACOS_AUTH_IDENTITY_VALUE",
)
_COMPOSE_ONLY_ENV = {
    "AGENT_RUNTIME_PORT",
    "NACOS_CONSOLE_PORT",
    "NACOS_AUTH_TOKEN",
    "NACOS_AUTH_IDENTITY_KEY",
    "NACOS_AUTH_IDENTITY_VALUE",
}


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ALL_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def test_settings_reads_database_and_llm_from_environment(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    for name, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("READINESS_TIMEOUT_S", "1.5")

    settings = load_settings(env_file=None)

    assert settings.postgres_user == "agent_runtime"
    assert settings.postgres_password.get_secret_value() == "test-password"
    assert settings.postgres_app_user == "agent_runtime_app"
    assert settings.postgres_app_password.get_secret_value() == "test-app-password"
    assert settings.postgres_db == "agent_runtime"
    assert settings.postgres_host == "postgres"
    assert settings.postgres_port == 5432
    assert settings.readiness_timeout_s == 1.5
    assert settings.llm_base_url == "https://api.deepseek.com"
    assert settings.llm_model == "deepseek-flash"
    assert settings.llm_thinking is False
    assert settings.llm_temperature is None
    assert settings.llm_api_key.get_secret_value() == ""
    assert settings.mcp_servers == ""
    assert settings.mcp_server_urls() == {}
    assert settings.tools_config_path == Path("config/tools.yaml")
    assert settings.worker_poll_interval_s == 0.25
    assert settings.run_budget_max_steps == 20
    assert settings.run_budget_max_tokens is None
    assert settings.run_budget_max_wall_clock_s is None
    assert settings.agent_id == "default"
    assert settings.a2a_port == 8001
    assert settings.a2a_client_timeout_s == 60.0
    assert settings.a2a_local_card_url_template == (
        "http://agent-{agent_id}:{a2a_port}/.well-known/agent-card.json"
    )
    assert settings.langfuse_tracing_enabled is False
    assert settings.langfuse_capture_content is False
    assert settings.langfuse_tracing_active is False
    assert settings.nacos_url == "http://nacos:8848"
    assert settings.nacos_namespace == "public"
    assert settings.nacos_group == "DEFAULT_GROUP"
    assert settings.nacos_username == "nacos"
    assert settings.nacos_password.get_secret_value() == "test-nacos-password"


def test_settings_repr_hides_secrets(monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    for name, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test-public")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test-secret")

    settings = load_settings(env_file=None)

    assert "test-password" not in repr(settings)
    assert "test-app-password" not in repr(settings)
    assert "test-nacos-password" not in repr(settings)
    assert "pk-lf-test-public" not in repr(settings)
    assert "sk-lf-test-secret" not in repr(settings)


def test_settings_langfuse_tracing_active_requires_flag_host_and_keys(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    for name, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)

    assert load_settings(env_file=None).langfuse_tracing_active is False

    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    assert load_settings(env_file=None).langfuse_tracing_active is False

    monkeypatch.setenv("LANGFUSE_HOST", "https://cloud.langfuse.com")
    assert load_settings(env_file=None).langfuse_tracing_active is False

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    assert load_settings(env_file=None).langfuse_tracing_active is False

    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    assert load_settings(env_file=None).langfuse_tracing_active is True

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "   ")
    assert load_settings(env_file=None).langfuse_tracing_active is False

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "false")
    assert load_settings(env_file=None).langfuse_tracing_active is False


def test_settings_normalizes_langfuse_host_and_marks_invalid_host(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    for name, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LANGFUSE_HOST", "  https://cloud.langfuse.com/  ")

    settings = load_settings(env_file=None)
    assert settings.langfuse_host == "https://cloud.langfuse.com"
    assert settings.langfuse_host_valid is True

    monkeypatch.setenv("LANGFUSE_HOST", "   ")
    settings = load_settings(env_file=None)
    assert settings.langfuse_host == ""
    assert settings.langfuse_host_valid is True

    # Malformed host never breaks startup, especially while tracing is disabled.
    monkeypatch.setenv("LANGFUSE_HOST", "cloud.langfuse.com")
    settings = load_settings(env_file=None)
    assert settings.langfuse_host == "cloud.langfuse.com"
    assert settings.langfuse_host_valid is False
    assert settings.langfuse_tracing_active is False

    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    settings = load_settings(env_file=None)
    assert settings.langfuse_host_valid is False
    assert settings.langfuse_tracing_active is False


def test_settings_requires_postgres_credentials(clean_env: None) -> None:
    with pytest.raises(ValidationError) as exc_info:
        load_settings(env_file=None)

    missing = {error["loc"][0] for error in exc_info.value.errors()}
    assert {
        "postgres_user",
        "postgres_password",
        "postgres_app_password",
        "postgres_db",
        "nacos_password",
    } <= missing


def test_settings_rejects_port_out_of_range(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    for name, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("POSTGRES_PORT", "70000")

    with pytest.raises(ValidationError):
        load_settings(env_file=None)


def test_settings_reads_s1_runtime_overrides(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    for name, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LLM_BASE_URL", "http://host.docker.internal:18089")
    monkeypatch.setenv("LLM_MODEL", "deepseek-flash")
    monkeypatch.setenv("LLM_THINKING", "true")
    monkeypatch.setenv("LLM_TEMPERATURE", "0.25")
    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    monkeypatch.setenv(
        "MCP_SERVERS",
        "filesystem=http://127.0.0.1:3902/mcp,memory=http://127.0.0.1:3903/mcp",
    )
    monkeypatch.setenv("POSTGRES_APP_USER", "custom_app")
    monkeypatch.setenv("POSTGRES_APP_PASSWORD", "custom-app-secret")
    monkeypatch.setenv("TOOLS_CONFIG_PATH", "custom/tools.yaml")
    monkeypatch.setenv("WORKER_POLL_INTERVAL_S", "0.1")
    monkeypatch.setenv("RUN_BUDGET_MAX_STEPS", "7")
    monkeypatch.setenv("RUN_BUDGET_MAX_TOKENS", "2500")
    monkeypatch.setenv("RUN_BUDGET_MAX_WALL_CLOCK_S", "15.5")
    monkeypatch.setenv("AGENT_ID", "second-agent")
    monkeypatch.setenv("A2A_CLIENT_TIMEOUT_S", "12.5")
    monkeypatch.setenv(
        "A2A_LOCAL_CARD_URL_TEMPLATE",
        "https://{agent_id}.agents.internal:{a2a_port}/.well-known/card.json",
    )
    monkeypatch.setenv("NACOS_URL", "http://127.0.0.1:38848")
    monkeypatch.setenv("NACOS_NAMESPACE", "agent-runtime-ns")
    monkeypatch.setenv("NACOS_GROUP", "AGENT_RUNTIME_GROUP")
    monkeypatch.setenv("NACOS_USERNAME", "runtime-user")
    monkeypatch.setenv("NACOS_PASSWORD", "custom-nacos-secret")

    settings = load_settings(env_file=None)

    assert settings.llm_base_url == "http://host.docker.internal:18089"
    assert settings.llm_api_key.get_secret_value() == "sk-test"
    assert settings.llm_thinking is True
    assert settings.llm_temperature == 0.25
    assert settings.mcp_server_urls() == {
        "filesystem": "http://127.0.0.1:3902/mcp",
        "memory": "http://127.0.0.1:3903/mcp",
    }
    assert settings.postgres_app_user == "custom_app"
    assert settings.postgres_app_password.get_secret_value() == "custom-app-secret"
    assert settings.tools_config_path == Path("custom/tools.yaml")
    assert settings.worker_poll_interval_s == 0.1
    assert settings.run_budget_max_steps == 7
    assert settings.run_budget_max_tokens == 2500
    assert settings.run_budget_max_wall_clock_s == 15.5
    assert settings.agent_id == "second-agent"
    assert settings.a2a_client_timeout_s == 12.5
    assert settings.a2a_local_card_url_template == (
        "https://{agent_id}.agents.internal:{a2a_port}/.well-known/card.json"
    )
    assert settings.nacos_url == "http://127.0.0.1:38848"
    assert settings.nacos_namespace == "agent-runtime-ns"
    assert settings.nacos_group == "AGENT_RUNTIME_GROUP"
    assert settings.nacos_username == "runtime-user"
    assert settings.nacos_password.get_secret_value() == "custom-nacos-secret"
    assert "sk-test" not in repr(settings)
    assert "custom-app-secret" not in repr(settings)
    assert "custom-nacos-secret" not in repr(settings)


def test_settings_rejects_invalid_agent_id(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    for name, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AGENT_ID", "Bad/Id")

    with pytest.raises(ValidationError):
        load_settings(env_file=None)


@pytest.mark.parametrize(
    "template",
    [
        "",
        "   ",
        "http://fixed-agent:8001/.well-known/agent-card.json",
        "ftp://agent-{agent_id}:{a2a_port}/.well-known/agent-card.json",
        "http://agent-{agent_id}:{a2a_port}/card with space",
        "http://agent-{unknown}:{a2a_port}/.well-known/agent-card.json",
        "http://agent-{agent_id}:{a2a_port!r}/.well-known/agent-card.json",
        "http://agent-{agent_id}:{a2a_port:>4}/.well-known/agent-card.json",
    ],
)
def test_settings_rejects_invalid_local_card_url_template(
    monkeypatch: pytest.MonkeyPatch, clean_env: None, template: str
) -> None:
    for name, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("A2A_LOCAL_CARD_URL_TEMPLATE", template)

    with pytest.raises(ValidationError):
        load_settings(env_file=None)


def test_settings_rejects_non_positive_worker_poll_interval(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    for name, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("WORKER_POLL_INTERVAL_S", "0")

    with pytest.raises(ValidationError):
        load_settings(env_file=None)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("RUN_BUDGET_MAX_STEPS", "0"),
        ("RUN_BUDGET_MAX_TOKENS", "0"),
        ("RUN_BUDGET_MAX_WALL_CLOCK_S", "0"),
    ],
)
def test_settings_rejects_invalid_budget_defaults(
    monkeypatch: pytest.MonkeyPatch, clean_env: None, name: str, value: str
) -> None:
    for env_name, env_value in _REQUIRED_ENV.items():
        monkeypatch.setenv(env_name, env_value)
    monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError):
        load_settings(env_file=None)


def test_settings_treats_empty_optional_budget_limits_as_unset(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    for env_name, env_value in _REQUIRED_ENV.items():
        monkeypatch.setenv(env_name, env_value)
    monkeypatch.setenv("RUN_BUDGET_MAX_TOKENS", "")
    monkeypatch.setenv("RUN_BUDGET_MAX_WALL_CLOCK_S", "  ")

    settings = load_settings(env_file=None)

    assert settings.run_budget_max_tokens is None
    assert settings.run_budget_max_wall_clock_s is None


def test_settings_parses_mcp_servers_json_and_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    for name, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("MCP_SERVERS", '{"filesystem":"http://mcp-filesystem:3001/mcp"}')
    assert load_settings(env_file=None).mcp_server_urls() == {
        "filesystem": "http://mcp-filesystem:3001/mcp"
    }

    monkeypatch.setenv("MCP_SERVERS", "filesystem")
    with pytest.raises(ValidationError):
        load_settings(env_file=None)
    monkeypatch.setenv("MCP_SERVERS", "Bad=Id=http://example")
    with pytest.raises(ValidationError):
        load_settings(env_file=None)
    monkeypatch.setenv("MCP_SERVERS", "filesystem=http://a,filesystem=http://b")
    with pytest.raises(ValidationError):
        load_settings(env_file=None)


def test_env_example_lists_every_supported_variable() -> None:
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    keys = {
        line.split("=", 1)[0].strip()
        for line in example.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    settings_vars = {name.upper() for name in Settings.model_fields}

    assert keys == settings_vars | _COMPOSE_ONLY_ENV
    assert "POSTGRES_PASSWORD=change-me" in example
    assert "POSTGRES_APP_PASSWORD=" in example
    assert "LLM_API_KEY=\n" in example + "\n"
    assert "LANGFUSE_SECRET_KEY=\n" in example + "\n"
    assert "MCP_SERVERS=filesystem=http://mcp-filesystem:3001/mcp" in example
    assert "LLM_THINKING=false" in example
    assert "LLM_TEMPERATURE=\n" in example + "\n"
    assert "RUN_BUDGET_MAX_STEPS=20" in example
    assert "RUN_BUDGET_MAX_TOKENS=\n" in example + "\n"
    assert "RUN_BUDGET_MAX_WALL_CLOCK_S=\n" in example + "\n"
    assert "NACOS_URL=http://nacos:8848" in example
    assert "NACOS_NAMESPACE=public" in example
    assert "NACOS_GROUP=DEFAULT_GROUP" in example
    assert "NACOS_USERNAME=nacos" in example
    assert "NACOS_PASSWORD=change-me-nacos" in example
    assert "NACOS_AUTH_TOKEN=" in example
    assert "NACOS_AUTH_IDENTITY_KEY=" in example
    assert "NACOS_AUTH_IDENTITY_VALUE=" in example
    assert "AGENT_ID=default" in example
