"""Scheduler: env audit log retention (plan §7.1).

Hourly ``EnvAuditRetentionService.purge``: deletes audit rows (and their
captured output) past ``ENV_AUDIT_LOG_RETENTION_DAYS`` and marks stale
``in_progress`` rows ``interrupted``.

Started from the app lifespan alongside the other schedulers and gated there on
``settings.TESTING``; tests call ``EnvAuditRetentionService.purge`` directly.
No leader election: a duplicated purge is harmless (the second deletes nothing).
"""

import logging

from apscheduler.schedulers.background import BackgroundScheduler

from app.core import db as core_db
from app.core.config import settings
from app.services.environments.env_audit.retention import EnvAuditRetentionService

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler()

PURGE_INTERVAL_HOURS = 1


def run_purge() -> None:
    """One retention pass; never raises."""
    try:
        with core_db.create_session() as session:
            deleted = EnvAuditRetentionService.purge(session)
        if deleted:
            logger.info(
                "Env audit purge: %d row(s) removed (retention %d days)",
                deleted,
                settings.ENV_AUDIT_LOG_RETENTION_DAYS,
            )
    except Exception as e:
        logger.error(f"Env audit purge job failed: {e}", exc_info=True)


def start_scheduler() -> None:
    """Start the purge loop (call on app startup)."""
    scheduler.add_job(
        run_purge,
        "interval",
        hours=PURGE_INTERVAL_HOURS,
        id="env_audit_log_purge",
        max_instances=1,
    )
    scheduler.start()
    logger.info(
        "Env audit retention scheduler started (runs every %dh, retention %d days)",
        PURGE_INTERVAL_HOURS,
        settings.ENV_AUDIT_LOG_RETENTION_DAYS,
    )


def shutdown_scheduler() -> None:
    """Stop the purge loop (call on app shutdown)."""
    scheduler.shutdown()
    logger.info("Env audit retention scheduler stopped")
