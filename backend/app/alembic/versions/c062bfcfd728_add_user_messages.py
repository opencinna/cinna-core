"""user messages: five tables; the downgrade drops them

Revision ID: c062bfcfd728
Revises: a6d1c83e5b27
Create Date: 2026-12-11 17:15:28.829669

"""
from alembic import op
import sqlalchemy as sa
import sqlmodel.sql.sqltypes

# revision identifiers, used by Alembic.
revision = 'c062bfcfd728'
down_revision = 'a6d1c83e5b27'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('user_message',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('thread_id', sa.Uuid(), nullable=False),
    sa.Column('reply_to', sa.Uuid(), nullable=True),
    sa.Column('sender_id', sa.Uuid(), nullable=True),
    sa.Column('recipient_id', sa.Uuid(), nullable=True),
    sa.Column('title', sqlmodel.sql.sqltypes.AutoString(length=200), nullable=False),
    sa.Column('summary', sqlmodel.sql.sqltypes.AutoString(length=500), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['recipient_id'], ['user.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['sender_id'], ['user.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_user_message_recipient_id'), 'user_message', ['recipient_id'], unique=False)
    op.create_index(op.f('ix_user_message_sender_id'), 'user_message', ['sender_id'], unique=False)
    op.create_index(op.f('ix_user_message_thread_id'), 'user_message', ['thread_id'], unique=False)
    op.create_table('user_message_mute',
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('muted_user_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['muted_user_id'], ['user.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'muted_user_id')
    )
    op.create_table('user_message_send',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('sender_id', sa.Uuid(), nullable=False),
    sa.Column('client_ref', sqlmodel.sql.sqltypes.AutoString(length=100), nullable=False),
    sa.Column('content_hash', sqlmodel.sql.sqltypes.AutoString(length=64), nullable=False),
    sa.Column('message_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['sender_id'], ['user.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('sender_id', 'client_ref', name='uq_user_message_send_ref')
    )
    op.create_index('ix_user_message_send_sender_created', 'user_message_send', ['sender_id', 'created_at'], unique=False)
    op.create_table('user_message_file',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('message_id', sa.Uuid(), nullable=False),
    sa.Column('path', sqlmodel.sql.sqltypes.AutoString(length=1024), nullable=False),
    sa.Column('size', sa.BigInteger(), nullable=False),
    sa.Column('mime_type', sqlmodel.sql.sqltypes.AutoString(length=255), nullable=False),
    sa.Column('sha256', sqlmodel.sql.sqltypes.AutoString(length=64), nullable=False),
    sa.ForeignKeyConstraint(['message_id'], ['user_message.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_user_message_file_message_id'), 'user_message_file', ['message_id'], unique=False)
    op.create_table('user_message_side',
    sa.Column('message_id', sa.Uuid(), nullable=False),
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('role', sqlmodel.sql.sqltypes.AutoString(length=16), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('read_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('handled_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('archived_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['message_id'], ['user_message.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('message_id', 'user_id')
    )
    op.create_index('ix_user_message_side_cursor', 'user_message_side', ['user_id', 'updated_at', 'message_id'], unique=False)
    op.create_index('ix_user_message_side_waiting', 'user_message_side', ['user_id'], unique=False, postgresql_where=sa.text("role = 'recipient' AND handled_at IS NULL AND archived_at IS NULL"))


def downgrade():
    op.drop_index('ix_user_message_side_waiting', table_name='user_message_side', postgresql_where=sa.text("role = 'recipient' AND handled_at IS NULL AND archived_at IS NULL"))
    op.drop_index('ix_user_message_side_cursor', table_name='user_message_side')
    op.drop_table('user_message_side')
    op.drop_index(op.f('ix_user_message_file_message_id'), table_name='user_message_file')
    op.drop_table('user_message_file')
    op.drop_index('ix_user_message_send_sender_created', table_name='user_message_send')
    op.drop_table('user_message_send')
    op.drop_table('user_message_mute')
    op.drop_index(op.f('ix_user_message_thread_id'), table_name='user_message')
    op.drop_index(op.f('ix_user_message_sender_id'), table_name='user_message')
    op.drop_index(op.f('ix_user_message_recipient_id'), table_name='user_message')
    op.drop_table('user_message')
