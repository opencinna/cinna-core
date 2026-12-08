"""Unit tests: overlap guard and shutdown of the main-loop schedulers.

APScheduler calls each job function in a worker thread; the job hands a
coroutine to the main loop stored in ``_main_loop`` and waits for it. The main
loop is a real loop running in a helper thread, the coroutine is stubbed, and
the module globals are restored after each test. ``run_trigger_poll`` has its
own file, ``test_task_trigger_scheduler.py``.
"""

from __future__ import annotations

import asyncio
import imaplib
import threading
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest
from apscheduler.schedulers.background import BackgroundScheduler

from app.models.email.mail_server_config import EncryptionType
from app.services.agents import agent_schedule_scheduler
from app.services.email.imap_connector import IMAP_TIMEOUT_SECONDS, IMAPConnector
from app.services.server_channels import (
    channel_pending_scheduler,
    channel_poll_scheduler,
)

WAIT = 10

AGENT_SCHEDULE = (agent_schedule_scheduler, "run_schedule_poll", "_poll_due_schedules")
CHANNEL_POLL = (channel_poll_scheduler, "run_channel_poll", "_poll")
CHANNEL_PENDING = (channel_pending_scheduler, "run_pending_flush", "_flush")

guarded = pytest.mark.parametrize(
    ("sched", "job", "coro"),
    [AGENT_SCHEDULE, CHANNEL_POLL],
    ids=["agent_schedule", "channel_poll"],
)
changed_shutdown = pytest.mark.parametrize(
    ("sched", "job", "coro"),
    [AGENT_SCHEDULE, CHANNEL_POLL, CHANNEL_PENDING],
    ids=["agent_schedule", "channel_poll", "channel_pending"],
)


@pytest.fixture(autouse=True)
def _clean_globals(monkeypatch):
    for sched, _, _ in (AGENT_SCHEDULE, CHANNEL_POLL, CHANNEL_PENDING):
        monkeypatch.setattr(sched, "_main_loop", None)
    for sched, _, _ in (AGENT_SCHEDULE, CHANNEL_POLL):
        monkeypatch.setattr(sched, "_poll_future", None)


@pytest.fixture
def main_loop():
    loop = asyncio.new_event_loop()
    started = threading.Event()
    loop.call_soon(started.set)
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    assert started.wait(WAIT)
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(WAIT)
    loop.close()


@guarded
def test_tick_is_skipped_while_timed_out_poll_is_running(
    main_loop, monkeypatch, sched: ModuleType, job: str, coro: str
):
    calls = []
    entered = threading.Event()
    release = threading.Event()

    async def poll():
        calls.append(asyncio.get_running_loop())
        entered.set()
        await asyncio.to_thread(release.wait, WAIT)

    monkeypatch.setattr(sched, "_main_loop", main_loop)
    monkeypatch.setattr(sched, coro, poll)
    run = getattr(sched, job)

    # The job gives up waiting, which is when APScheduler's max_instances=1
    # would let the next tick start.
    monkeypatch.setattr(sched, "POLL_WAIT_TIMEOUT_SECONDS", 0.2)
    run()
    first = sched._poll_future
    assert entered.wait(WAIT)
    assert not first.done()  # timed out, not cancelled
    monkeypatch.setattr(sched, "POLL_WAIT_TIMEOUT_SECONDS", WAIT)

    run()
    assert sched._poll_future is first
    assert calls == [main_loop]

    release.set()
    first.result(WAIT)
    run()  # previous finished: polls again
    assert calls == [main_loop, main_loop]


@guarded
def test_failed_poll_does_not_block_the_next_one(
    main_loop, monkeypatch, sched: ModuleType, job: str, coro: str
):
    calls = []

    async def poll():
        calls.append(1)
        raise RuntimeError("boom")

    monkeypatch.setattr(sched, "_main_loop", main_loop)
    monkeypatch.setattr(sched, coro, poll)
    getattr(sched, job)()
    getattr(sched, job)()
    assert calls == [1, 1]


def test_pending_flush_timeout_is_a_warning_without_traceback(
    main_loop, monkeypatch, caplog
):
    release = threading.Event()

    async def flush():
        await asyncio.to_thread(release.wait, WAIT)

    sched = channel_pending_scheduler
    monkeypatch.setattr(sched, "_main_loop", main_loop)
    monkeypatch.setattr(sched, "_flush", flush)
    monkeypatch.setattr(sched, "FLUSH_WAIT_TIMEOUT_SECONDS", 0.1)
    try:
        with caplog.at_level("WARNING", logger=sched.logger.name):
            sched.run_pending_flush()
    finally:
        release.set()
    (record,) = [r for r in caplog.records if r.name == sched.logger.name]
    assert record.levelname == "WARNING"
    assert record.exc_info is None


@changed_shutdown
def test_shutdown_does_not_wait_for_a_job_in_flight(
    main_loop, monkeypatch, sched: ModuleType, job: str, coro: str
):
    """``shutdown_scheduler`` runs on the main loop the job is waiting for."""
    entered = threading.Event()
    release = threading.Event()
    job_returned = threading.Event()

    async def poll():
        entered.set()
        await asyncio.to_thread(release.wait, WAIT)

    def run_job():
        getattr(sched, job)()
        job_returned.set()

    scheduler = BackgroundScheduler()
    monkeypatch.setattr(sched, "scheduler", scheduler)
    monkeypatch.setattr(sched, "_main_loop", main_loop)
    monkeypatch.setattr(sched, coro, poll)
    scheduler.add_job(run_job)  # no trigger: runs at once
    scheduler.start()
    stopped = threading.Event()

    def shutdown_on_loop():
        sched.shutdown_scheduler()
        stopped.set()

    try:
        assert entered.wait(WAIT)
        main_loop.call_soon_threadsafe(shutdown_on_loop)
        # The job is still held by ``release``, so only wait=False returns here.
        assert stopped.wait(WAIT / 2)
        assert not job_returned.is_set()
        assert sched._main_loop is None
    finally:
        release.set()
    assert job_returned.wait(WAIT)


@pytest.mark.parametrize(
    ("encryption", "cls"),
    [(EncryptionType.SSL, "IMAP4_SSL"), (EncryptionType.STARTTLS, "IMAP4")],
    ids=["ssl", "starttls"],
)
def test_imap_connection_has_a_socket_timeout(encryption: EncryptionType, cls: str):
    """A silent mail server must not hold the channel poll guard forever."""
    server = SimpleNamespace(
        host="mail.test", port=1, username="u", encryption_type=encryption
    )
    with patch.object(imaplib, cls) as ctor:
        IMAPConnector().connect(server, "p")  # type: ignore[arg-type]
    assert ctor.call_args.kwargs["timeout"] == IMAP_TIMEOUT_SECONDS
