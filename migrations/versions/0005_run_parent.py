"""add runs.parent_run_id for delegated child Runs

Revision ID: 0005_run_parent
Revises: 0004_a2a_tasks
Create Date: 2026-12-27

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_run_parent"
down_revision: str | Sequence[str] | None = "0004_a2a_tasks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add nullable parent_run_id UUID FK with an index for child Run lookups."""
    op.add_column(
        "runs",
        sa.Column("parent_run_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "runs_parent_run_id_fkey",
        "runs",
        "runs",
        ["parent_run_id"],
        ["id"],
    )
    op.create_index("runs_parent_run_id_idx", "runs", ["parent_run_id"], unique=False)


def downgrade() -> None:
    """Drop the parent Run link."""
    op.drop_index("runs_parent_run_id_idx", table_name="runs")
    op.drop_constraint("runs_parent_run_id_fkey", "runs", type_="foreignkey")
    op.drop_column("runs", "parent_run_id")
