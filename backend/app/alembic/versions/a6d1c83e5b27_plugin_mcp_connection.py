"""plugin mcp connection: a user's sign-ins to the MCP servers of their plugins

One new table. The downgrade drops it; the sign-ins' credentials stay behind as
ordinary MCP provider credentials of their owners.

Revision ID: a6d1c83e5b27
Revises: e4b9d27f61a8
Create Date: 2026-12-11 05:37:03.701578

"""
import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op

revision = "a6d1c83e5b27"
down_revision = "e4b9d27f61a8"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "plugin_mcp_connection",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("server_url", sa.Text(), nullable=False),
        sa.Column(
            "url_hash", sqlmodel.sql.sqltypes.AutoString(length=64), nullable=False
        ),
        sa.Column("credential_id", sa.Uuid(), nullable=True),
        sa.Column("refresh_claim", sa.Uuid(), nullable=True),
        sa.Column("refresh_claimed_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("probe", sqlmodel.sql.sqltypes.AutoString(length=16), nullable=False),
        sa.Column("probed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["credential_id"], ["credential.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "url_hash", name="uq_plugin_mcp_connection_user_url"
        ),
    )
    op.create_index(
        "ix_plugin_mcp_connection_credential_id",
        "plugin_mcp_connection",
        ["credential_id"],
        unique=False,
    )


def downgrade():
    op.drop_index(
        "ix_plugin_mcp_connection_credential_id", table_name="plugin_mcp_connection"
    )
    op.drop_table("plugin_mcp_connection")
