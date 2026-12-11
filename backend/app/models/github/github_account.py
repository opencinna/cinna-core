"""A user's GitHub sign-in, the sign-in in progress, and their API projections.

No ``Public`` shape carries a token or a device code. Secret columns are left
out of reprs.
"""
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

GitHubDeviceState = Literal["pending", "connected", "denied", "expired", "failed"]
GitHubConnectionState = Literal["signed_out", "connected", "reconnect"]
GitHubOwnerType = Literal["User", "Organization"]
GitHubRepositorySelection = Literal["all", "selected"]


def _now() -> datetime:
    return datetime.now(UTC)


class GitHubAccount(SQLModel, table=True):
    """One signed-in GitHub account per user. Signing out deletes the row."""

    __tablename__ = "github_account"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    user_id: uuid.UUID = Field(foreign_key="user.id", ondelete="CASCADE", unique=True)
    github_user_id: int = Field(sa_type=sa.BigInteger)
    login: str
    name: str
    # "connected" | "reconnect" (GitHub no longer accepts the refresh token).
    state: str = Field(max_length=16)
    # Both encrypted with ``encrypt_field``; NULL once the sign-in has died.
    access_token: str | None = Field(default=None, sa_type=sa.Text, repr=False)
    refresh_token: str | None = Field(default=None, sa_type=sa.Text, repr=False)
    # NULL: GitHub named no expiry.
    access_expires_at: datetime | None = Field(
        default=None, sa_type=sa.DateTime(timezone=True)
    )
    refresh_expires_at: datetime | None = Field(
        default=None, sa_type=sa.DateTime(timezone=True)
    )
    # +1 on every sign-in: fences writes of work begun under an earlier one.
    generation: int = Field(default=1)
    # Who is refreshing the token pair now, and until when that claim holds.
    refresh_claim: uuid.UUID | None = Field(default=None)
    refresh_claimed_until: datetime | None = Field(
        default=None, sa_type=sa.DateTime(timezone=True)
    )
    # ``{"installations": [...], "visibility": {...}}``, written and read only by
    # ``app.services.github.coverage_service``. NULL: never read.
    coverage: dict[str, Any] | None = Field(
        default=None, sa_column=sa.Column(JSONB(none_as_null=True), nullable=True)
    )
    coverage_checked_at: datetime | None = Field(
        default=None, sa_type=sa.DateTime(timezone=True)
    )
    created_at: datetime = Field(
        default_factory=_now, sa_type=sa.DateTime(timezone=True)
    )
    updated_at: datetime = Field(
        default_factory=_now, sa_type=sa.DateTime(timezone=True)
    )


class GitHubDeviceFlow(SQLModel, table=True):
    """A sign-in in progress: at most one per user, replaced by the next start."""

    __tablename__ = "github_device_flow"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    user_id: uuid.UUID = Field(foreign_key="user.id", ondelete="CASCADE", unique=True)
    # Encrypted; NULL once the flow has ended.
    device_code: str | None = Field(default=None, sa_type=sa.Text, repr=False)
    user_code: str = Field(repr=False)
    verification_uri: str
    interval_s: int
    # Also the poll claim: while one caller asks GitHub, this lies in the future.
    next_poll_at: datetime = Field(sa_type=sa.DateTime(timezone=True))
    expires_at: datetime = Field(sa_type=sa.DateTime(timezone=True))
    # ``GitHubDeviceState``
    state: str = Field(max_length=16)
    created_at: datetime = Field(
        default_factory=_now, sa_type=sa.DateTime(timezone=True)
    )


class GitHubDeviceFlowPublic(SQLModel):
    flow_id: uuid.UUID
    user_code: str = Field(repr=False)
    verification_uri: str
    expires_at: datetime
    # Seconds between two polls of ``GET /github/device/{flow_id}``.
    interval: int


class GitHubDeviceStatePublic(SQLModel):
    state: GitHubDeviceState


class GitHubInstallationPublic(SQLModel):
    """An owner the OpenCinna app is installed on."""

    owner: str
    owner_type: GitHubOwnerType
    repository_selection: GitHubRepositorySelection
    manage_url: str


class GitHubStatusPublic(SQLModel):
    # False: GitHub is off on this server, and everything else is empty.
    enabled: bool
    state: GitHubConnectionState
    login: str | None = None
    installations: list[GitHubInstallationPublic] = []
    install_url: str | None = None
    coverage_checked_at: datetime | None = None
    # The caller's sign-in in progress, so a reload can resume it.
    device: GitHubDeviceFlowPublic | None = None


class GitHubRepositoryPublic(SQLModel):
    url: str
    owner: str
    name: str
    private: bool


class GitHubRepositoriesPublic(SQLModel):
    data: list[GitHubRepositoryPublic]
    next_cursor: str | None = None
    # More repositories exist than were searched.
    truncated: bool = False
    install_url: str


class AgentGitHubTokenRequest(SQLModel):
    """What a ``gh`` or ``git`` command in an agent environment asks for."""

    # "owner/name"; None when the command names no repository.
    repo: str | None = None
    op: Literal["read", "write"]


class AgentGitHubTokenResponse(SQLModel):
    token: str = Field(repr=False)
    login: str
    name: str
    # GitHub's noreply address, for commits.
    email: str
    # Unix seconds; None: GitHub named no expiry.
    expires_at: int | None = None
