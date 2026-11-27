"""Scheduler: send the periodic notification digest emails.

Every ``NOTIFICATION_DIGEST_INTERVAL_MINUTES`` it runs
:meth:`NotificationDigestService.run_sweep`, which is synchronous and calls SMTP
directly; the job already runs on the APScheduler worker thread, off the event
loop. Under N workers each runs its own scheduler, so the sweep takes a
Postgres advisory lock via :func:`app.core.db.leader_session` and only the
leader sends; the rest skip.
"""

import logging

from apscheduler.schedulers.background import BackgroundScheduler

from app.core.config import settings
from app.core.db import leader_session
from app.services.notifications.notification_digest_service import (
    NotificationDigestService,
)

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler()

NOTIFICATION_DIGEST_LOCK_KEY = 0x4E4F54494644  # "NOTIFD"


def run_notification_digest() -> None:
    """Run one digest sweep if this process wins the leader lock."""
    try:
        with leader_session(NOTIFICATION_DIGEST_LOCK_KEY) as db:
            if db is None:
                logger.debug(
                    "Notification digest sweep skipped: another worker holds "
                    "the leader lock"
                )
                return
            NotificationDigestService.run_sweep(db)
    except Exception as e:
        logger.error(f"Notification digest job failed: {e}", exc_info=True)


def start_scheduler() -> None:
    """Start the digest scheduler (call on app startup)."""
    if not settings.NOTIFICATION_DIGEST_ENABLED:
        logger.info(
            "Notification digest scheduler disabled (NOTIFICATION_DIGEST_ENABLED=False)"
        )
        return

    interval_minutes = settings.NOTIFICATION_DIGEST_INTERVAL_MINUTES
    scheduler.add_job(
        run_notification_digest,
        "interval",
        minutes=interval_minutes,
        id="notification_digest",
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    logger.info(
        f"Notification digest scheduler started (runs every {interval_minutes} minutes)"
    )


def shutdown_scheduler() -> None:
    """Stop the digest scheduler (call on app shutdown)."""
    if scheduler.running:
        scheduler.shutdown()
        logger.info("Notification digest scheduler stopped")
