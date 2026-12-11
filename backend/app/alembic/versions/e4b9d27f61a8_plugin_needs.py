"""plugin needs: what an installed plugin needs and the repositories its owner chose

Adds two nullable columns to ``agent_plugin_link``. Additive; the downgrade drops
them, so owners choose and confirm their repositories again.

Revision ID: e4b9d27f61a8
Revises: c7e2f93a10d4
Create Date: 2026-12-11 00:00:00.000000

"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "e4b9d27f61a8"
down_revision = "c7e2f93a10d4"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "agent_plugin_link", sa.Column("snapshot_needs", JSONB(), nullable=True)
    )
    op.add_column(
        "agent_plugin_link", sa.Column("repo_bindings", JSONB(), nullable=True)
    )


def downgrade():
    op.drop_column("agent_plugin_link", "repo_bindings")
    op.drop_column("agent_plugin_link", "snapshot_needs")
