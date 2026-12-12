"""Drafts: a message an agent (or the CLI) prepared, waiting for its owner's approval.

Nothing leaves before approval: only the owner's ``POST /messages/drafts/{id}/send``
turns a draft into a :class:`~app.models.messages.user_message.UserMessage`.
A draft is its owner's only; the recipient never sees it, its agent or its
session.

States: ``pending`` → ``sent`` | ``declined`` | ``expired``, all final. A
pending draft past ``expires_at`` reads as ``expired``.
"""
import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints
from pydantic import Field as PydanticField
from sqlalchemy import BigInteger, Column, DateTime, Index, Text, text
from sqlmodel import Field, SQLModel

from app.models.messages.user_message import (
    SUMMARY_MAX_LENGTH,
    TITLE_MAX_LENGTH,
    ClientRef,
    MessageBody,
    MessageSummary,
    MessageTitle,
    UserMessageContent,
    UserMessageFilePublic,
    UserMessageParticipant,
    UserMessagePublic,
    _no_nul,
)

TO_MAX_LENGTH = 320
SOURCE_LABEL_MAX_LENGTH = 200
MAX_AGENT_DRAFT_FILES = 20
CLI_SOURCE_LABEL = "Cinna CLI"


def _utc_now() -> datetime:
    return datetime.now(UTC)


class UserMessageDraftStatus:
    PENDING = "pending"
    SENT = "sent"
    DECLINED = "declined"
    EXPIRED = "expired"


class UserMessageDraftSource:
    AGENT = "agent"
    CLI = "cli"


class RecipientState:
    RESOLVED = "resolved"
    AMBIGUOUS = "ambiguous"
    UNKNOWN = "unknown"


class UserMessageDraft(SQLModel, table=True):
    __tablename__ = "user_message_draft"
    __table_args__ = (
        Index("ix_user_message_draft_owner_status", "owner_id", "status", "created_at"),
        Index(
            "ix_user_message_draft_pending_expiry",
            "expires_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    # The sender-to-be.
    owner_id: uuid.UUID = Field(
        foreign_key="user.id", nullable=False, ondelete="CASCADE", index=True
    )
    source: str = Field(max_length=16)
    # Null for an account-token CLI draft, or once the agent is deleted.
    agent_id: uuid.UUID | None = Field(
        default=None, foreign_key="agent.id", nullable=True, ondelete="SET NULL"
    )
    # The chat that drafted it; null for the CLI or once the chat is deleted.
    session_id: uuid.UUID | None = Field(
        default=None,
        foreign_key="session.id",
        nullable=True,
        ondelete="SET NULL",
        index=True,
    )
    # The agent row still streaming when the tool was called (A2A placement).
    agent_message_id: uuid.UUID | None = Field(
        default=None, foreign_key="message.id", nullable=True, ondelete="SET NULL"
    )
    # The agent's name at draft time, or "Cinna CLI".
    source_label: str = Field(max_length=SOURCE_LABEL_MAX_LENGTH)
    # The agent's ``to``, verbatim.
    to_text: str = Field(max_length=TO_MAX_LENGTH)
    recipient_id: uuid.UUID | None = Field(
        default=None, foreign_key="user.id", nullable=True, ondelete="SET NULL"
    )
    recipient_state: str = Field(max_length=16)
    # No FK, like ``UserMessage.reply_to``.
    reply_to: uuid.UUID | None = Field(default=None, nullable=True)
    title: str = Field(max_length=TITLE_MAX_LENGTH)
    # The title the agent or CLI gave (normalised), set once and never edited:
    # the key that ties a ``messages_send`` call to its draft.
    call_title: str = Field(max_length=TITLE_MAX_LENGTH)
    summary: str = Field(max_length=SUMMARY_MAX_LENGTH)
    body: str = Field(sa_column=Column(Text, nullable=False))
    status: str = Field(default=UserMessageDraftStatus.PENDING, max_length=16)
    # The owner changed text, recipient or files before sending.
    edited: bool = Field(
        default=False, nullable=False, sa_column_kwargs={"server_default": "false"}
    )
    # The message it became. No FK: the message may be purged.
    message_id: uuid.UUID | None = Field(default=None, nullable=True)
    # The ``[Cinna]`` notice posted into the chat. No FK.
    continuation_message_id: uuid.UUID | None = Field(default=None, nullable=True)
    created_at: datetime = Field(
        default_factory=_utc_now, sa_type=DateTime(timezone=True), nullable=False
    )
    updated_at: datetime = Field(
        default_factory=_utc_now, sa_type=DateTime(timezone=True), nullable=False
    )
    expires_at: datetime = Field(sa_type=DateTime(timezone=True), nullable=False)
    decided_at: datetime | None = Field(
        default=None, sa_type=DateTime(timezone=True), nullable=True
    )


class UserMessageDraftFile(SQLModel, table=True):
    """One file of a draft; its bytes are at ``.drafts/<draft_id>/<path>``."""

    __tablename__ = "user_message_draft_file"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    draft_id: uuid.UUID = Field(
        foreign_key="user_message_draft.id",
        nullable=False,
        ondelete="CASCADE",
        index=True,
    )
    path: str = Field(max_length=1024)
    size: int = Field(sa_type=BigInteger, nullable=False)
    mime_type: str = Field(max_length=255)
    sha256: str = Field(max_length=64)


# ── API schemas ─────────────────────────────────────────────────────


UserMessageDraftStatusFilter = Literal["pending", "all"]


class UserMessageDraftAgent(SQLModel):
    id: uuid.UUID
    name: str


class UserMessageDraftListItem(SQLModel):
    id: uuid.UUID
    # ``pending`` | ``sent`` | ``declined`` | ``expired`` (a pending draft
    # past ``expires_at`` reads as ``expired``).
    status: str
    # ``agent`` | ``cli``
    source: str
    # Null for an account CLI draft or a deleted agent.
    agent: UserMessageDraftAgent | None = None
    session_id: uuid.UUID | None = None
    source_label: str
    # What the agent asked for, verbatim.
    to: str
    recipient: UserMessageParticipant | None = None
    # ``resolved`` | ``ambiguous`` | ``unknown``
    recipient_state: str
    reply_to: uuid.UUID | None = None
    title: str
    # The title as the agent gave it; never changes when the owner edits ``title``.
    call_title: str
    summary: str
    files: list[UserMessageFilePublic] = []
    edited: bool
    message_id: uuid.UUID | None = None
    agent_message_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
    decided_at: datetime | None = None


class UserMessageDraftPublic(UserMessageDraftListItem):
    body: str
    # People matching ``to``, for the recipient picker (pending drafts only).
    candidates: list[UserMessageParticipant] = []


class UserMessageDraftsPublic(SQLModel):
    data: list[UserMessageDraftListItem]
    count: int


class UserMessageDraftUpdate(BaseModel):
    """The owner's edits; only while the draft is pending."""

    model_config = ConfigDict(extra="forbid")

    recipient_id: uuid.UUID | None = None
    title: MessageTitle | None = None
    summary: MessageSummary | None = None
    body: MessageBody | None = None
    remove_file_ids: list[uuid.UUID] = []


class UserMessageDraftSend(UserMessageDraftUpdate):
    """Send the draft, with last edits. ``client_ref`` as for ``POST /messages``."""

    client_ref: ClientRef


class UserMessageDraftSent(SQLModel):
    draft: UserMessageDraftPublic
    message: UserMessagePublic


# ── Creating a draft (agent and CLI) ────────────────────────────────


DraftTo = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=TO_MAX_LENGTH),
    AfterValidator(_no_nul),
]


class UserMessageDraftInput(UserMessageContent):
    """The CLI's ``payload`` form field (JSON)."""

    model_config = ConfigDict(extra="forbid")

    to: DraftTo


class AgentMessageDraftCreate(UserMessageDraftInput):
    """``POST /agent/messages/drafts``: files are workspace paths core pulls."""

    session_id: uuid.UUID
    files: list[str] = PydanticField(default=[], max_length=MAX_AGENT_DRAFT_FILES)
    reply_to: uuid.UUID | None = None


class UserMessageDraftCreated(SQLModel):
    status: Literal["pending"] = "pending"
    draft_id: uuid.UUID
    # The sentence the agent (or the CLI) reads.
    message: str


class UserMessageDraftState(SQLModel):
    """The CLI's status read: nothing but the outcome."""

    draft_id: uuid.UUID
    status: str
