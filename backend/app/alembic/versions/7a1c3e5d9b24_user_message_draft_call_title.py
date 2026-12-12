"""user message draft call_title

The title the agent or CLI gave a draft, kept apart from ``title`` (which the
owner may edit) so a ``messages_send`` call can always be matched to its draft.

Revision ID: 7a1c3e5d9b24
Revises: 6f875dc90037
Create Date: 2026-12-12 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
import sqlmodel.sql.sqltypes

# revision identifiers, used by Alembic.
revision = '7a1c3e5d9b24'
down_revision = '6f875dc90037'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'user_message_draft',
        sa.Column('call_title', sqlmodel.sql.sqltypes.AutoString(length=200), nullable=True),
    )
    op.execute("UPDATE user_message_draft SET call_title = title")
    op.alter_column('user_message_draft', 'call_title', nullable=False)


def downgrade():
    op.drop_column('user_message_draft', 'call_title')
