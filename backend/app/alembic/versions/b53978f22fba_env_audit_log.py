"""env audit log

Evolves ``agent_env_action_log`` into the agent-environment audit log
(docs/plans/agent_env_audit_log_plan.md §1.4):

- drops both FKs (``environment_id``, ``agent_id`` become plain nullable
  UUIDs) so rows survive env/agent deletion;
- adds kind/operation/actor/trigger/denormalized-name/timing/version columns,
  backfilling ``operation_id = id`` and names from the live env/agent/owner;
- swaps the three old indexes for the ``ix_eal_*`` set;
- creates ``agent_env_action_output`` (captured container output, FK CASCADE);
- adds ``agent_environment.env_core_version`` / ``env_core_hash``.

Revision ID: b53978f22fba
Revises: c3f1a9e2d7b4
Create Date: 2026-12-03 19:25:53.698935

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision = "b53978f22fba"
down_revision = "c3f1a9e2d7b4"
branch_labels = None
depends_on = None

TABLE = "agent_env_action_log"
OUTPUT_TABLE = "agent_env_action_output"

_OLD_INDEXES = (
    ("ix_agent_env_action_log_environment_id", ["environment_id"]),
    ("ix_agent_env_action_log_agent_id", ["agent_id"]),
    ("ix_agent_env_action_log_executed_at", ["executed_at"]),
)


def upgrade():
    bind = op.get_bind()

    # 1. Drop the FKs (names looked up, never hard-coded).
    for fk in sa.inspect(bind).get_foreign_keys(TABLE):
        if fk.get("name") and set(fk["constrained_columns"]) & {"environment_id", "agent_id"}:
            op.drop_constraint(fk["name"], TABLE, type_="foreignkey")

    # 2. Both ids become nullable.
    op.alter_column(TABLE, "environment_id", existing_type=sa.Uuid(), nullable=True)
    op.alter_column(TABLE, "agent_id", existing_type=sa.Uuid(), nullable=True)

    # 3. New columns (server defaults for the NOT NULL ones).
    op.add_column(TABLE, sa.Column("scope", sa.String(16), nullable=False, server_default="environment"))
    op.add_column(TABLE, sa.Column("kind", sa.String(16), nullable=False, server_default="event"))
    op.add_column(TABLE, sa.Column("operation_id", sa.Uuid(), nullable=True))
    op.add_column(TABLE, sa.Column("batch_id", sa.Uuid(), nullable=True))
    op.add_column(TABLE, sa.Column("actor_type", sa.String(16), nullable=False, server_default="unknown"))
    op.add_column(TABLE, sa.Column("actor_user_id", sa.Uuid(), nullable=True))
    op.add_column(TABLE, sa.Column("actor_label", sa.String(255), nullable=True))
    op.add_column(TABLE, sa.Column("trigger", sa.String(48), nullable=False, server_default="unknown"))
    op.add_column(TABLE, sa.Column("agent_name", sa.String(255), nullable=True))
    op.add_column(TABLE, sa.Column("instance_name", sa.String(255), nullable=True))
    op.add_column(TABLE, sa.Column("env_template", sa.String(64), nullable=True))
    op.add_column(TABLE, sa.Column("owner_id", sa.Uuid(), nullable=True))
    op.add_column(TABLE, sa.Column("owner_email", sa.String(255), nullable=True))
    op.add_column(TABLE, sa.Column("started_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(TABLE, sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(TABLE, sa.Column("duration_ms", sa.Integer(), nullable=True))
    op.add_column(TABLE, sa.Column("versions_before", postgresql.JSONB(), nullable=True))
    op.add_column(TABLE, sa.Column("versions_after", postgresql.JSONB(), nullable=True))
    op.add_column(TABLE, sa.Column("has_output", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column(TABLE, sa.Column("is_noise", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column(TABLE, sa.Column("meta", postgresql.JSONB(), nullable=True))

    op.execute(f"UPDATE {TABLE} SET operation_id = id WHERE operation_id IS NULL")
    op.alter_column(TABLE, "operation_id", existing_type=sa.Uuid(), nullable=False)

    # 4. Backfill denormalized names from the live env/agent/owner.
    op.execute(
        f"""
        UPDATE {TABLE} l
        SET agent_name = a.name,
            owner_id = a.owner_id,
            owner_email = u.email,
            instance_name = e.instance_name,
            env_template = e.env_name
        FROM agent_environment e
        JOIN agent a ON a.id = e.agent_id
        JOIN "user" u ON u.id = a.owner_id
        WHERE e.id = l.environment_id
        """
    )

    # 5. Swap indexes.
    for name, _cols in _OLD_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
    op.create_index("ix_eal_executed_at", TABLE, [sa.text("executed_at DESC")])
    op.create_index("ix_eal_env_executed", TABLE, ["environment_id", sa.text("executed_at DESC")])
    op.create_index("ix_eal_owner_executed", TABLE, ["owner_id", sa.text("executed_at DESC")])
    op.create_index(
        "ix_eal_list_default",
        TABLE,
        [sa.text("executed_at DESC")],
        postgresql_where=sa.text("kind <> 'step' AND is_noise = false"),
    )
    op.create_index("ix_eal_operation_id", TABLE, ["operation_id"])
    op.create_index(
        "ix_eal_in_progress",
        TABLE,
        ["executed_at"],
        postgresql_where=sa.text("status = 'in_progress'"),
    )
    op.create_index(
        "ix_eal_batch_id",
        TABLE,
        ["batch_id"],
        postgresql_where=sa.text("batch_id IS NOT NULL"),
    )
    op.create_index("ix_eal_agent_id", TABLE, ["agent_id"])

    op.create_table(
        OUTPUT_TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("action_log_id", sa.Uuid(), nullable=False),
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("environment_id", sa.Uuid(), nullable=True),
        sa.Column("source", sa.String(24), nullable=False),
        sa.Column("container_name", sa.String(255), nullable=True),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("window_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("truncated", sa.Boolean(), nullable=False),
        sa.Column("redaction_hits", sa.Integer(), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["action_log_id"], [f"{TABLE}.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_agent_env_action_output_action_log_id"),
        OUTPUT_TABLE,
        ["action_log_id"],
    )

    # 5a. Env-core version + template hash (filled on next core copy / manifest read).
    op.add_column("agent_environment", sa.Column("env_core_version", sa.String(32), nullable=True))
    op.add_column("agent_environment", sa.Column("env_core_hash", sa.String(12), nullable=True))


def downgrade():
    op.drop_column("agent_environment", "env_core_hash")
    op.drop_column("agent_environment", "env_core_version")

    op.drop_index(op.f("ix_agent_env_action_output_action_log_id"), table_name=OUTPUT_TABLE)
    op.drop_table(OUTPUT_TABLE)

    # Rows that cannot satisfy the restored FKs / NOT NULL go.
    op.execute(
        f"""
        DELETE FROM {TABLE} l
        WHERE l.environment_id IS NULL
           OR l.agent_id IS NULL
           OR NOT EXISTS (SELECT 1 FROM agent_environment e WHERE e.id = l.environment_id)
           OR NOT EXISTS (SELECT 1 FROM agent a WHERE a.id = l.agent_id)
        """
    )

    for name in (
        "ix_eal_agent_id",
        "ix_eal_batch_id",
        "ix_eal_in_progress",
        "ix_eal_operation_id",
        "ix_eal_list_default",
        "ix_eal_owner_executed",
        "ix_eal_env_executed",
        "ix_eal_executed_at",
    ):
        op.drop_index(name, table_name=TABLE, if_exists=True)

    for column in (
        "meta",
        "is_noise",
        "has_output",
        "versions_after",
        "versions_before",
        "duration_ms",
        "finished_at",
        "started_at",
        "owner_email",
        "owner_id",
        "env_template",
        "instance_name",
        "agent_name",
        "trigger",
        "actor_label",
        "actor_user_id",
        "actor_type",
        "batch_id",
        "operation_id",
        "kind",
        "scope",
    ):
        op.drop_column(TABLE, column)

    op.alter_column(TABLE, "environment_id", existing_type=sa.Uuid(), nullable=False)
    op.alter_column(TABLE, "agent_id", existing_type=sa.Uuid(), nullable=False)
    op.create_foreign_key(
        "agent_env_action_log_environment_id_fkey",
        TABLE,
        "agent_environment",
        ["environment_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "agent_env_action_log_agent_id_fkey",
        TABLE,
        "agent",
        ["agent_id"],
        ["id"],
        ondelete="CASCADE",
    )
    for name, cols in _OLD_INDEXES:
        op.create_index(name, TABLE, cols)
