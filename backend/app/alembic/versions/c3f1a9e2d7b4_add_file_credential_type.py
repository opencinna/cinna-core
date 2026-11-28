"""add file credential type

``credentialtype`` enum gains ``FILE`` (stored as the uppercase member name,
consistent with every existing label — see ab55mcpprovider01). ``ALTER TYPE …
ADD VALUE`` runs in an autocommit block; ``IF NOT EXISTS`` keeps it idempotent.

Revision ID: c3f1a9e2d7b4
Revises: b0d419f45935
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op


# revision identifiers, used by Alembic.
revision = "c3f1a9e2d7b4"
down_revision = "b0d419f45935"
branch_labels = None
depends_on = None


def upgrade():
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE credentialtype ADD VALUE IF NOT EXISTS 'FILE'")


def downgrade():
    # The 'FILE' enum value is intentionally left in place: PostgreSQL cannot
    # drop enum values without recreating the type, which is unsafe while rows
    # may reference it. Matches all prior credentialtype-adding migrations.
    pass
