"""add pending_notification table

Outbox for digest-mode system notifications (notification digest sweep).

Revision ID: b7d4e2a91c3f
Revises: 32f96c9f24b7
Create Date: 2026-11-27 10:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
import sqlmodel.sql.sqltypes

# revision identifiers, used by Alembic.
revision = 'b7d4e2a91c3f'
down_revision = '32f96c9f24b7'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'pending_notification',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('notification_type', sqlmodel.sql.sqltypes.AutoString(length=64), nullable=False),
        sa.Column('subject_id', sa.Uuid(), nullable=True),
        sa.Column('payload', sa.JSON(), server_default=sa.text("'{}'::json"), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('attempts', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('dropped_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('drop_reason', sqlmodel.sql.sqltypes.AutoString(length=32), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['user.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'user_id', 'notification_type', 'subject_id',
            name='uq_pending_notification_subject',
        ),
    )
    op.create_index(
        'ix_pending_notification_open',
        'pending_notification',
        ['user_id', 'created_at'],
        unique=False,
        postgresql_where=sa.text('sent_at IS NULL AND dropped_at IS NULL'),
    )


def downgrade():
    op.drop_index(
        'ix_pending_notification_open',
        table_name='pending_notification',
        postgresql_where=sa.text('sent_at IS NULL AND dropped_at IS NULL'),
    )
    op.drop_table('pending_notification')
