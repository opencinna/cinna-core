"""UserMessageSend: the send ledger, behind idempotency and the send limit.

Separate from the message, and with no FK to it, because neither may change
when the message is purged: otherwise deleting a message would refund a send,
and a retry would reveal whether the recipient deleted it.
"""
import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, Index, UniqueConstraint
from sqlmodel import Field, SQLModel

from app.models.messages.user_message import CLIENT_REF_MAX_LENGTH


def _utc_now() -> datetime:
    return datetime.now(UTC)


class UserMessageSend(SQLModel, table=True):
    __tablename__ = "user_message_send"
    __table_args__ = (
        UniqueConstraint("sender_id", "client_ref", name="uq_user_message_send_ref"),
        Index("ix_user_message_send_sender_created", "sender_id", "created_at"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    sender_id: uuid.UUID = Field(
        foreign_key="user.id", nullable=False, ondelete="CASCADE"
    )
    client_ref: str = Field(max_length=CLIENT_REF_MAX_LENGTH)
    content_hash: str = Field(max_length=64)
    message_id: uuid.UUID = Field(nullable=False)
    created_at: datetime = Field(
        default_factory=_utc_now, sa_type=DateTime(timezone=True), nullable=False
    )
