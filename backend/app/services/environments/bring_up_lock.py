"""Per-environment lock for container bring-ups (start and wake).

In-process only: the deployment runs one backend worker. It must work across
threads and event loops, because several schedulers run their own loop in a
worker thread, so an ``asyncio.Lock`` cannot be used.

Waiters poll on their own loop instead of parking a thread or a future on the
holder. That keeps cancellation trivial (a cancelled waiter owns nothing), and
the registry holds only ids that are locked now. Not fair (no queue order) and
not re-entrant.

The holder releases when its coroutine ends or is cancelled. A loop closed with
the holder still pending does neither: the lock then stays held until the task
is garbage-collected. Run bring-ups on the main loop or under ``asyncio.run``
(which cancels leftover tasks), never on a hand-made loop that is just closed.
"""

import asyncio
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

#: Above the longest legitimate bring-up: a cold template image build plus three
#: workspace setup steps (``WORKSPACE_SETUP_STEP_TIMEOUT_SECONDS`` each), the
#: health check and the plugin sync, with room for a few queued bring-ups.
BRING_UP_WAIT_TIMEOUT_SECONDS = 2 * 60 * 60
_POLL_INTERVAL_SECONDS = 0.25

_guard = threading.Lock()
_held: set[UUID] = set()


class BringUpWaitTimeout(RuntimeError):
    """Another bring-up held the environment for the whole wait.

    The caller did nothing to the environment, and the holder may still be
    working: do not write a status over it.
    """


def _try_acquire(env_id: UUID) -> bool:
    with _guard:
        if env_id in _held:
            return False
        _held.add(env_id)
        return True


def _release(env_id: UUID) -> None:
    with _guard:
        _held.discard(env_id)


@asynccontextmanager
async def bring_up_lock(env_id: UUID) -> AsyncIterator[None]:
    """Hold the environment's bring-up lock for the block.

    Raises:
        BringUpWaitTimeout: not acquired within ``BRING_UP_WAIT_TIMEOUT_SECONDS``.
    """
    deadline = time.monotonic() + BRING_UP_WAIT_TIMEOUT_SECONDS
    while not _try_acquire(env_id):
        if time.monotonic() >= deadline:
            raise BringUpWaitTimeout(
                f"Environment {env_id} is still being started by another operation "
                f"after {BRING_UP_WAIT_TIMEOUT_SECONDS} s; gave up waiting"
            )
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)
    # No await between acquiring and the try: a cancellation cannot leak the lock.
    try:
        yield
    finally:
        _release(env_id)
