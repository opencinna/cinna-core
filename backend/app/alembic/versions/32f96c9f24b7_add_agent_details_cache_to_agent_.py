"""add_agent_details_cache_to_agent_environment

Agent Details live cache: the resolved docs/AGENT_DETAILS.html / .md of the
active environment, beside the CLI-commands cache. All nullable, no backfill:
an environment created before this starts with NULL ("no custom file known")
and fills on its next activation or post-action pull.

Revision ID: 32f96c9f24b7
Revises: 9986644467ab
Create Date: 2026-11-26 19:33:14.431312

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '32f96c9f24b7'
down_revision = '9986644467ab'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('agent_environment', sa.Column('agent_details_format', sa.String(length=16), nullable=True))
    op.add_column('agent_environment', sa.Column('agent_details_content', sa.Text(), nullable=True))
    op.add_column('agent_environment', sa.Column('agent_details_warnings', sa.JSON(), nullable=True))
    op.add_column('agent_environment', sa.Column('agent_details_fetched_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('agent_environment', sa.Column('agent_details_error', sa.String(length=256), nullable=True))


def downgrade():
    op.drop_column('agent_environment', 'agent_details_error')
    op.drop_column('agent_environment', 'agent_details_fetched_at')
    op.drop_column('agent_environment', 'agent_details_warnings')
    op.drop_column('agent_environment', 'agent_details_content')
    op.drop_column('agent_environment', 'agent_details_format')
