"""PendingNotification — the outbox row behind digest-mode notifications.

A digest-mode notification type (``DeliveryMode.DIGEST`` in the catalog) is not
emailed when it happens. ``SystemNotificationService.enqueue`` writes one row
per (recipient, type, subject) here, and the notification digest sweep later
sends one combined email per user and stamps ``sent_at``, or stamps
``dropped_at`` + ``drop_reason`` when a check fails. Sent and dropped rows are
purged after ``NOTIFICATION_DIGEST_RETENTION_DAYS``.

Table only: no route exposes it, so there are no API schemas.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, Index, Integer, UniqueConstraint, text
from sqlmodel import Column, Field, SQLModel


class PendingNotification(SQLModel, table=True):
    __tablename__ = "pending_notification"
    __table_args__ = (
        # Makes enqueue idempotent per subject. NULL subject ids never collide,
        # which suits future subject-less topics.
        UniqueConstraint(
            "user_id",
            "notification_type",
            "subject_id",
            name="uq_pending_notification_subject",
        ),
        # Serves the due-user query and the per-user load of open rows.
        Index(
            "ix_pending_notification_open",
            "user_id",
            "created_at",
            postgresql_where=text("sent_at IS NULL AND dropped_at IS NULL"),
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    # The recipient.
    user_id: uuid.UUID = Field(foreign_key="user.id", ondelete="CASCADE")
    # Catalog key, stored as a plain string (same rationale as
    # ``user_notification_setting``): a type removed by a rollback is dropped
    # ``unknown_type`` by the sweep instead of failing to load.
    notification_type: str = Field(max_length=64)
    # The topic's subject (e.g. an improvement request id). No FK on purpose:
    # the outbox is generic, and the topic's relevance filter drops rows whose
    # subject is gone.
    subject_id: uuid.UUID | None = Field(default=None)
    # Small, topic-owned routing data. Never user content or snapshots.
    payload: dict = Field(
        default_factory=dict,
        sa_column=Column(JSON, nullable=False, server_default=text("'{}'::json")),
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    # Incremented and committed before every send attempt.
    attempts: int = Field(
        default=0,
        sa_column=Column(Integer, nullable=False, server_default=text("0")),
    )
    # Set only after the SMTP server accepted the digest.
    sent_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    dropped_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    drop_reason: str | None = Field(default=None, max_length=32)
