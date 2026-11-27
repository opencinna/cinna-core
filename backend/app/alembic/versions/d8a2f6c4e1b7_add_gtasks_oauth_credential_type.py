"""add gtasks_oauth to credential_type enum

Revision ID: d8a2f6c4e1b7
Revises: b7d4e2a91c3f
Create Date: 2026-11-27 12:00:00.000000

"""
from alembic import op


# revision identifiers, used by Alembic.
revision = 'd8a2f6c4e1b7'
down_revision = 'b7d4e2a91c3f'
branch_labels = None
depends_on = None


def upgrade():
    # Google Tasks OAuth credential type. SQLAlchemy stores the Python enum
    # member name (uppercase), matching c3e7a1d9b2f4 (GMEET_OAUTH, ...).
    op.execute("ALTER TYPE credentialtype ADD VALUE IF NOT EXISTS 'GTASKS_OAUTH'")


def downgrade():
    # PostgreSQL does not support removing enum values directly; left as a
    # no-op, matching the other credentialtype-adding migrations.
    pass
