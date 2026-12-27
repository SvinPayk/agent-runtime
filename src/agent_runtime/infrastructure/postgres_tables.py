"""SQLAlchemy Core table definitions shared by the Postgres repository adapters."""

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID

metadata = MetaData()

runs_table = Table(
    "runs",
    metadata,
    Column("id", PgUUID(as_uuid=True), primary_key=True),
    Column("agent_id", Text, nullable=False),
    Column("parent_run_id", PgUUID(as_uuid=True), ForeignKey("runs.id"), nullable=True),
    Column("task_id", Text, nullable=False),
    Column("input", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("profile_snapshot", JSONB(astext_type=Text()), nullable=True),
    Column("output", JSONB(astext_type=Text()), nullable=True),
    Column("error", JSONB(astext_type=Text()), nullable=True),
    Column("message_history", JSONB(astext_type=Text()), nullable=False),
    Column("conversation", JSONB(astext_type=Text()), nullable=True),
    Column("budget", JSONB(astext_type=Text()), nullable=False),
    Column("usage", JSONB(astext_type=Text()), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True), nullable=True),
)
Index("runs_parent_run_id_idx", runs_table.c.parent_run_id)

hitl_requests_table = Table(
    "hitl_requests",
    metadata,
    Column("id", PgUUID(as_uuid=True), primary_key=True),
    Column("run_id", PgUUID(as_uuid=True), ForeignKey("runs.id"), nullable=False),
    Column("kind", Text, nullable=False),
    Column("tool_call_id", Text, nullable=True),
    Column("tool_name", Text, nullable=True),
    Column("payload", JSONB(astext_type=Text()), nullable=False),
    Column("status", Text, nullable=False),
    Column("response", JSONB(astext_type=Text()), nullable=True),
    Column("decided_by", Text, nullable=True),
    Column("expires_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("resolved_at", DateTime(timezone=True), nullable=True),
    UniqueConstraint(
        "run_id", "kind", "tool_call_id", name="hitl_requests_run_kind_tool_call_uidx"
    ),
)
Index("hitl_requests_status_idx", hitl_requests_table.c.status, hitl_requests_table.c.created_at)

a2a_tasks_table = Table(
    "a2a_tasks",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_id", Text, nullable=False),
    Column("context_id", Text, nullable=False),
    Column("task", JSONB(astext_type=Text()), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)
Index("a2a_tasks_agent_id_idx", a2a_tasks_table.c.agent_id)

audit_events_table = Table(
    "audit_events",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("run_id", PgUUID(as_uuid=True), nullable=True),
    Column("task_id", Text, nullable=True),
    Column("event_type", Text, nullable=False),
    Column("actor", Text, nullable=False),
    Column("tool_name", Text, nullable=True),
    Column("hitl_request_id", PgUUID(as_uuid=True), nullable=True),
    Column("payload", JSONB(astext_type=Text()), nullable=False),
)
Index("audit_events_run_id_idx", audit_events_table.c.run_id, audit_events_table.c.id)

tool_ledger_table = Table(
    "tool_ledger",
    metadata,
    Column("idempotency_key", Text, primary_key=True),
    Column("run_id", PgUUID(as_uuid=True), ForeignKey("runs.id"), nullable=False),
    Column("task_id", Text, nullable=False),
    Column("tool_name", Text, nullable=False),
    Column("args_hash", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("owner_id", Text, nullable=True),
    Column("attempt", Integer, nullable=False, server_default="1"),
    Column("lease_expires_at", DateTime(timezone=True), nullable=True),
    Column("result", JSONB(astext_type=Text()), nullable=True),
    Column("error", JSONB(astext_type=Text()), nullable=True),
    Column("claimed_at", DateTime(timezone=True), nullable=False),
    Column("completed_at", DateTime(timezone=True), nullable=True),
    CheckConstraint(
        "status IN ('claimed', 'completed', 'failed', 'uncertain')",
        name="tool_ledger_status_check",
    ),
)
Index(
    "tool_ledger_status_lease_idx", tool_ledger_table.c.status, tool_ledger_table.c.lease_expires_at
)
