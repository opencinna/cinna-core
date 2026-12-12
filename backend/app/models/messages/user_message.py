"""Messages one person sends another ("user messages"), with text and files.

Not session messages: those are :class:`~app.models.sessions.session.SessionMessage`.

- :class:`UserMessage` is the shared content, immutable after insert except for
  the participants, which the database nulls when an account is deleted.
- :class:`UserMessageSide` is one participant's copy: everything one side does
  (read, handle, archive) lives only there, so the other side can never see it.
  Holding a side row *is* having access; deleting a message deletes the
  caller's side row, and a message with no side rows is purged.

No ``Relationship`` to ``User``: account deletion is a bare ``session.delete``
that relies on database-level ``ON DELETE``.
"""
import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, StringConstraints
from sqlalchemy import BigInteger, Column, DateTime, Index, Text, text
from sqlmodel import Field, SQLModel

from app.core.config import settings
from app.models.files.file_upload import FileUploadPublic

TITLE_MAX_LENGTH = 200
SUMMARY_MAX_LENGTH = 500
CLIENT_REF_MAX_LENGTH = 100


def _utc_now() -> datetime:
    return datetime.now(UTC)


class UserMessageRole:
    SENDER = "sender"
    RECIPIENT = "recipient"


class UserMessage(SQLModel, table=True):
    __tablename__ = "user_message"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    # A root message's own id; a reply copies its parent's. No FK: the thread
    # outlives its root.
    thread_id: uuid.UUID = Field(nullable=False, index=True)
    # No FK and never nulled: a null appearing after a purge would tell one
    # side that the other one deleted their copy too.
    reply_to: uuid.UUID | None = Field(default=None, nullable=True)
    sender_id: uuid.UUID | None = Field(
        default=None,
        foreign_key="user.id",
        nullable=True,
        ondelete="SET NULL",
        index=True,
    )
    recipient_id: uuid.UUID | None = Field(
        default=None,
        foreign_key="user.id",
        nullable=True,
        ondelete="SET NULL",
        index=True,
    )
    title: str = Field(max_length=TITLE_MAX_LENGTH)
    summary: str = Field(max_length=SUMMARY_MAX_LENGTH)
    body: str = Field(sa_column=Column(Text, nullable=False))
    created_at: datetime = Field(
        default_factory=_utc_now, sa_type=DateTime(timezone=True), nullable=False
    )


class UserMessageFile(SQLModel, table=True):
    """One attached file; its bytes are at ``<message_id>/<path>`` on disk."""

    __tablename__ = "user_message_file"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    message_id: uuid.UUID = Field(
        foreign_key="user_message.id", nullable=False, ondelete="CASCADE", index=True
    )
    # Normalised relative path; the API's ``name``.
    path: str = Field(max_length=1024)
    size: int = Field(sa_type=BigInteger, nullable=False)
    mime_type: str = Field(max_length=255)
    sha256: str = Field(max_length=64)


class UserMessageSide(SQLModel, table=True):
    """One participant's copy of a message."""

    __tablename__ = "user_message_side"
    __table_args__ = (
        Index("ix_user_message_side_cursor", "user_id", "updated_at", "message_id"),
        Index(
            "ix_user_message_side_waiting",
            "user_id",
            postgresql_where=text(
                "role = 'recipient' AND handled_at IS NULL AND archived_at IS NULL"
            ),
        ),
    )

    message_id: uuid.UUID = Field(
        foreign_key="user_message.id", primary_key=True, ondelete="CASCADE"
    )
    user_id: uuid.UUID = Field(
        foreign_key="user.id", primary_key=True, ondelete="CASCADE"
    )
    role: str = Field(max_length=16)
    # The API's ``updated_at`` for this user. Written only under the user's
    # lock (``user_message_locks``), so the list cursor never skips a row.
    updated_at: datetime = Field(sa_type=DateTime(timezone=True), nullable=False)
    read_at: datetime | None = Field(
        default=None, sa_type=DateTime(timezone=True), nullable=True
    )
    handled_at: datetime | None = Field(
        default=None, sa_type=DateTime(timezone=True), nullable=True
    )
    archived_at: datetime | None = Field(
        default=None, sa_type=DateTime(timezone=True), nullable=True
    )
    # The chat whose agent drafted this message (sender's row only). Never on
    # the recipient's row: the recipient must not learn the sender's session.
    origin_session_id: uuid.UUID | None = Field(
        default=None, foreign_key="session.id", nullable=True, ondelete="SET NULL"
    )


# ── API schemas ─────────────────────────────────────────────────────


UserMessageBox = Literal["inbox", "sent", "archived"]


class UserMessageParticipant(SQLModel):
    id: uuid.UUID
    # Full name, or the email when there is none.
    name: str
    email: str


class UserMessageFilePublic(SQLModel):
    id: uuid.UUID
    name: str
    size: int
    mime_type: str


class UserMessageListItem(SQLModel):
    """A message as its caller sees it, without the body."""

    id: uuid.UUID
    thread_id: uuid.UUID
    reply_to: uuid.UUID | None = None
    # Null once that account is deleted.
    sender: UserMessageParticipant | None = None
    recipient: UserMessageParticipant | None = None
    title: str
    summary: str
    files: list[UserMessageFilePublic] = []
    created_at: datetime
    updated_at: datetime
    # Always null for the sender (no read receipts).
    read_at: datetime | None = None
    handled_at: datetime | None = None
    archived: bool = False
    # The caller's own chat that drafted this message (sender only; null once
    # that chat is deleted). The recipient never sees it.
    origin_session_id: uuid.UUID | None = None
    # For a reply the caller received: the caller's chat that drafted the
    # message it answers, read from the caller's own side row.
    reply_to_origin_session_id: uuid.UUID | None = None


class UserMessagePublic(UserMessageListItem):
    body: str


class UserMessagesPublic(SQLModel):
    data: list[UserMessageListItem]
    count: int
    # Inbox messages not handled yet, the same for every box.
    waiting_count: int
    # The caller's drafts waiting for approval ("To approve"), past expiry excluded.
    drafts_pending_count: int = 0


class UserMessageThreadPublic(SQLModel):
    data: list[UserMessagePublic]
    count: int


class UserMessageUpdate(SQLModel):
    """The caller's side only. ``read`` and ``handled`` cannot be taken back."""

    read: Literal[True] | None = None
    handled: Literal[True] | None = None
    archived: bool | None = None


# ── Send payload (the ``payload`` form field, JSON) ─────────────────


def _no_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("must not contain NUL characters")
    return value


def _one_line(value: object) -> object:
    # A NUL is left in place for ``_no_nul`` to refuse.
    return " ".join(value.split()) if isinstance(value, str) else value


def _within_body_limit(value: str) -> str:
    limit = settings.USER_MESSAGE_MAX_BODY_BYTES
    if len(value.encode()) > limit:
        raise ValueError(f"must be at most {limit} bytes")
    return value


MessageTitle = Annotated[
    str,
    BeforeValidator(_one_line),
    StringConstraints(min_length=1, max_length=TITLE_MAX_LENGTH),
    AfterValidator(_no_nul),
]
MessageSummary = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=SUMMARY_MAX_LENGTH
    ),
    AfterValidator(_no_nul),
]
MessageBody = Annotated[
    str, AfterValidator(_within_body_limit), AfterValidator(_no_nul)
]
ClientRef = Annotated[
    str,
    StringConstraints(min_length=1, max_length=CLIENT_REF_MAX_LENGTH),
    AfterValidator(_no_nul),
]


class UserMessageContent(BaseModel):
    """What a message says; shared by a send and a draft."""

    title: MessageTitle
    summary: MessageSummary
    body: MessageBody


class UserMessageCreate(UserMessageContent):
    client_ref: ClientRef
    recipient_id: uuid.UUID
    reply_to: uuid.UUID | None = None


# ── Open with agent, make a task ────────────────────────────────────


class UserMessageOpen(SQLModel):
    """Open a received message in a chat with one of the caller's agents."""

    agent_id: uuid.UUID
    # One of the caller's own conversation chats with that agent; a new chat
    # when absent.
    session_id: uuid.UUID | None = None


class UserMessageOpened(SQLModel):
    """The chat is prepared; nothing was sent. The client fills its composer."""

    session_id: uuid.UUID
    created: bool
    prefill: str
    # ``message.md`` first, then the message's files.
    files: list[FileUploadPublic]


class UserMessageMakeTask(SQLModel):
    """Make a Backlog task for one of the caller's agents from a received message."""

    agent_id: uuid.UUID
