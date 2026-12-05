"""plugin credential slots: OAuth app matching, link archive pin, sync start

Adds ``oauth_app.issuer`` and ``oauth_app.match_uris`` (backfilled from
``api_base_url``), ``agent_plugin_link.installed_archive_sha256`` (backfilled
from the plugin row when the link sits on the plugin's current commit) and
``agent_plugin_link.snapshot_credential_specs``, and
``llm_plugin_marketplace.sync_started_at``. The new ``syncing`` marketplace
status needs no DDL (the column is a plain string).

Revision ID: a7c3e91f5d20
Revises: 34f5d0a694f6
Create Date: 2026-12-05 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
import sqlmodel.sql.sqltypes
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = 'a7c3e91f5d20'
down_revision = '34f5d0a694f6'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('oauth_app', sa.Column('issuer', sa.Text(), nullable=True))
    op.add_column(
        'oauth_app',
        sa.Column(
            'match_uris',
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.execute(
        "UPDATE oauth_app SET match_uris = jsonb_build_array(api_base_url) "
        "WHERE api_base_url IS NOT NULL AND btrim(api_base_url) <> ''"
    )

    op.add_column(
        'agent_plugin_link',
        sa.Column(
            'installed_archive_sha256',
            sqlmodel.sql.sqltypes.AutoString(length=64),
            nullable=True,
        ),
    )
    op.add_column(
        'agent_plugin_link',
        sa.Column(
            'snapshot_credential_specs',
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.execute(
        "UPDATE agent_plugin_link AS link "
        "SET installed_archive_sha256 = p.archive_sha256 "
        "FROM llm_plugin_marketplace_plugin AS p "
        "WHERE link.plugin_id = p.id "
        "AND link.source = 'marketplace' "
        "AND link.installed_commit_hash = p.commit_hash "
        "AND p.archive_sha256 IS NOT NULL"
    )

    op.add_column(
        'llm_plugin_marketplace',
        sa.Column('sync_started_at', sa.DateTime(), nullable=True),
    )


def downgrade():
    op.drop_column('llm_plugin_marketplace', 'sync_started_at')
    op.drop_column('agent_plugin_link', 'snapshot_credential_specs')
    op.drop_column('agent_plugin_link', 'installed_archive_sha256')
    op.drop_column('oauth_app', 'match_uris')
    op.drop_column('oauth_app', 'issuer')
