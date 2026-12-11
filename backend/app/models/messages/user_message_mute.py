"""UserMessageMute: whose messages a user wants archived silently on arrival."""
import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime
from sqlmodel import Field, SQLModel

from app.models.messages.user_message import UserMessageParticipant


def _utc_now() -> datetime:
    return datetime.now(UTC)


class UserMessageMute(SQLModel, table=True):
    __tablename__ = "user_message_mute"

    user_id: uuid.UUID = Field(
        foreign_key="user.id", primary_key=True, ondelete="CASCADE"
    )
    muted_user_id: uuid.UUID = Field(
        foreign_key="user.id", primary_key=True, ondelete="CASCADE"
    )
    created_at: datetime = Field(
        default_factory=_utc_now, sa_type=DateTime(timezone=True), nullable=False
    )


class UserMessageMutePublic(SQLModel):
    user: UserMessageParticipant
    created_at: datetime


class UserMessageMutesPublic(SQLModel):
    data: list[UserMessageMutePublic]
    count: int
