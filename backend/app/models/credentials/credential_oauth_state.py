"""Pending OAuth authorization states for credentials (table only).

One row per started authorization (web, Desktop or Mobile). The raw state never
touches the database: ``state_hash`` is ``sha256(state).hexdigest()``. A row is
consumed (deleted) exactly once by the callback; expired rows are purged
opportunistically when a new flow starts. Never exposed through the API.
"""

import uuid
from datetime import UTC, datetime
from typing import Literal

import sqlalchemy as sa
from sqlmodel import Field, SQLModel

CredentialOAuthOrigin = Literal["web", "desktop", "mobile"]


class CredentialOAuthState(SQLModel, table=True):
    __tablename__ = "credential_oauth_state"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    state_hash: str = Field(max_length=64, unique=True, index=True)
    credential_id: uuid.UUID = Field(
        foreign_key="credential.id", nullable=False, ondelete="CASCADE", index=True
    )
    user_id: uuid.UUID = Field(
        foreign_key="user.id", nullable=False, ondelete="CASCADE"
    )
    # "web" | "desktop" | "mobile" (CredentialOAuthOrigin); plain string, no PG enum.
    origin: str = Field(max_length=16)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_type=sa.DateTime(timezone=True),
        sa_column_kwargs={"server_default": sa.func.now()},
    )
    expires_at: datetime = Field(sa_type=sa.DateTime(timezone=True), index=True)
    # PKCE code verifier (oauth2_app with use_pkce), Fernet-encrypted with
    # app.core.security.encrypt_field. NULL for Google flows.
    code_verifier_encrypted: str | None = Field(default=None, sa_type=sa.Text)
    # The OAuth Application the flow was started against (oauth2_app only). The
    # callback rejects the state when the credential's app changed since.
    oauth_app_id: uuid.UUID | None = Field(
        default=None, foreign_key="oauth_app.id", ondelete="CASCADE"
    )
