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
    "MCP_FILESYSTEM_URL",
    "MCP_MEMORY_URL",
    "TOOLS_CONFIG_PATH",
    "WORKER_POLL_INTERVAL_S",
    "LANGFUSE_TRACING_ENABLED",
    "LANGFUSE_HOST",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_CAPTURE_CONTENT",
)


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
    assert settings.llm_api_key.get_secret_value() == ""
    assert settings.mcp_filesystem_url == "http://mcp-filesystem:3001/mcp"
    assert settings.mcp_memory_url == ""
    assert settings.tools_config_path == Path("config/tools.yaml")
    assert settings.worker_poll_interval_s == 0.25
    assert settings.langfuse_tracing_enabled is False
    assert settings.langfuse_capture_content is False


def test_settings_repr_hides_secrets(monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    for name, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)

    settings = load_settings(env_file=None)

    assert "test-password" not in repr(settings)
    assert "test-app-password" not in repr(settings)


def test_settings_requires_postgres_credentials(clean_env: None) -> None:
    with pytest.raises(ValidationError) as exc_info:
        load_settings(env_file=None)

    missing = {error["loc"][0] for error in exc_info.value.errors()}
    assert {
        "postgres_user",
        "postgres_password",
        "postgres_app_password",
        "postgres_db",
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
    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    monkeypatch.setenv("MCP_FILESYSTEM_URL", "http://127.0.0.1:3902/mcp")
    monkeypatch.setenv("MCP_MEMORY_URL", "http://127.0.0.1:3903/mcp")
    monkeypatch.setenv("POSTGRES_APP_USER", "custom_app")
    monkeypatch.setenv("POSTGRES_APP_PASSWORD", "custom-app-secret")
    monkeypatch.setenv("TOOLS_CONFIG_PATH", "custom/tools.yaml")
    monkeypatch.setenv("WORKER_POLL_INTERVAL_S", "0.1")

    settings = load_settings(env_file=None)

    assert settings.llm_base_url == "http://host.docker.internal:18089"
    assert settings.llm_api_key.get_secret_value() == "sk-test"
    assert settings.mcp_filesystem_url == "http://127.0.0.1:3902/mcp"
    assert settings.mcp_memory_url == "http://127.0.0.1:3903/mcp"
    assert settings.postgres_app_user == "custom_app"
    assert settings.postgres_app_password.get_secret_value() == "custom-app-secret"
    assert settings.tools_config_path == Path("custom/tools.yaml")
    assert settings.worker_poll_interval_s == 0.1
    assert "sk-test" not in repr(settings)
    assert "custom-app-secret" not in repr(settings)


def test_settings_rejects_non_positive_worker_poll_interval(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    for name, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("WORKER_POLL_INTERVAL_S", "0")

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

    assert keys == settings_vars | {"AGENT_RUNTIME_PORT"}
    assert "POSTGRES_PASSWORD=change-me" in example
    assert "POSTGRES_APP_PASSWORD=" in example
    assert "LLM_API_KEY=\n" in example + "\n"
    assert "LANGFUSE_SECRET_KEY=\n" in example + "\n"
    assert "MCP_MEMORY_URL=\n" in example + "\n"
