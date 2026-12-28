"""Application settings loaded from environment variables and an optional .env file."""

import json
import re
from pathlib import Path
from typing import cast

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from agent_runtime.domain.agent_config import (
    DEFAULT_LOCAL_AGENT_CARD_URL_TEMPLATE,
    validate_agent_card_url_template,
)

_SERVER_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def parse_mcp_servers(value: str) -> dict[str, str]:
    """Parse `MCP_SERVERS`: either JSON object or comma-separated `id=url` pairs."""
    raw = value.strip()
    if not raw:
        return {}
    items: list[tuple[str, object]] = []
    if raw.startswith("{"):
        try:
            parsed: object = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"MCP_SERVERS is not valid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("MCP_SERVERS JSON must be an object mapping server id to URL")
        for key, item in cast(dict[object, object], parsed).items():
            items.append((str(key), item))
    else:
        for part in raw.split(","):
            if "=" not in part:
                raise ValueError("MCP_SERVERS entries must be 'id=url' pairs")
            server_id, url = part.split("=", 1)
            items.append((server_id, url))
    servers: dict[str, str] = {}
    for server_id, raw_url in items:
        normalized_id = server_id.strip()
        if not _SERVER_ID_PATTERN.fullmatch(normalized_id):
            raise ValueError(f"MCP_SERVERS server id '{server_id}' must match [a-z0-9][a-z0-9_-]*")
        if normalized_id in servers:
            raise ValueError(f"MCP_SERVERS contains duplicate server id '{normalized_id}'")
        if not isinstance(raw_url, str):
            raise ValueError(f"MCP_SERVERS URL for '{normalized_id}' must be a string")
        url = raw_url.strip()
        if not url:
            raise ValueError(f"MCP_SERVERS URL for '{normalized_id}' must not be blank")
        servers[normalized_id] = url
    return servers


class Settings(BaseSettings):
    """Runtime configuration; secrets are wrapped in SecretStr and never printed."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Owner/admin credentials: used by Postgres init and Alembic migrations.
    postgres_user: str
    postgres_password: SecretStr
    postgres_db: str
    # Restricted application role: the runtime connects with these and cannot UPDATE/DELETE audit.
    postgres_app_user: str = "agent_runtime_app"
    postgres_app_password: SecretStr
    postgres_host: str = "postgres"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    readiness_timeout_s: float = Field(default=2.0, gt=0.0, le=30.0)

    llm_base_url: str = "https://api.deepseek.com"
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = "deepseek-flash"
    llm_thinking: bool = False
    llm_temperature: float | None = Field(default=None, ge=0.0, le=2.0)

    # Generic MCP Server endpoint map: `id=url` pairs or a JSON object.
    mcp_servers: str = ""
    tools_config_path: Path = Path("config/tools.yaml")
    worker_poll_interval_s: float = Field(default=0.25, gt=0.0, le=60.0)
    # Default Run budget applied when POST /runs does not override a limit.
    run_budget_max_steps: int = Field(default=20, ge=1)
    run_budget_max_tokens: int | None = Field(default=None, ge=1)
    run_budget_max_wall_clock_s: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)
    agent_id: str = Field(default="default", pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    # Internal A2A server: bound in-container only, never published to the host.
    a2a_port: int = Field(default=8001, ge=1, le=65535)
    # Base URL (scheme://host[:port]) advertised in the Agent Card; computed from AGENT_ID if unset.
    a2a_public_url: str = ""
    # Timeout for outbound coordinator delegation A2A calls (Agent Card fetch + SendMessage).
    a2a_client_timeout_s: float = Field(default=60.0, gt=0.0, le=600.0)
    # Template for local target Agent Card URLs resolved from Nacos Agent Profiles.
    a2a_local_card_url_template: str = DEFAULT_LOCAL_AGENT_CARD_URL_TEMPLATE

    nacos_url: str = "http://nacos:8848"
    nacos_namespace: str = "public"
    nacos_group: str = "DEFAULT_GROUP"
    nacos_username: str = "nacos"
    nacos_password: SecretStr

    langfuse_tracing_enabled: bool = False
    langfuse_host: str = ""
    langfuse_public_key: SecretStr = SecretStr("")
    langfuse_secret_key: SecretStr = SecretStr("")
    langfuse_capture_content: bool = False

    @field_validator("llm_temperature", mode="before")
    @classmethod
    def _empty_temperature_is_default(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("run_budget_max_tokens", "run_budget_max_wall_clock_s", mode="before")
    @classmethod
    def _empty_budget_limit_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("mcp_servers")
    @classmethod
    def _validate_mcp_servers(cls, value: str) -> str:
        parse_mcp_servers(value)
        return value

    @field_validator("langfuse_host")
    @classmethod
    def _normalize_langfuse_host(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @property
    def langfuse_host_valid(self) -> bool:
        """Whether LANGFUSE_HOST is blank or an http(s) base URL."""
        host = self.langfuse_host
        return not host or host.startswith(("http://", "https://"))

    @property
    def langfuse_tracing_active(self) -> bool:
        """Whether tracing is enabled with a valid host and both project keys configured."""
        return (
            self.langfuse_tracing_enabled
            and bool(self.langfuse_host)
            and self.langfuse_host_valid
            and bool(self.langfuse_public_key.get_secret_value().strip())
            and bool(self.langfuse_secret_key.get_secret_value().strip())
        )

    @field_validator("a2a_local_card_url_template")
    @classmethod
    def _validate_local_card_url_template(cls, value: str) -> str:
        return validate_agent_card_url_template(value)

    def mcp_server_urls(self) -> dict[str, str]:
        """Return the validated MCP Server id -> endpoint URL mapping."""
        return parse_mcp_servers(self.mcp_servers)


def load_settings(*, env_file: str | Path | None = ".env") -> Settings:
    """Load settings from the environment (optionally reading a dotenv file).

    Pyright cannot see that BaseSettings fills required fields from the environment
    and accepts the `_env_file` keyword, hence the narrow ignore.
    """
    return Settings(_env_file=env_file)  # pyright: ignore[reportCallIssue]
