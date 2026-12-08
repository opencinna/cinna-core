"""
Task Trigger Scheduler - polls for due schedule and exact-date triggers.

Runs the poll on the main application event loop (captured at startup), like
agent_schedule_scheduler.py: firing a trigger spawns background tasks (waking the
environment, streaming) that must outlive the poll.
"""
import asyncio
import concurrent.futures
import logging

from apscheduler.schedulers.background import BackgroundScheduler

from app.services.tasks.task_trigger_service import TaskTriggerService

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler()

POLL_WAIT_TIMEOUT_SECONDS = 120

# Captured at start_scheduler() time: the uvicorn / FastAPI event loop.
_main_loop: asyncio.AbstractEventLoop | None = None
_poll_future: concurrent.futures.Future[None] | None = None


def run_trigger_poll():
    """Submit the poll to the main event loop (APScheduler calls this in a thread)."""
    global _poll_future
    if _main_loop is None or _main_loop.is_closed():
        logger.error("Main event loop not available, skipping trigger poll")
        return
    # A trigger is marked as fired only after its task was executed, so a second
    # poll next to a slow one would fire it twice. ``max_instances=1`` does not
    # cover a poll that outlived the wait below.
    if _poll_future is not None and not _poll_future.done():
        logger.warning("Previous trigger poll is still running, skipping this one")
        return

    try:
        _poll_future = asyncio.run_coroutine_threadsafe(
            TaskTriggerService.poll_due_triggers(), _main_loop
        )
        _poll_future.result(timeout=POLL_WAIT_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning(
            f"Trigger poll not finished after {POLL_WAIT_TIMEOUT_SECONDS} s; it continues on the main loop"
        )
    except Exception as e:
        logger.error(f"Trigger poll job failed: {e}", exc_info=True)


def start_scheduler():
    """Start background scheduler (call on app startup)."""
    global _main_loop
    _main_loop = asyncio.get_running_loop()

    scheduler.add_job(
        run_trigger_poll,
        "interval",
        minutes=1,
        id="task_trigger_poll",
        max_instances=1,
    )
    scheduler.start()
    logger.info("Task trigger scheduler started (polls every 1 minute)")


def shutdown_scheduler():
    """Stop background scheduler (call on app shutdown)."""
    global _main_loop
    # wait=False: a worker thread waiting for a poll on the main loop can only
    # be released by that loop, which this call would block.
    scheduler.shutdown(wait=False)
    _main_loop = None
    logger.info("Task trigger scheduler stopped")
