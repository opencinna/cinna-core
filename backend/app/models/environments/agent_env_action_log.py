import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Column, Field, SQLModel


class AgentEnvActionLog(SQLModel, table=True):
    """Audit log of agent-environment operations (the env audit log).

    One table, four row kinds (``kind``):
    - ``operation``: the root of a lifecycle op (create/start/stop/rebuild/...).
      Inserted at start with ``status="in_progress"`` and updated **once** at
      finish (status, finished_at, duration_ms, versions_after, is_noise).
    - ``step``: a sub-action recorded inside an open operation
      (``operation_id`` = the root's id). Immutable.
    - ``read``: an audited read (terminal session, logs follow, CLI exec).
    - ``event``: a standalone row with no enclosing op (legacy rows,
      ``cron_skipped`` outside an op). ``operation_id`` = own id.

    ``environment_id`` / ``agent_id`` are plain indexed UUIDs with no FK, so
    rows survive env/agent deletion and stay filterable by the old id. Names,
    owner and template are denormalized at write time for the same reason.

    Writes go through ``services/environments/env_audit/writer.py`` on their own
    DB session; queries through ``AgentEnvActionLogService``.

    Status values (free string): "success" | "error" | "skipped" |
    "in_progress" | "interrupted".

    ``detail`` / ``summary`` / ``meta`` are operational text only. They must
    NEVER contain secrets/credential payloads.
    """

    __tablename__ = "agent_env_action_log"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    environment_id: uuid.UUID | None = Field(
        default=None, sa_column=Column(sa.Uuid, nullable=True)
    )
    agent_id: uuid.UUID | None = Field(
        default=None, sa_column=Column(sa.Uuid, nullable=True)
    )
    # "environment" now; "platform" reserved for platform-scope events.
    scope: str = Field(
        default="environment",
        sa_column=Column(String(16), nullable=False, server_default="environment"),
    )
    # "operation" | "step" | "read" | "event"
    kind: str = Field(
        default="event",
        sa_column=Column(String(16), nullable=False, server_default="event"),
    )
    # root: own id; step: the root's id; event/read: own id. The writer always
    # sets it explicitly (the default only covers direct construction).
    operation_id: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_column=Column(sa.Uuid, nullable=False)
    )
    batch_id: uuid.UUID | None = Field(
        default=None, sa_column=Column(sa.Uuid, nullable=True)
    )

    # Lifecycle: create | start | stop | suspend | wake | restart | rebuild |
    # delete | discard. Steps: rebuild | setup_after_rebuild | package_install |
    # system_package_install | workspace_setup_script | workspace_setup |
    # credential_sync | file_sync | provisioning | cron_skipped. Reads:
    # terminal_session | logs_follow | logs_snapshot | cli_exec | run_command.
    action: str = Field(sa_column=Column(String(48), nullable=False))
    status: str = Field(sa_column=Column(String(24), nullable=False))
    # The critical_cause code when status="error" (links the env flag to the row).
    cause: str | None = Field(default=None, sa_column=Column(String(64), nullable=True))
    # Short human-readable cause line, safe to surface in lists.
    summary: str | None = Field(
        default=None, sa_column=Column(String(512), nullable=True)
    )
    # Full, untruncated error/output text. Source for "Show details".
    detail: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    executed_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )

    # Actor (who/what triggered it) — catalog in env_audit/catalog.py.
    actor_type: str = Field(
        default="unknown",
        sa_column=Column(String(16), nullable=False, server_default="unknown"),
    )
    actor_user_id: uuid.UUID | None = Field(
        default=None, sa_column=Column(sa.Uuid, nullable=True)
    )
    # Actor email at write time, or "scheduler" / "system".
    actor_label: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    trigger: str = Field(
        default="unknown",
        sa_column=Column(String(48), nullable=False, server_default="unknown"),
    )

    # Denormalized at write time (rows outlive the env/agent/user).
    agent_name: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    instance_name: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    env_template: str | None = Field(
        default=None, sa_column=Column(String(64), nullable=True)
    )
    owner_id: uuid.UUID | None = Field(
        default=None, sa_column=Column(sa.Uuid, nullable=True)
    )
    owner_email: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )

    started_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    finished_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    duration_ms: int | None = Field(
        default=None, sa_column=Column(Integer, nullable=True)
    )
    versions_before: dict | None = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )
    versions_after: dict | None = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )
    has_output: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default=sa.false()),
    )
    is_noise: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default=sa.false()),
    )
    # Small structured extras (exit_code, command preview, lines, source_ip,
    # failed_step_id, core_version_drift).
    meta: dict | None = Field(default=None, sa_column=Column(JSONB, nullable=True))


_eal = AgentEnvActionLog.__table__.c
Index("ix_eal_executed_at", _eal.executed_at.desc())
Index("ix_eal_env_executed", _eal.environment_id, _eal.executed_at.desc())
Index("ix_eal_owner_executed", _eal.owner_id, _eal.executed_at.desc())
# The default admin page: roots/reads/events that are not noise, newest first.
Index(
    "ix_eal_list_default",
    _eal.executed_at.desc(),
    postgresql_where=sa.text("kind <> 'step' AND is_noise = false"),
)
Index("ix_eal_operation_id", _eal.operation_id)
# The retention job's stale sweep (in_progress roots/reads older than 6 h).
Index(
    "ix_eal_in_progress",
    _eal.executed_at,
    postgresql_where=sa.text("status = 'in_progress'"),
)
Index(
    "ix_eal_batch_id",
    _eal.batch_id,
    postgresql_where=sa.text("batch_id IS NOT NULL"),
)
Index("ix_eal_agent_id", _eal.agent_id)


class AgentEnvActionOutput(SQLModel, table=True):
    """Redacted container output captured for an audit-log row.

    ``source``: "window" (the op's time window, captured after the op) or
    "pre_removal_tail" (the container tail captured before removal).
    Deleted with its log row (FK CASCADE) and by retention.
    """

    __tablename__ = "agent_env_action_output"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    action_log_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            ForeignKey("agent_env_action_log.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    operation_id: uuid.UUID = Field(sa_column=Column(sa.Uuid, nullable=False))
    environment_id: uuid.UUID | None = Field(
        default=None, sa_column=Column(sa.Uuid, nullable=True)
    )
    source: str = Field(sa_column=Column(String(24), nullable=False))
    container_name: str | None = Field(
        default=None, sa_column=Column(String(255), nullable=True)
    )
    window_start: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    window_end: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    content: str = Field(default="", sa_column=Column(Text, nullable=False))
    byte_size: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    truncated: bool = Field(default=False, sa_column=Column(Boolean, nullable=False))
    redaction_hits: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    captured_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )


class AgentEnvActionLogPublic(SQLModel):
    """Public response model for AgentEnvActionLog (owners see the actor too)."""

    id: uuid.UUID
    environment_id: uuid.UUID | None = None
    agent_id: uuid.UUID | None = None
    scope: str = "environment"
    kind: str = "event"
    operation_id: uuid.UUID
    batch_id: uuid.UUID | None = None
    action: str
    status: str
    cause: str | None = None
    summary: str | None = None
    detail: str | None = None
    executed_at: datetime
    actor_type: str = "unknown"
    actor_user_id: uuid.UUID | None = None
    actor_label: str | None = None
    trigger: str = "unknown"
    agent_name: str | None = None
    instance_name: str | None = None
    env_template: str | None = None
    owner_id: uuid.UUID | None = None
    owner_email: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int | None = None
    versions_before: dict | None = None
    versions_after: dict | None = None
    has_output: bool = False
    is_noise: bool = False
    meta: dict | None = None


class AgentEnvActionLogsPublic(SQLModel):
    """List response model for AgentEnvActionLog."""

    data: list[AgentEnvActionLogPublic]
    count: int


class AgentEnvActionOutputPublic(SQLModel):
    """Public response model for AgentEnvActionOutput."""

    id: uuid.UUID
    action_log_id: uuid.UUID
    operation_id: uuid.UUID
    environment_id: uuid.UUID | None = None
    source: str
    container_name: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    content: str
    byte_size: int
    truncated: bool
    redaction_hits: int
    captured_at: datetime


class AgentEnvActionLogDetailPublic(SQLModel):
    """One audit row with its steps and captured outputs."""

    log: AgentEnvActionLogPublic
    steps: list[AgentEnvActionLogPublic]
    outputs: list[AgentEnvActionOutputPublic]


class AgentEnvAuditCatalogPublic(SQLModel):
    """Filter vocabulary for the audit log UI."""

    actions: list[str]
    triggers: list[str]
    actor_types: list[str]
    kinds: list[str]
    statuses: list[str]
