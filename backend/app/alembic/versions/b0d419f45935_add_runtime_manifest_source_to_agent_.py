"""add runtime_manifest_source to agent_environment

Revision ID: b0d419f45935
Revises: 9c30e2c74b26
Create Date: 2026-11-28 15:13:00.608899

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'b0d419f45935'
down_revision = '9c30e2c74b26'
branch_labels = None
depends_on = None


def upgrade():
    # "live" | "image" | NULL — where the recorded runtime versions came from.
    # No backfill: existing records stay NULL (they were all live reads).
    op.add_column('agent_environment', sa.Column('runtime_manifest_source', sa.String(length=16), nullable=True))


def downgrade():
    op.drop_column('agent_environment', 'runtime_manifest_source')
