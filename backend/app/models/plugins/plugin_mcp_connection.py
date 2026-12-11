"""A user's sign-in to an MCP server their plugins use (no API shape of its own)."""
import uuid
from datetime import UTC, datetime
from typing import Literal

import sqlalchemy as sa
from sqlmodel import Field, SQLModel

#: What asking the server without a sign-in said. ``unknown``: no usable answer.
PluginMcpProbe = Literal["unknown", "open", "oauth", "unsupported"]


def _now() -> datetime:
    return datetime.now(UTC)


class PluginMcpConnection(SQLModel, table=True):
    """One per user and server url: every agent of theirs uses the same sign-in.

    The sign-in itself is the ``mcp_provider`` credential. That credential never
    leaves its owner: see ``app.services.plugins.plugin_mcp_credentials``.
    """

    __tablename__ = "plugin_mcp_connection"
    __table_args__ = (
        sa.UniqueConstraint(
            "user_id", "url_hash", name="uq_plugin_mcp_connection_user_url"
        ),
        sa.Index("ix_plugin_mcp_connection_credential_id", "credential_id"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    user_id: uuid.UUID = Field(foreign_key="user.id", ondelete="CASCADE")
    # Exactly the url the plugin declares; another url is another sign-in.
    server_url: str = Field(sa_type=sa.Text)
    # sha256 of ``server_url``.
    url_hash: str = Field(max_length=64)
    # NULL: signed out. Deleting the credential signs out.
    credential_id: uuid.UUID | None = Field(
        default=None, foreign_key="credential.id", ondelete="SET NULL"
    )
    # Who is refreshing the token now, and until when that claim holds.
    refresh_claim: uuid.UUID | None = Field(default=None)
    refresh_claimed_until: datetime | None = Field(
        default=None, sa_type=sa.DateTime(timezone=True)
    )
    # ``PluginMcpProbe``; ``oauth`` stays.
    probe: str = Field(default="unknown", max_length=16)
    # When the server was last asked, or began to be: also the claim to ask it.
    probed_at: datetime | None = Field(
        default=None, sa_type=sa.DateTime(timezone=True)
    )
    # Why the last sign-in couldn't start, for the user to read.
    error: str | None = Field(default=None, sa_type=sa.Text)
    created_at: datetime = Field(
        default_factory=_now, sa_type=sa.DateTime(timezone=True)
    )
    updated_at: datetime = Field(
        default_factory=_now, sa_type=sa.DateTime(timezone=True)
    )
