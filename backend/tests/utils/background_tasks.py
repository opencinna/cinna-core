"""Shared background task collector for tests.

Provides BackgroundTaskCollector (replaces create_task_with_error_logging)
and drain_tasks() to run collected tasks from the test thread.
"""
import asyncio

_collector = None


class BackgroundTaskCollector:
    """Collects fire-and-forget asyncio tasks for deferred execution.

    Replaces create_task_with_error_logging so that background coroutines
    (e.g. process_pending_messages, auto_generate_session_title) are captured
    instead of scheduled on the event loop.  Test utilities call run_all()
    to drain them synchronously from the test thread.
    """

    def __init__(self):
        self.pending: list[tuple] = []

    def __call__(self, coro, task_name="background_task", on_drop=None):
        """Collect the coroutine. ``on_drop`` is accepted and never called.

        The signature must track ``create_task_with_error_logging``'s or the
        substitution breaks at the call site rather than at the seam. Not
        calling it is correct and not a shortcut: ``on_drop`` fires only when
        the coroutine could not be scheduled and was closed, and a collected
        coroutine is neither — ``run_all`` will run it. A collector that fired
        it would make every test look like the drop path.
        """
        self.pending.append((coro, task_name))

    def run_all(self, max_rounds: int = 10):
        """Run all collected tasks synchronously, draining cascading tasks."""
        for _ in range(max_rounds):
            if not self.pending:
                return
            batch = list(self.pending)
            self.pending.clear()
            for i, (coro, _name) in enumerate(batch):
                try:
                    asyncio.run(coro)
                except BaseException:
                    # The failure propagates to the test; the rest of the
                    # batch will never run, so close it here. Dropping it
                    # unclosed leaks "coroutine was never awaited" warnings
                    # that surface at GC time under an unrelated test.
                    for unrun, _ in batch[i + 1:]:
                        unrun.close()
                    raise
        if self.pending:
            names = [name for _, name in self.pending]
            raise RuntimeError(
                f"run_all: still pending after {max_rounds} rounds: {names}"
            )

    def cleanup(self):
        """Close any unrun coroutines to prevent RuntimeWarning."""
        for coro, _name in self.pending:
            coro.close()
        self.pending.clear()


def set_collector(collector):
    global _collector
    _collector = collector


def drain_tasks():
    """Drain all collected background tasks synchronously.

    Must be called from the test thread (not from inside the ASGI event loop).
    Handles cascading tasks (tasks spawned during execution).
    """
    if not _collector:
        return
    _collector.run_all()
