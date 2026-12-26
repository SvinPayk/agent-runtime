"""add hitl_requests, audit_events, runs.conversation and restricted app role

Revision ID: 0002_policy_audit_hitl
Revises: 0001_create_runs
Create Date: 2026-12-27

Append-only audit: the runtime connects as a dedicated non-owner role that gets
SELECT/INSERT on audit_events only; UPDATE/DELETE/TRUNCATE are revoked.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from agent_runtime.infrastructure.config import Settings, load_settings

revision: str = "0002_policy_audit_hitl"
down_revision: str | Sequence[str] | None = "0001_create_runs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _quote_ident(name: str) -> str:
    if not name:
        raise ValueError("SQL identifier must not be blank")
    return '"' + name.replace('"', '""') + '"'


def _quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _role_grants(settings: Settings, admin_role: str) -> None:
    app = _quote_ident(settings.postgres_app_user)
    admin = _quote_ident(admin_role)
    database = _quote_ident(settings.postgres_db)
    op.execute(f"GRANT USAGE ON SCHEMA public TO {app}")
    op.execute(f"GRANT CONNECT ON DATABASE {database} TO {app}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE runs, hitl_requests TO {app}")
    op.execute(f"GRANT SELECT, INSERT ON TABLE audit_events TO {app}")
    op.execute(
        f"REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE audit_events FROM {app}"
    )
    op.execute("REVOKE ALL ON TABLE audit_events FROM PUBLIC")
    op.execute(f"GRANT USAGE, SELECT ON SEQUENCE audit_events_id_seq TO {app}")
    op.execute(
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {admin} IN SCHEMA public "
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {app}"
    )
    op.execute(
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {admin} IN SCHEMA public "
        f"GRANT USAGE, SELECT ON SEQUENCES TO {app}"
    )


def upgrade() -> None:
    """Create HITL/audit tables, add runs.conversation and enforce audit append-only role."""
    settings = load_settings()
    bind = op.get_bind()
    admin_role_raw = bind.execute(sa.text("SELECT current_user")).scalar_one()
    if not isinstance(admin_role_raw, str):
        raise RuntimeError("could not determine current database role")
    admin_role = admin_role_raw
    app_role = _quote_ident(settings.postgres_app_user)
    app_password = _quote_literal(settings.postgres_app_password.get_secret_value())

    role_exists = (
        bind.execute(
            sa.text("SELECT 1 FROM pg_roles WHERE rolname = :name"),
            {"name": settings.postgres_app_user},
        ).first()
        is not None
    )
    if role_exists:
        op.execute(
            f"ALTER ROLE {app_role} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
            f"PASSWORD {app_password}"
        )
    else:
        op.execute(
            f"CREATE ROLE {app_role} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
            f"PASSWORD {app_password}"
        )

    op.add_column(
        "runs",
        sa.Column("conversation", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_table(
        "hitl_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("tool_call_id", sa.Text(), nullable=True),
        sa.Column("tool_name", sa.Text(), nullable=True),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("response", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("decided_by", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "run_id", "kind", "tool_call_id", name="hitl_requests_run_kind_tool_call_uidx"
        ),
    )
    op.create_index(
        "hitl_requests_status_idx",
        "hitl_requests",
        ["status", "created_at"],
        unique=False,
    )
    op.create_table(
        "audit_events",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("task_id", sa.Text(), nullable=True),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("tool_name", sa.Text(), nullable=True),
        sa.Column("hitl_request_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("audit_events_run_id_idx", "audit_events", ["run_id", "id"], unique=False)

    _role_grants(settings, admin_role)


def downgrade() -> None:
    """Drop HITL/audit tables and conversation column, then remove the app role grants."""
    settings = load_settings()
    bind = op.get_bind()
    admin_role_raw = bind.execute(sa.text("SELECT current_user")).scalar_one()
    if not isinstance(admin_role_raw, str):
        raise RuntimeError("could not determine current database role")
    admin = _quote_ident(admin_role_raw)
    app = _quote_ident(settings.postgres_app_user)
    database = _quote_ident(settings.postgres_db)

    op.drop_index("audit_events_run_id_idx", table_name="audit_events")
    op.drop_table("audit_events")
    op.drop_index("hitl_requests_status_idx", table_name="hitl_requests")
    op.drop_table("hitl_requests")
    op.drop_column("runs", "conversation")

    op.execute(
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {admin} IN SCHEMA public "
        f"REVOKE ALL ON TABLES FROM {app}"
    )
    op.execute(
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {admin} IN SCHEMA public "
        f"REVOKE ALL ON SEQUENCES FROM {app}"
    )
    op.execute(f"REVOKE ALL ON SCHEMA public FROM {app}")
    op.execute(f"REVOKE ALL ON DATABASE {database} FROM {app}")
    op.execute(f"DROP ROLE IF EXISTS {app}")
