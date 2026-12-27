"""add tool_ledger for idempotent write calls with Lease ownership

Revision ID: 0006_tool_ledger
Revises: 0005_run_parent
Create Date: 2026-12-27

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from agent_runtime.infrastructure.config import Settings, load_settings

revision: str = "0006_tool_ledger"
down_revision: str | Sequence[str] | None = "0005_run_parent"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _quote_ident(name: str) -> str:
    if not name:
        raise ValueError("SQL identifier must not be blank")
    return '"' + name.replace('"', '""') + '"'


def _grant_app_role(settings: Settings) -> None:
    app = _quote_ident(settings.postgres_app_user)
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON TABLE tool_ledger TO {app}")
    # 0002 grants DELETE on future tables via ALTER DEFAULT PRIVILEGES; Ledger rows are
    # append/update-only for the runtime role, so revoke the inherited privileges explicitly.
    op.execute(f"REVOKE DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE tool_ledger FROM {app}")
    op.execute("REVOKE ALL ON TABLE tool_ledger FROM PUBLIC")


def upgrade() -> None:
    """Create the Ledger table with its status contract and grant the runtime role DML."""
    settings = load_settings()
    op.create_table(
        "tool_ledger",
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column("args_hash", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("owner_id", sa.Text(), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "claimed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('claimed', 'completed', 'failed', 'uncertain')",
            name="tool_ledger_status_check",
        ),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"]),
        sa.PrimaryKeyConstraint("idempotency_key"),
    )
    op.create_index(
        "tool_ledger_status_lease_idx",
        "tool_ledger",
        ["status", "lease_expires_at"],
        unique=False,
    )
    _grant_app_role(settings)


def downgrade() -> None:
    """Drop the Ledger table and its index (grants disappear with the table)."""
    op.drop_index("tool_ledger_status_lease_idx", table_name="tool_ledger")
    op.drop_table("tool_ledger")
