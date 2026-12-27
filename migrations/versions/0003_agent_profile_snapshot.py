"""add runs.agent_id and profile_snapshot, scope idempotency by agent

Revision ID: 0003_agent_profile_snapshot
Revises: 0002_policy_audit_hitl
Create Date: 2026-12-27

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_agent_profile_snapshot"
down_revision: str | Sequence[str] | None = "0002_policy_audit_hitl"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add agent_id/profile_snapshot to runs and replace task_id unique index."""
    op.add_column(
        "runs",
        sa.Column("agent_id", sa.Text(), nullable=False, server_default=sa.text("'default'")),
    )
    op.add_column(
        "runs",
        sa.Column("profile_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.alter_column("runs", "agent_id", server_default=None)
    op.drop_index("runs_task_id_uidx", table_name="runs")
    op.create_index("runs_agent_task_uidx", "runs", ["agent_id", "task_id"], unique=True)


def downgrade() -> None:
    """Restore the global task_id unique index and drop agent columns."""
    op.drop_index("runs_agent_task_uidx", table_name="runs")
    op.create_index("runs_task_id_uidx", "runs", ["task_id"], unique=True)
    op.drop_column("runs", "profile_snapshot")
    op.drop_column("runs", "agent_id")
