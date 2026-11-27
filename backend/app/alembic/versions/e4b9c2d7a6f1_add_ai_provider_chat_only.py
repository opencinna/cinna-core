"""add ai_provider.chat_only and membership chat_only_override

Revision ID: e4b9c2d7a6f1
Revises: d8a2f6c4e1b7
Create Date: 2026-11-27 18:00:00.000000

``ai_provider.chat_only`` is NOT NULL with a server default of ``false``: every
existing Provider minted full-access keys, and the flag means "keys minted from
now on" (D4), so existing rows keep minting what they always minted. The
create-time default of ``true`` for a type that can scope a key is the
service's, never the schema's.

``managed_ai_credential_membership.chat_only_override`` is nullable: a rotate's
per-member answer, read by the next mint and cleared when it settles. No data
rewrite.
"""
import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision = 'e4b9c2d7a6f1'
down_revision = 'd8a2f6c4e1b7'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'ai_provider',
        sa.Column(
            'chat_only',
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        'managed_ai_credential_membership',
        sa.Column('chat_only_override', sa.Boolean(), nullable=True),
    )


def downgrade():
    op.drop_column('managed_ai_credential_membership', 'chat_only_override')
    op.drop_column('ai_provider', 'chat_only')
