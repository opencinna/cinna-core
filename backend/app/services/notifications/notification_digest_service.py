"""Digest-mode notifications: the ``pending_notification`` outbox and its sweep.

``enqueue`` writes one outbox row per (recipient, type, subject) and never
raises. ``run_sweep`` is synchronous and runs on the scheduler thread under a
leader lock (``notification_digest_scheduler``). For every user whose OLDEST
open row is at least ``NOTIFICATION_DIGEST_MIN_AGE_MINUTES`` old it sends one
combined email holding every open row, one section per digest topic.

Invariants:

* ``sent_at`` is written only after the SMTP server accepted the email.
* ``attempts`` is incremented and committed BEFORE render/send, so a crash in
  either still counts toward ``NOTIFICATION_DIGEST_MAX_ATTEMPTS`` and a bad row
  cannot become a poison pill.
* Delivery is at-least-once: a crash between SMTP and the ``sent_at`` commit
  resends the digest on the next sweep.
* The in-memory throttle of ``SystemNotificationService.notify`` is not used.
* Preferences are read here only, at send time (enqueue never checks them).
"""

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, or_, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session as DBSession
from sqlmodel import select

from app.core.config import settings
from app.models.notifications.pending_notification import PendingNotification
from app.models.users.user import User
from app.services.notifications.notification_catalog import (
    NOTIFICATION_CATALOG,
    DeliveryMode,
    DigestSection,
    DigestTopic,
    NotificationType,
)
from app.services.notifications.notification_setting_service import (
    NotificationSettingService,
)
from app.utils import render_email_template, send_email

logger = logging.getLogger(__name__)

DIGEST_TEMPLATE = "notification_digest.html"

# Drop reason codes, stored in ``pending_notification.drop_reason``.
DROP_EMAILS_DISABLED = "emails_disabled"
DROP_USER_INACTIVE = "user_inactive"
DROP_EMAIL_UNCONFIRMED = "email_unconfirmed"
DROP_PREFERENCE_OFF = "preference_off"
DROP_UNKNOWN_TYPE = "unknown_type"
DROP_NOT_RELEVANT = "not_relevant"
DROP_MAX_ATTEMPTS = "max_attempts"


@dataclass
class DigestSweepResult:
    users_emailed: int = 0
    rows_sent: int = 0
    rows_dropped: dict[str, int] = field(default_factory=dict)
    # Rows whose send attempt failed; they stay open for the next sweep.
    rows_failed: int = 0
    rows_purged: int = 0


class NotificationDigestService:
    # ── Enqueue ──────────────────────────────────────────────────────

    @staticmethod
    def enqueue(
        db: DBSession,
        *,
        user_id: UUID,
        notification_type: NotificationType,
        subject_id: UUID | None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Queue one digest row for ``user_id``. Never raises.

        A duplicate (same user, type and subject) is absorbed by the unique
        constraint. On any failure the session is rolled back, which discards
        only the pending row: the caller's own work must already be committed.
        """
        try:
            meta = NOTIFICATION_CATALOG.get(notification_type)
            if meta is None or meta.delivery is not DeliveryMode.DIGEST:
                logger.warning(
                    f"enqueue() refused {notification_type!r}: not a digest-mode "
                    "notification type"
                )
                return
            db.add(
                PendingNotification(
                    user_id=user_id,
                    notification_type=notification_type.value,
                    subject_id=subject_id,
                    payload=payload or {},
                )
            )
            db.commit()
        except IntegrityError as e:
            db.rollback()
            if "uq_pending_notification_subject" in str(e.orig):
                logger.warning(
                    f"Digest row for {notification_type!r} subject {subject_id} "
                    f"(user {user_id}) already queued; skipping"
                )
            else:
                logger.warning(
                    f"Failed to enqueue {notification_type!r} digest row for user "
                    f"{user_id} (integrity error): {e.orig}"
                )
        except Exception as e:
            db.rollback()
            logger.warning(
                f"Failed to enqueue {notification_type!r} digest row for user "
                f"{user_id}: {e}",
                exc_info=True,
            )

    # ── Sweep ────────────────────────────────────────────────────────

    @staticmethod
    def run_sweep(db: DBSession, *, now: datetime | None = None) -> DigestSweepResult:
        """Send every due user's digest, then purge old sent/dropped rows."""
        now = now or datetime.now(UTC)
        if now.tzinfo is None:
            # A naive ``now`` is taken as UTC; the outbox columns are TIMESTAMPTZ.
            now = now.replace(tzinfo=UTC)
        result = DigestSweepResult()
        drops: Counter[str] = Counter()

        for user_id in NotificationDigestService._due_user_ids(db, now):
            try:
                NotificationDigestService._process_user(db, user_id, now, result, drops)
            except Exception as e:
                db.rollback()
                logger.error(
                    f"Notification digest failed for user {user_id}: {e}",
                    exc_info=True,
                )

        result.rows_purged = NotificationDigestService._purge(db, now)
        result.rows_dropped = dict(drops)
        logger.info(
            f"Notification digest sweep: users_emailed={result.users_emailed} "
            f"rows_sent={result.rows_sent} rows_failed={result.rows_failed} "
            f"rows_dropped={result.rows_dropped} rows_purged={result.rows_purged}"
        )
        return result

    @staticmethod
    def _due_user_ids(db: DBSession, now: datetime) -> list[UUID]:
        cutoff = now - timedelta(minutes=settings.NOTIFICATION_DIGEST_MIN_AGE_MINUTES)
        oldest = func.min(PendingNotification.created_at)
        stmt = (
            select(PendingNotification.user_id)
            .where(
                PendingNotification.sent_at.is_(None),  # type: ignore[union-attr]
                PendingNotification.dropped_at.is_(None),  # type: ignore[union-attr]
            )
            .group_by(PendingNotification.user_id)
            .having(oldest <= cutoff)
            .order_by(oldest)
            .limit(settings.NOTIFICATION_DIGEST_USER_BATCH_LIMIT)
        )
        return list(db.exec(stmt).all())

    @staticmethod
    def _open_rows(db: DBSession, user_id: UUID) -> list[PendingNotification]:
        stmt = (
            select(PendingNotification)
            .where(
                PendingNotification.user_id == user_id,
                PendingNotification.sent_at.is_(None),  # type: ignore[union-attr]
                PendingNotification.dropped_at.is_(None),  # type: ignore[union-attr]
            )
            .order_by(PendingNotification.created_at)  # type: ignore[arg-type]
        )
        return list(db.exec(stmt).all())

    @staticmethod
    def _drop(
        db: DBSession,
        rows: list[PendingNotification],
        reason: str,
        now: datetime,
        drops: Counter[str],
    ) -> None:
        for row in rows:
            row.dropped_at = now
            row.drop_reason = reason
            db.add(row)
        if rows:
            drops[reason] += len(rows)

    @staticmethod
    def _recipient_check(db: DBSession, user_id: UUID) -> tuple[str | None, str | None]:
        """Platform and recipient checks: ``(drop_reason, recipient_email)``.

        A drop reason drops every row of the user; otherwise the email is the
        address to send to (captured now, before any commit expires the user).
        """
        from app.services.notifications.notification_service import (
            SystemNotificationService,
        )
        from app.services.users.email_confirmation_service import (
            EmailConfirmationService,
        )

        if not settings.emails_enabled:
            SystemNotificationService.log_emails_disabled_once()
            return DROP_EMAILS_DISABLED, None
        user = db.get(User, user_id)
        if not user or not user.is_active or not user.email:
            return DROP_USER_INACTIVE, None
        if not EmailConfirmationService.is_outbound_email_allowed(user):
            return DROP_EMAIL_UNCONFIRMED, None
        return None, user.email

    @staticmethod
    def _select_by_topic(
        db: DBSession,
        user_id: UUID,
        rows: list[PendingNotification],
        now: datetime,
        drops: Counter[str],
    ) -> list[tuple[DigestTopic, list[PendingNotification]]]:
        """Group rows by type, drop what must not go out, return what is kept."""
        by_type: dict[str, list[PendingNotification]] = defaultdict(list)
        for row in rows:
            by_type[row.notification_type].append(row)

        kept: list[tuple[DigestTopic, list[PendingNotification]]] = []
        for type_key, type_rows in by_type.items():
            try:
                notification_type = NotificationType(type_key)
            except ValueError:
                notification_type = None
            meta = (
                NOTIFICATION_CATALOG.get(notification_type)
                if notification_type is not None
                else None
            )
            if (
                notification_type is None
                or meta is None
                or meta.delivery is not DeliveryMode.DIGEST
                or meta.digest is None
            ):
                NotificationDigestService._drop(
                    db, type_rows, DROP_UNKNOWN_TYPE, now, drops
                )
                continue
            if not NotificationSettingService.is_email_enabled(
                db, user_id, notification_type
            ):
                NotificationDigestService._drop(
                    db, type_rows, DROP_PREFERENCE_OFF, now, drops
                )
                continue
            relevant = meta.digest.filter_relevant(db, type_rows)
            relevant_ids = {row.id for row in relevant}
            NotificationDigestService._drop(
                db,
                [row for row in type_rows if row.id not in relevant_ids],
                DROP_NOT_RELEVANT,
                now,
                drops,
            )
            if relevant:
                kept.append((meta.digest, relevant))
        return kept

    @staticmethod
    def _process_user(
        db: DBSession,
        user_id: UUID,
        now: datetime,
        result: DigestSweepResult,
        drops: Counter[str],
    ) -> None:
        rows = NotificationDigestService._open_rows(db, user_id)

        max_attempts = settings.NOTIFICATION_DIGEST_MAX_ATTEMPTS
        exhausted = [row for row in rows if row.attempts >= max_attempts]
        NotificationDigestService._drop(db, exhausted, DROP_MAX_ATTEMPTS, now, drops)
        rows = [row for row in rows if row.attempts < max_attempts]

        reason, recipient = (
            NotificationDigestService._recipient_check(db, user_id)
            if rows
            else (None, None)
        )
        if reason is not None:
            NotificationDigestService._drop(db, rows, reason, now, drops)
            rows = []

        kept = (
            NotificationDigestService._select_by_topic(db, user_id, rows, now, drops)
            if rows
            else []
        )
        # Detached snapshots of the kept rows, taken before the commits below
        # expire the session's objects: the topic hooks read them without a
        # per-row reload, and the writes below are set-based by id.
        kept = [
            (topic, [NotificationDigestService._snapshot(row) for row in topic_rows])
            for topic, topic_rows in kept
        ]
        db.commit()
        if not kept:
            return

        kept_ids = [row.id for _, topic_rows in kept for row in topic_rows]
        db.execute(
            update(PendingNotification)
            .where(PendingNotification.id.in_(kept_ids))  # type: ignore[attr-defined]
            .values(attempts=PendingNotification.attempts + 1)
        )
        db.commit()

        try:
            sections: list[tuple[DigestTopic, DigestSection]] = []
            for topic, topic_rows in sorted(
                kept, key=lambda pair: pair[0].section_order
            ):
                section = topic.render_section(db, topic_rows)
                if section.item_count > 0:
                    sections.append((topic, section))
            if not sections:
                # Everything vanished between the relevance filter and render.
                NotificationDigestService._stamp(
                    db, kept_ids, now=now, drop_reason=DROP_NOT_RELEVANT
                )
                drops[DROP_NOT_RELEVANT] += len(kept_ids)
                return

            if len(sections) == 1:
                topic, section = sections[0]
                subject = topic.subject(section.item_count)
            else:
                total = sum(section.item_count for _, section in sections)
                subject = f"{settings.PROJECT_NAME} — Your digest: {total} updates"
            html = render_email_template(
                template_name=DIGEST_TEMPLATE,
                context={
                    "project_name": settings.PROJECT_NAME,
                    "sections": [section for _, section in sections],
                    "settings_link": f"{settings.FRONTEND_HOST}/settings",
                },
            )
        except Exception as e:
            db.rollback()
            logger.error(
                f"Notification digest render failed for user {user_id}; "
                f"{len(kept_ids)} row(s) stay queued for retry: {e}",
                exc_info=True,
            )
            result.rows_failed += len(kept_ids)
            return

        try:
            response = send_email(
                email_to=recipient or "", subject=subject, html_content=html
            )
            sent = getattr(response, "success", False) is True
        except Exception as e:
            logger.warning(
                f"Notification digest SMTP send failed for user {user_id}: {e}",
                exc_info=True,
            )
            sent = False
        if not sent:
            logger.warning(
                f"Notification digest not accepted for user {user_id}; "
                f"{len(kept_ids)} row(s) stay queued for retry"
            )
            result.rows_failed += len(kept_ids)
            return

        NotificationDigestService._stamp(db, kept_ids, now=now)
        result.users_emailed += 1
        result.rows_sent += len(kept_ids)

    @staticmethod
    def _snapshot(row: PendingNotification) -> PendingNotification:
        """A detached copy of a loaded row; attribute access never hits the DB."""
        return PendingNotification(
            id=row.id,
            user_id=row.user_id,
            notification_type=row.notification_type,
            subject_id=row.subject_id,
            payload=dict(row.payload or {}),
            created_at=row.created_at,
            attempts=row.attempts,
        )

    @staticmethod
    def _stamp(
        db: DBSession,
        ids: list[UUID],
        *,
        now: datetime,
        drop_reason: str | None = None,
    ) -> None:
        """Mark rows sent (no reason) or dropped (with a reason), by id, and commit."""
        values: dict[str, Any] = (
            {"dropped_at": now, "drop_reason": drop_reason}
            if drop_reason
            else {"sent_at": now}
        )
        db.execute(
            update(PendingNotification)
            .where(PendingNotification.id.in_(ids))  # type: ignore[attr-defined]
            .values(**values)
        )
        db.commit()

    @staticmethod
    def _purge(db: DBSession, now: datetime) -> int:
        cutoff = now - timedelta(days=settings.NOTIFICATION_DIGEST_RETENTION_DAYS)
        try:
            res = db.execute(
                delete(PendingNotification).where(
                    or_(
                        PendingNotification.sent_at < cutoff,  # type: ignore[operator]
                        PendingNotification.dropped_at < cutoff,  # type: ignore[operator]
                    )
                )
            )
            db.commit()
            return int(res.rowcount or 0)
        except Exception as e:
            db.rollback()
            logger.error(f"Notification digest purge failed: {e}", exc_info=True)
            return 0
