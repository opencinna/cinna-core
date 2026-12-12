"""Draft expiry: every 15 minutes, expire pending drafts past ``expires_at``.

Like ``tasks/task_trigger_scheduler.py``: APScheduler calls in a thread, and the
job runs on the main event loop (captured at startup), because its effects emit
Socket.IO events. The database part runs in a worker thread. ``SKIP LOCKED``
in :meth:`UserMessageDraftService.expire_due` makes a second worker harmless.
"""
import asyncio
import concurrent.futures
import logging

from apscheduler.schedulers.background import BackgroundScheduler

from app.services.messages.user_message_draft_effects import run_draft_post_commit
from app.services.messages.user_message_draft_service import UserMessageDraftService

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler()

EXPIRY_INTERVAL_MINUTES = 15
WAIT_TIMEOUT_SECONDS = 120

_main_loop: asyncio.AbstractEventLoop | None = None
_future: concurrent.futures.Future[None] | None = None


async def expire_drafts() -> None:
    effects = await asyncio.to_thread(UserMessageDraftService.expire_due)
    if effects.events:
        logger.info("Expired %d message drafts", len(effects.events))
    await run_draft_post_commit(effects)


def run_draft_expiry() -> None:
    """Submit the expiry to the main event loop (APScheduler calls this in a thread)."""
    global _future
    if _main_loop is None or _main_loop.is_closed():
        logger.error("Main event loop not available, skipping draft expiry")
        return
    if _future is not None and not _future.done():
        logger.warning("Previous draft expiry is still running, skipping this one")
        return
    try:
        _future = asyncio.run_coroutine_threadsafe(expire_drafts(), _main_loop)
        _future.result(timeout=WAIT_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning(
            "Draft expiry not finished after %d s; it continues on the main loop",
            WAIT_TIMEOUT_SECONDS,
        )
    except Exception as e:
        logger.error(f"Draft expiry job failed: {e}", exc_info=True)


def start_scheduler() -> None:
    """Start the background scheduler (call on app startup)."""
    global _main_loop
    _main_loop = asyncio.get_running_loop()
    scheduler.add_job(
        run_draft_expiry,
        "interval",
        minutes=EXPIRY_INTERVAL_MINUTES,
        id="user_message_draft_expiry",
        max_instances=1,
    )
    scheduler.start()
    logger.info(
        "Message draft expiry scheduler started (every %d minutes)", EXPIRY_INTERVAL_MINUTES
    )


def shutdown_scheduler() -> None:
    """Stop the background scheduler (call on app shutdown)."""
    global _main_loop
    scheduler.shutdown(wait=False)
    _main_loop = None
    logger.info("Message draft expiry scheduler stopped")
