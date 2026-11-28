"""add_env_runtime_versions

Engine/runtime versions an environment reported via env-core
``GET /runtime/manifest`` (core engine upgrade, E7). All nullable, no
backfill: NULL means "unknown, built before versioning".

Revision ID: 9c30e2c74b26
Revises: e4b9c2d7a6f1
Create Date: 2026-11-28 09:23:39.373619

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = '9c30e2c74b26'
down_revision = 'e4b9c2d7a6f1'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('agent_environment', sa.Column('image_version', sa.String(length=32), nullable=True))
    op.add_column('agent_environment', sa.Column('opencode_version', sa.String(length=32), nullable=True))
    op.add_column('agent_environment', sa.Column('claude_code_version', sa.String(length=32), nullable=True))
    op.add_column('agent_environment', sa.Column('claude_agent_sdk_version', sa.String(length=32), nullable=True))
    op.add_column('agent_environment', sa.Column('runtime_manifest', postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column('agent_environment', sa.Column('runtime_manifest_at', sa.DateTime(timezone=True), nullable=True))
    op.create_index(op.f('ix_agent_environment_claude_code_version'), 'agent_environment', ['claude_code_version'], unique=False)
    op.create_index(op.f('ix_agent_environment_image_version'), 'agent_environment', ['image_version'], unique=False)
    op.create_index(op.f('ix_agent_environment_opencode_version'), 'agent_environment', ['opencode_version'], unique=False)


def downgrade():
    op.drop_index(op.f('ix_agent_environment_opencode_version'), table_name='agent_environment')
    op.drop_index(op.f('ix_agent_environment_image_version'), table_name='agent_environment')
    op.drop_index(op.f('ix_agent_environment_claude_code_version'), table_name='agent_environment')
    op.drop_column('agent_environment', 'runtime_manifest_at')
    op.drop_column('agent_environment', 'runtime_manifest')
    op.drop_column('agent_environment', 'claude_agent_sdk_version')
    op.drop_column('agent_environment', 'claude_code_version')
    op.drop_column('agent_environment', 'opencode_version')
    op.drop_column('agent_environment', 'image_version')
