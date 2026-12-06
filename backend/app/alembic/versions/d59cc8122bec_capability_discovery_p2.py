"""capability discovery p2: proposal action and brief, local_agent trust

Revision ID: d59cc8122bec
Revises: 653283697b36
Create Date: 2026-12-06 12:00:00.000000

"""
import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from alembic import op

# revision identifiers, used by Alembic.
revision = 'd59cc8122bec'
down_revision = '653283697b36'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'capability_proposal',
        sa.Column('action', sqlmodel.sql.sqltypes.AutoString(length=20), nullable=True),
    )
    op.add_column(
        'capability_proposal',
        sa.Column('brief', sqlmodel.sql.sqltypes.AutoString(length=1000), nullable=True),
    )
    op.add_column(
        'capability_source_trust',
        sa.Column('local_agent_id', sqlmodel.sql.sqltypes.AutoString(length=36), nullable=True),
    )
    op.drop_index(
        'uq_capability_source_trust_user',
        table_name='capability_source_trust',
        postgresql_where=sa.text('agent_id IS NULL'),
    )
    op.create_index(
        'uq_capability_source_trust_user',
        'capability_source_trust',
        ['user_id', 'source_id'],
        unique=True,
        postgresql_where=sa.text('agent_id IS NULL AND local_agent_id IS NULL'),
    )
    op.create_index(
        'uq_capability_source_trust_local_agent',
        'capability_source_trust',
        ['user_id', 'local_agent_id', 'source_id'],
        unique=True,
        postgresql_where=sa.text('local_agent_id IS NOT NULL'),
    )
    op.create_check_constraint(
        'ck_capability_source_trust_one_scope',
        'capability_source_trust',
        'NOT (agent_id IS NOT NULL AND local_agent_id IS NOT NULL)',
    )


def downgrade():
    op.execute('DELETE FROM capability_source_trust WHERE local_agent_id IS NOT NULL')
    op.drop_constraint(
        'ck_capability_source_trust_one_scope', 'capability_source_trust', type_='check'
    )
    op.drop_index(
        'uq_capability_source_trust_local_agent',
        table_name='capability_source_trust',
        postgresql_where=sa.text('local_agent_id IS NOT NULL'),
    )
    op.drop_index(
        'uq_capability_source_trust_user',
        table_name='capability_source_trust',
        postgresql_where=sa.text('agent_id IS NULL AND local_agent_id IS NULL'),
    )
    op.create_index(
        'uq_capability_source_trust_user',
        'capability_source_trust',
        ['user_id', 'source_id'],
        unique=True,
        postgresql_where=sa.text('agent_id IS NULL'),
    )
    op.drop_column('capability_source_trust', 'local_agent_id')
    op.drop_column('capability_proposal', 'brief')
    op.drop_column('capability_proposal', 'action')
