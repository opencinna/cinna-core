"""Unit tests: ``run_trigger_poll`` of the task trigger scheduler.

APScheduler calls ``run_trigger_poll`` in a worker thread; it hands
``TaskTriggerService.poll_due_triggers`` to the main loop stored in
``_main_loop``. The real APScheduler is not started: the main loop is a real
loop running in a helper thread, ``poll_due_triggers`` is stubbed, and the
module globals are restored after each test.
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import patch

import pytest

from app.services.tasks import task_trigger_scheduler as sched
from app.services.tasks.task_trigger_service import TaskTriggerService

WAIT = 10


@pytest.fixture(autouse=True)
def _restore_globals():
    saved = (sched._main_loop, sched._poll_future)
    sched._main_loop, sched._poll_future = None, None
    yield
    sched._main_loop, sched._poll_future = saved


@pytest.fixture
def main_loop():
    loop = asyncio.new_event_loop()
    started = threading.Event()
    loop.call_soon(started.set)
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    assert started.wait(WAIT)
    sched._main_loop = loop
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(WAIT)
    loop.close()


def _call_in_thread() -> threading.Thread:
    t = threading.Thread(target=sched.run_trigger_poll, daemon=True)
    t.start()
    return t


def test_poll_runs_on_main_loop_and_spawned_task_outlives_it(main_loop):
    seen = {}
    spawned_done = threading.Event()
    spawned_release = threading.Event()

    async def poll():
        seen["loop"] = asyncio.get_running_loop()

        async def spawned():
            await asyncio.to_thread(spawned_release.wait, WAIT)
            spawned_done.set()

        seen["task"] = asyncio.create_task(spawned())

    with patch.object(TaskTriggerService, "poll_due_triggers", poll):
        t = _call_in_thread()
        t.join(WAIT)
        assert not t.is_alive()

    assert seen["loop"] is main_loop
    assert sched._poll_future.done()
    assert not spawned_done.is_set()  # the poll returned, the spawned task still runs
    spawned_release.set()
    assert spawned_done.wait(WAIT)


@pytest.mark.usefixtures("main_loop")
def test_tick_is_skipped_while_previous_poll_is_running():
    calls = []
    entered = threading.Event()
    release = threading.Event()

    async def poll():
        calls.append(1)
        entered.set()
        await asyncio.to_thread(release.wait, WAIT)

    with patch.object(TaskTriggerService, "poll_due_triggers", poll):
        first = _call_in_thread()
        assert entered.wait(WAIT)
        second = _call_in_thread()
        second.join(WAIT)
        assert not second.is_alive()  # returned at once without a poll
        assert calls == [1]
        release.set()
        first.join(WAIT)
        assert not first.is_alive()

        third = _call_in_thread()  # previous finished: polls again
        third.join(WAIT)
    assert calls == [1, 1]


def test_no_main_loop_skips_poll_without_exception():
    called = []

    async def poll():
        called.append(1)

    with patch.object(TaskTriggerService, "poll_due_triggers", poll):
        sched.run_trigger_poll()  # _main_loop is None
        closed = asyncio.new_event_loop()
        closed.close()
        sched._main_loop = closed
        sched.run_trigger_poll()
    assert called == []
    assert sched._poll_future is None
