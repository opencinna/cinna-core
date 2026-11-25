"""add expected_email to desktop_auth_request

Revision ID: 9986644467ab
Revises: c4e8a2f17b93
Create Date: 2026-11-25 13:23:49.503327

Stores the OIDC ``login_hint`` of a pending native consent request: when set,
only that account may approve. No backfill: rows live five minutes and NULL
(no hint) is the true value for every existing row.
"""
from alembic import op
import sqlalchemy as sa
import sqlmodel.sql.sqltypes

# revision identifiers, used by Alembic.
revision = '9986644467ab'
down_revision = 'c4e8a2f17b93'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'desktop_auth_request',
        sa.Column(
            'expected_email',
            sqlmodel.sql.sqltypes.AutoString(length=255),
            nullable=True,
        ),
    )


def downgrade():
    op.drop_column('desktop_auth_request', 'expected_email')
