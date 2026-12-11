"""run gate: who is running an agent

Adds ``message.acting_user_id`` (the authenticated user behind a user message,
NULL = not proven; no FK and no index) and ``agent.outsider_ran_at`` (somebody
other than the owner has used the agent; NULL = not since the owner last allowed
it).

Backfill: every agent that shows any sign of other people's use is recorded as
used, so it starts closed and its owner allows it again once. Signs: a session of
another user or one that came through a share, token, connector, identity or
channel; a share, token, connector or webhook that exists now; the agent REST API
being on. Nothing is removed.

Downgrade drops both columns.

Revision ID: a5c1e07b94d3
Revises: b3e8d41c7a92
Create Date: 2026-12-11 00:00:00.000000

"""
import sqlalchemy as sa
from alembic import op

revision = "a5c1e07b94d3"
down_revision = "b3e8d41c7a92"
branch_labels = None
depends_on = None

_BACKFILL = r"""
UPDATE agent AS a
SET outsider_ran_at = now()
WHERE a.agent_api_enabled
   OR EXISTS (
        SELECT 1 FROM session s
        WHERE s.agent_id = a.id
          AND (
                s.user_id <> a.owner_id
             OR s.guest_share_id IS NOT NULL
             OR s.webapp_share_id IS NOT NULL
             OR s.access_token_id IS NOT NULL
             OR s.mcp_connector_id IS NOT NULL
             OR s.identity_caller_id IS NOT NULL
             OR s.caller_id IS NOT NULL
             OR s.integration_type IN
                ('a2a', 'app_mcp', 'identity_mcp', 'mcp', 'acp', 'webhook', 'email')
             OR s.integration_type LIKE 'channel\_%'
          )
   )
   OR EXISTS (SELECT 1 FROM agent_guest_share x WHERE x.agent_id = a.id)
   OR EXISTS (SELECT 1 FROM agent_webapp_share x WHERE x.agent_id = a.id)
   OR EXISTS (SELECT 1 FROM agent_access_tokens x WHERE x.agent_id = a.id)
   OR EXISTS (SELECT 1 FROM mcp_connector x WHERE x.agent_id = a.id)
   OR EXISTS (SELECT 1 FROM agent_webhook x WHERE x.agent_id = a.id)
   OR EXISTS (
        SELECT 1
        FROM task_trigger t
        JOIN input_task i ON i.id = t.task_id
        WHERE i.selected_agent_id = a.id AND t.type = 'webhook'
   )
"""


def upgrade() -> None:
    op.add_column("message", sa.Column("acting_user_id", sa.Uuid(), nullable=True))
    op.add_column(
        "agent", sa.Column("outsider_ran_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.execute(_BACKFILL)


def downgrade() -> None:
    op.drop_column("agent", "outsider_ran_at")
    op.drop_column("message", "acting_user_id")
