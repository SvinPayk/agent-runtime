"""Application settings loaded from environment variables and an optional .env file."""

from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration; secrets are wrapped in SecretStr and never printed."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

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

    mcp_filesystem_url: str = "http://mcp-filesystem:3001/mcp"
    mcp_memory_url: str = ""
    tools_config_path: Path = Path("config/tools.yaml")
    worker_poll_interval_s: float = Field(default=0.25, gt=0.0, le=60.0)
    agent_id: str = Field(default="default", pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")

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


def load_settings(*, env_file: str | Path | None = ".env") -> Settings:
    """Load settings from the environment (optionally reading a dotenv file).

    Pyright cannot see that BaseSettings fills required fields from the environment
    and accepts the `_env_file` keyword, hence the narrow ignore.
    """
    return Settings(_env_file=env_file)  # pyright: ignore[reportCallIssue]
