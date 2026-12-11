"""add oauth_app registry and oauth2_app credential type

Creates the OAuth Applications registry (``oauth_app``), adds the
``oauth2_app`` credential type, ``credential.oauth_app_id`` (FK ON DELETE
RESTRICT, indexed) and the PKCE / app columns of ``credential_oauth_state``.

Revision ID: 34f5d0a694f6
Revises: b53978f22fba
Create Date: 2026-12-05 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = '34f5d0a694f6'
down_revision = 'b53978f22fba'
branch_labels = None
depends_on = None


def upgrade():
    # SQLAlchemy stores the Python enum member name (uppercase), matching
    # d8a2f6c4e1b7 (GTASKS_OAUTH).
    # Autocommit block: a new enum value cannot be used (b3e8d41c7a92 queries it)
    # until it is committed, and env.py runs all pending migrations in one
    # transaction.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE credentialtype ADD VALUE IF NOT EXISTS 'OAUTH2_APP'")

    op.create_table('oauth_app',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('name', sqlmodel.sql.sqltypes.AutoString(length=255), nullable=False),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('authorization_endpoint', sa.Text(), nullable=False),
    sa.Column('token_endpoint', sa.Text(), nullable=False),
    sa.Column('revocation_endpoint', sa.Text(), nullable=True),
    sa.Column('userinfo_endpoint', sa.Text(), nullable=True),
    sa.Column('api_base_url', sa.Text(), nullable=True),
    sa.Column('client_id', sqlmodel.sql.sqltypes.AutoString(length=512), nullable=False),
    sa.Column('client_secret_encrypted', sa.Text(), nullable=True),
    sa.Column('scopes', sa.Text(), server_default='', nullable=False),
    sa.Column('token_endpoint_auth_method', sqlmodel.sql.sqltypes.AutoString(length=32), server_default='client_secret_basic', nullable=False),
    sa.Column('agent_params', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('use_pkce', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('enabled', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('created_by_id', sa.Uuid(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['created_by_id'], ['user.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name')
    )

    op.add_column('credential', sa.Column('oauth_app_id', sa.Uuid(), nullable=True))
    op.create_index('ix_credential_oauth_app_id', 'credential', ['oauth_app_id'], unique=False)
    op.create_foreign_key('fk_credential_oauth_app_id', 'credential', 'oauth_app', ['oauth_app_id'], ['id'], ondelete='RESTRICT')

    op.add_column('credential_oauth_state', sa.Column('code_verifier_encrypted', sa.Text(), nullable=True))
    op.add_column('credential_oauth_state', sa.Column('oauth_app_id', sa.Uuid(), nullable=True))
    op.create_foreign_key('credential_oauth_state_oauth_app_id_fkey', 'credential_oauth_state', 'oauth_app', ['oauth_app_id'], ['id'], ondelete='CASCADE')


def downgrade():
    op.drop_constraint('credential_oauth_state_oauth_app_id_fkey', 'credential_oauth_state', type_='foreignkey')
    op.drop_column('credential_oauth_state', 'oauth_app_id')
    op.drop_column('credential_oauth_state', 'code_verifier_encrypted')
    op.drop_constraint('fk_credential_oauth_app_id', 'credential', type_='foreignkey')
    op.drop_index('ix_credential_oauth_app_id', table_name='credential')
    op.drop_column('credential', 'oauth_app_id')
    op.drop_table('oauth_app')
    # The OAUTH2_APP credentialtype value is left in place: PostgreSQL cannot
    # drop an enum value (house rule, as in d8a2f6c4e1b7).
