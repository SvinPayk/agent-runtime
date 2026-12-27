"""add a2a_tasks for the Postgres-backed A2A TaskStore

Revision ID: 0004_a2a_tasks
Revises: 0003_agent_profile_snapshot
Create Date: 2026-12-27

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from agent_runtime.infrastructure.config import Settings, load_settings

revision: str = "0004_a2a_tasks"
down_revision: str | Sequence[str] | None = "0003_agent_profile_snapshot"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _quote_ident(name: str) -> str:
    if not name:
        raise ValueError("SQL identifier must not be blank")
    return '"' + name.replace('"', '""') + '"'


def _grant_app_role(settings: Settings) -> None:
    app = _quote_ident(settings.postgres_app_user)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE a2a_tasks TO {app}")


def upgrade() -> None:
    """Create the A2A task persistence table and grant the runtime role access."""
    settings = load_settings()
    op.create_table(
        "a2a_tasks",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("agent_id", sa.Text(), nullable=False),
        sa.Column("context_id", sa.Text(), nullable=False),
        sa.Column("task", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("a2a_tasks_agent_id_idx", "a2a_tasks", ["agent_id"], unique=False)
    _grant_app_role(settings)


def downgrade() -> None:
    """Drop the A2A task persistence table."""
    op.drop_index("a2a_tasks_agent_id_idx", table_name="a2a_tasks")
    op.drop_table("a2a_tasks")
