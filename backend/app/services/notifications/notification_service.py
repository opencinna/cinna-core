"""Generic system-notification dispatch.

``SystemNotificationService.notify`` is the single entry point for every system
notification. It guards on platform email config + per-user preference + a
generic in-memory throttle, then renders the catalog template and offloads the
blocking SMTP send off the event loop. The whole body is failure-isolated: a
notification failure never propagates into the activity/event pipeline.
"""

import logging
import time
from collections import deque
from threading import Lock
from uuid import UUID

import anyio
from sqlmodel import Session as DBSession

from app.core.config import settings
from app.models.users.user import User
from app.services.notifications.notification_catalog import (
    NOTIFICATION_CATALOG,
    DeliveryMode,
    NotificationType,
)
from app.services.notifications.notification_setting_service import (
    NotificationSettingService,
)
from app.utils import (
    EmailData,
    create_task_with_error_logging,
    render_email_template,
    send_email,
)

logger = logging.getLogger(__name__)

# ── Throttle configuration (best-effort, in-memory, process-local) ──────────
# Dedup suppresses repeated notifications for the same (type, dedup-value)
# within DEDUP_TTL_SECONDS. The rate cap limits the notifications of one throttle
# bucket per user within RATE_WINDOW_SECONDS. State resets on restart (documented as
# acceptable — at worst one extra email shortly after a deploy).
DEDUP_TTL_SECONDS = 30 * 60  # 30 minutes
RATE_WINDOW_SECONDS = 15 * 60  # 15 minutes
MAX_PER_WINDOW = 5  # max notifications per user and bucket per window

# Maps a dedup key -> last-sent monotonic timestamp.
_dedup_seen: dict[tuple[str, str], float] = {}
# Maps (user id, throttle bucket) -> deque of recent send monotonic timestamps
# within the window.
_user_window: dict[tuple[UUID, str], deque[float]] = {}
_throttle_lock = Lock()

# Tracks whether the "emails disabled" warning has already been logged, to
# avoid log spam on every dispatch attempt.
_disabled_warned = False
_disabled_lock = Lock()

# Defensive cap on error text included in email bodies.
_MAX_ERROR_TEXT_CHARS = 500


class SystemNotificationService:
    @staticmethod
    async def notify(
        db_session: DBSession,
        *,
        user_id: UUID,
        notification_type: NotificationType,
        context: dict,
    ) -> None:
        """Dispatch a single system notification.

        Guards (in order): platform emails enabled, recipient active, preference
        enabled, throttle ok. Renders the catalog template and offloads the
        blocking SMTP send. Never raises.
        """
        send_coro = None
        try:
            prepared = SystemNotificationService.prepare(
                db_session,
                user_id=user_id,
                notification_type=notification_type,
                context=context,
            )
            if prepared is None:
                return
            recipient, email_data = prepared
            send_coro = SystemNotificationService._async_send(
                recipient, email_data
            )
            create_task_with_error_logging(
                send_coro,
                task_name=f"notification_{notification_type.value}",
            )
            # Handed off: the scheduler owns it now, so a later failure must
            # not close it.
            send_coro = None
            SystemNotificationService._mark_sent(
                notification_type, context, user_id
            )
        except Exception as e:
            # The scheduler raised before taking the coroutine: close it, or
            # it warns "never awaited" at GC.
            if send_coro is not None:
                send_coro.close()
            logger.error(
                f"Failed to dispatch {notification_type} notification "
                f"for user {user_id}: {e}",
                exc_info=True,
            )

    @staticmethod
    def prepare(
        db_session: DBSession,
        *,
        user_id: UUID,
        notification_type: NotificationType,
        context: dict,
    ) -> tuple[str, EmailData] | None:
        """Run every guard and render the email; ``None`` when nothing is sent.

        Synchronous (database reads, template render): call it from a worker
        thread when on the event loop. May raise; ``notify`` isolates that.
        """
        meta = NOTIFICATION_CATALOG.get(notification_type)
        if meta is None:
            logger.warning(
                f"Unknown notification type {notification_type!r}; skipping"
            )
            return None
        if meta.delivery is DeliveryMode.DIGEST:
            logger.warning(
                f"notify() refused {notification_type!r}: digest-mode types "
                "go through enqueue()"
            )
            return None

        if not settings.emails_enabled:
            SystemNotificationService.log_emails_disabled_once()
            return None

        user = db_session.get(User, user_id)
        if not user or not user.is_active or not user.email:
            return None

        # Outbound-email gate (anti-abuse): unconfirmed users do not
        # receive system notifications. This single choke point covers
        # every current and future notification type.
        from app.services.users.email_confirmation_service import (
            EmailConfirmationService,
        )
        if not EmailConfirmationService.is_outbound_email_allowed(user):
            return None

        if not NotificationSettingService.is_email_enabled(
            db_session, user_id, notification_type
        ):
            return None

        if not SystemNotificationService._should_send(
            notification_type, context, user_id
        ):
            return None

        # Defensively truncate any error text before rendering.
        render_context = SystemNotificationService._sanitize_context(context)

        subject = meta.subject(render_context)
        html = render_email_template(
            template_name=meta.email_template, context=render_context
        )
        return user.email, EmailData(html_content=html, subject=subject)

    @staticmethod
    def schedule_send(
        *,
        user_id: UUID,
        notification_type: NotificationType,
        context: dict,
        recipient: str,
        email_data: EmailData,
    ) -> None:
        """Hand a prepared email to the scheduler (event loop thread). Never raises."""
        send_coro = None
        try:
            send_coro = SystemNotificationService._async_send(
                recipient, email_data
            )
            create_task_with_error_logging(
                send_coro,
                task_name=f"notification_{notification_type.value}",
            )
            send_coro = None
            SystemNotificationService._mark_sent(
                notification_type, context, user_id
            )
        except Exception as e:
            if send_coro is not None:
                send_coro.close()
            logger.error(
                f"Failed to dispatch {notification_type} notification "
                f"for user {user_id}: {e}",
                exc_info=True,
            )

    @staticmethod
    def enqueue(
        db_session: DBSession,
        *,
        user_id: UUID,
        notification_type: NotificationType,
        subject_id: UUID | None,
        payload: dict | None = None,
    ) -> None:
        """Queue a digest-mode notification for the periodic digest email.

        Thin delegate to ``NotificationDigestService.enqueue`` so callers keep a
        single entry point. Refuses immediate-mode types. Never raises; the
        caller's own work must already be committed (a failure rolls back).
        """
        from app.services.notifications.notification_digest_service import (
            NotificationDigestService,
        )

        NotificationDigestService.enqueue(
            db_session,
            user_id=user_id,
            notification_type=notification_type,
            subject_id=subject_id,
            payload=payload,
        )

    @staticmethod
    async def _async_send(recipient: str, email_data: EmailData) -> None:
        """Run the blocking SMTP send in a worker thread off the event loop."""
        try:
            await anyio.to_thread.run_sync(
                lambda: send_email(
                    email_to=recipient,
                    subject=email_data.subject,
                    html_content=email_data.html_content,
                )
            )
        except Exception as e:
            logger.error(
                f"Failed to send notification email to {recipient}: {e}",
                exc_info=True,
            )

    @staticmethod
    def _sanitize_context(context: dict) -> dict:
        """Copy context and defensively truncate the error text field."""
        sanitized = dict(context)
        error_text = sanitized.get("error_text")
        if isinstance(error_text, str) and len(error_text) > _MAX_ERROR_TEXT_CHARS:
            sanitized["error_text"] = (
                error_text[: _MAX_ERROR_TEXT_CHARS - 3] + "..."
            )
        return sanitized

    @staticmethod
    def _should_send(
        notification_type: NotificationType, context: dict, user_id: UUID
    ) -> bool:
        """Throttle gate: per-(type, dedup) dedup + per-(user, bucket) rate cap.

        This only checks; it does not mutate throttle state (that happens in
        ``_mark_sent`` after dispatch is scheduled).
        """
        meta = NOTIFICATION_CATALOG[notification_type]
        now = time.monotonic()

        with _throttle_lock:
            SystemNotificationService._prune_locked(now)

            # Dedup check.
            if meta.dedup_scope:
                dedup_value = context.get(meta.dedup_scope)
                if dedup_value is not None:
                    key = (notification_type.value, str(dedup_value))
                    last = _dedup_seen.get(key)
                    if last is not None and (now - last) < DEDUP_TTL_SECONDS:
                        return False

            # Rate cap. The window is already pruned by _prune_locked.
            window = _user_window.get((user_id, meta.throttle_bucket))
            if window and len(window) >= MAX_PER_WINDOW:
                return False

        return True

    @staticmethod
    def _mark_sent(
        notification_type: NotificationType, context: dict, user_id: UUID
    ) -> None:
        """Record a dispatched notification in the throttle state."""
        meta = NOTIFICATION_CATALOG[notification_type]
        now = time.monotonic()

        with _throttle_lock:
            SystemNotificationService._prune_locked(now)

            if meta.dedup_scope:
                dedup_value = context.get(meta.dedup_scope)
                if dedup_value is not None:
                    _dedup_seen[(notification_type.value, str(dedup_value))] = now

            window = _user_window.setdefault(
                (user_id, meta.throttle_bucket), deque()
            )
            while window and (now - window[0]) >= RATE_WINDOW_SECONDS:
                window.popleft()
            window.append(now)

    @staticmethod
    def _prune_locked(now: float) -> None:
        """Drop expired throttle state. Caller must hold ``_throttle_lock``.

        Removes dedup entries past their TTL and rate windows whose recent
        timestamps have all aged out, bounding memory for the process lifetime.
        """
        expired_dedup = [
            key for key, last in _dedup_seen.items()
            if (now - last) >= DEDUP_TTL_SECONDS
        ]
        for key in expired_dedup:
            del _dedup_seen[key]

        empty_windows = []
        for key, window in _user_window.items():
            while window and (now - window[0]) >= RATE_WINDOW_SECONDS:
                window.popleft()
            if not window:
                empty_windows.append(key)
        for key in empty_windows:
            _user_window.pop(key, None)

    @staticmethod
    def log_emails_disabled_once() -> None:
        """Emit the 'emails disabled' warning at most once per process."""
        global _disabled_warned
        with _disabled_lock:
            if _disabled_warned:
                return
            _disabled_warned = True
        logger.warning(
            "Email sending disabled: SMTP_HOST / EMAILS_FROM_EMAIL not set. "
            "System notifications will be skipped."
        )
