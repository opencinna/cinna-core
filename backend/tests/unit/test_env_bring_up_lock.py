"""
Unit tests: per-environment bring-up lock and its use in the lifecycle manager.

``bring_up_lock`` serializes lifecycle operations of one environment across
threads and event loops. Every operation takes it and decides on the re-read
row; a user's operation cancels a running bring-up instead of waiting for it.

No database, no Docker: the start, wake and rebuild bodies are stubbed, stop and
suspend run for real against a fake adapter, and the DB session is a small fake over a
shared "row". Waits are bounded and synchronized on events, never on sleeps.

Run: docker compose exec -T backend timeout 90 python -m pytest tests/unit/test_env_bring_up_lock.py -q
"""

import asyncio
import threading
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import pytest
from sqlalchemy.exc import InvalidRequestError

from app.models import AgentEnvironment
from app.models.events.event import EventType
from app.services.environments import bring_up_lock as lock_module
from app.services.environments.bring_up_lock import (
    BringUpCancelled,
    BringUpWaitTimeout,
    EnvironmentBusy,
    bring_up_lock,
    holder_kind,
    no_cancel,
    queued_bring_up,
    run_cancellable,
)
from app.services.environments.env_audit.context import (
    current_env_action,
    env_action_context,
)
from app.services.environments.environment_lifecycle import (
    EnvironmentLifecycleManager,
    RebuildOutcome,
)
from app.services.environments.environment_service import EnvironmentNotFoundError

OPEN_OPERATION = (
    "app.services.environments.env_audit.writer."
    "EnvAuditWriter.open_operation"
)
WAIT = 10  # upper bound for every synchronization wait, seconds


@pytest.fixture(autouse=True)
def _fast_polling():
    with patch.object(lock_module, "_POLL_INTERVAL_SECONDS", 0.01):
        yield


@pytest.fixture
def failed_attempts():
    """Count lock attempts that found the environment held; ``event`` is set on the first."""
    state = {"count": 0, "event": threading.Event()}
    real = lock_module._try_acquire

    def wrapper(env_id, holder):
        ok = real(env_id, holder)
        if not ok:
            state["count"] += 1
            state["event"].set()
        return ok

    with patch.object(lock_module, "_try_acquire", wrapper):
        yield state


@pytest.fixture(autouse=True)
def _clean_registry():
    yield
    assert lock_module._held == {}, "a test leaked a held bring-up lock"
    assert lock_module._reserved == {} and lock_module._waiting == {}


async def _wait_for(event: threading.Event) -> None:
    assert await asyncio.to_thread(event.wait, WAIT), "timed out waiting for event"


# ---------------------------------------------------------------- the lock


class TestBringUpLock:
    def test_same_environment_is_serialized(self, failed_attempts):
        env_id = uuid.uuid4()
        order: list[str] = []

        async def main():
            holder_in = asyncio.Event()
            release = asyncio.Event()

            async def holder():
                async with bring_up_lock(env_id, "start"):
                    order.append("holder-in")
                    holder_in.set()
                    await release.wait()
                    order.append("holder-out")

            async def waiter():
                async with bring_up_lock(env_id, "start"):
                    order.append("waiter-in")

            h = asyncio.create_task(holder())
            await asyncio.wait_for(holder_in.wait(), WAIT)
            w = asyncio.create_task(waiter())
            await _wait_for(failed_attempts["event"])
            assert order == ["holder-in"]
            release.set()
            await asyncio.wait_for(asyncio.gather(h, w), WAIT)

        asyncio.run(main())
        assert order == ["holder-in", "holder-out", "waiter-in"]

    def test_different_environments_overlap(self):
        async def main():
            a_in, b_in = asyncio.Event(), asyncio.Event()

            async def hold(env_id, mine, other):
                async with bring_up_lock(env_id, "start"):
                    mine.set()
                    # Only finishes if the other one got in while we hold ours.
                    await asyncio.wait_for(other.wait(), WAIT)

            await asyncio.wait_for(
                asyncio.gather(
                    hold(uuid.uuid4(), a_in, b_in), hold(uuid.uuid4(), b_in, a_in)
                ),
                WAIT,
            )

        asyncio.run(main())

    def test_threads_with_own_event_loops_never_overlap(self):
        env_id = uuid.uuid4()
        counter_lock = threading.Lock()
        inside = {"now": 0, "max": 0, "total": 0}
        errors: list[BaseException] = []

        async def work():
            async with bring_up_lock(env_id, "start"):
                with counter_lock:
                    inside["now"] += 1
                    inside["total"] += 1
                    inside["max"] = max(inside["max"], inside["now"])
                await asyncio.sleep(0.02)  # hold long enough for others to contend
                with counter_lock:
                    inside["now"] -= 1

        def run():
            try:
                asyncio.run(asyncio.wait_for(work(), WAIT))
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=run) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(WAIT * 2)
        assert not any(t.is_alive() for t in threads)
        assert errors == []
        assert inside["total"] == 4
        assert inside["max"] == 1

    def test_cancelled_waiter_leaves_lock_usable(self, failed_attempts):
        env_id = uuid.uuid4()

        async def main():
            holder_in, release = asyncio.Event(), asyncio.Event()

            async def holder():
                async with bring_up_lock(env_id, "start"):
                    holder_in.set()
                    await release.wait()

            async def waiter():
                async with bring_up_lock(env_id, "start"):
                    pytest.fail("a cancelled waiter must not get the lock")

            h = asyncio.create_task(holder())
            await asyncio.wait_for(holder_in.wait(), WAIT)
            w = asyncio.create_task(waiter())
            await _wait_for(failed_attempts["event"])
            w.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(w, WAIT)
            assert env_id in lock_module._held  # holder's lock untouched
            release.set()
            await asyncio.wait_for(h, WAIT)
            assert env_id not in lock_module._held
            async with bring_up_lock(env_id, "start"):
                pass

        asyncio.run(main())

    def test_cancelled_holder_releases(self):
        env_id = uuid.uuid4()

        async def main():
            holder_in = asyncio.Event()

            async def holder():
                async with bring_up_lock(env_id, "start"):
                    holder_in.set()
                    await asyncio.Event().wait()

            h = asyncio.create_task(holder())
            await asyncio.wait_for(holder_in.wait(), WAIT)
            h.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(h, WAIT)
            assert env_id not in lock_module._held
            async with bring_up_lock(env_id, "start"):
                pass

        asyncio.run(main())

    def test_failing_holder_releases(self):
        env_id = uuid.uuid4()

        async def main():
            with pytest.raises(ValueError):
                async with bring_up_lock(env_id, "start"):
                    raise ValueError("bring-up failed")
            assert env_id not in lock_module._held
            async with bring_up_lock(env_id, "start"):
                pass

        asyncio.run(main())

    def test_timeout_raises_and_keeps_holders_lock(self, failed_attempts):
        env_id = uuid.uuid4()

        async def main():
            holder_in, release = asyncio.Event(), asyncio.Event()

            async def holder():
                async with bring_up_lock(env_id, "start"):
                    holder_in.set()
                    await release.wait()

            h = asyncio.create_task(holder())
            await asyncio.wait_for(holder_in.wait(), WAIT)
            with patch.object(lock_module, "BRING_UP_WAIT_TIMEOUT_SECONDS", 0.05):
                with pytest.raises(BringUpWaitTimeout):
                    async with bring_up_lock(env_id, "start"):
                        pytest.fail("must not acquire")
            assert failed_attempts["count"] >= 1
            assert env_id in lock_module._held  # the timed-out waiter did not release it
            release.set()
            await asyncio.wait_for(h, WAIT)
            assert env_id not in lock_module._held

        asyncio.run(main())


    def test_skip_raises_at_once_and_keeps_holders_lock(self):
        env_id = uuid.uuid4()

        async def main():
            assert holder_kind(env_id) is None
            async with bring_up_lock(env_id, "wake") as held:
                assert held is not None
                assert holder_kind(env_id) == "wake"
                with pytest.raises(EnvironmentBusy, match="wake"):
                    async with bring_up_lock(env_id, "suspend", on_busy="skip"):
                        pytest.fail("must not acquire")
                assert holder_kind(env_id) == "wake"
            async with bring_up_lock(env_id, "suspend", on_busy="skip") as held:
                assert held is not None

        asyncio.run(asyncio.wait_for(main(), WAIT))

    def test_skip_gives_way_to_a_bring_up_that_waits(self, failed_attempts):
        """Waiters poll: right after a release the lock is free, but not unwanted."""
        env_id = uuid.uuid4()

        async def wake():
            async with bring_up_lock(env_id, "wake"):
                pass

        async def main():
            with patch.object(lock_module, "_POLL_INTERVAL_SECONDS", 0.1):
                async with bring_up_lock(env_id, "update"):
                    waking = asyncio.create_task(wake())
                    await _wait_for(failed_attempts["event"])
                assert holder_kind(env_id) is None
                with pytest.raises(EnvironmentBusy, match="a bring-up is waiting"):
                    async with bring_up_lock(env_id, "suspend", on_busy="skip"):
                        pytest.fail("must not acquire")
                await waking
            async with bring_up_lock(env_id, "suspend", on_busy="skip"):
                pass

        asyncio.run(asyncio.wait_for(main(), WAIT))

    @pytest.mark.parametrize("by", [None, "stop", "delete", "rebuild"])
    def test_queued_bring_up(self, by):
        """Holds nothing and does not block its own acquire; a stop dismisses it."""
        env_id = uuid.uuid4()

        async def acquire(queued):
            async with bring_up_lock(env_id, "start", queued=queued) as holder:
                assert holder is queued
                assert env_id not in lock_module._waiting

        async def main():
            with queued_bring_up(env_id) as queued:
                assert holder_kind(env_id) is None
                with pytest.raises(EnvironmentBusy):
                    async with bring_up_lock(env_id, "suspend", on_busy="skip"):
                        pytest.fail("must not acquire")
                if by:
                    async with bring_up_lock(env_id, by, on_busy="cancel"):
                        pass
                if by in ("stop", "delete"):
                    with pytest.raises(BringUpCancelled) as e:
                        await acquire(queued)
                    assert (e.value.by, e.value.queued) == (by, True)
                else:
                    await acquire(queued)

        asyncio.run(asyncio.wait_for(main(), WAIT))

    def test_delete_during_the_creation_runs_unlocked(self):
        env_id = uuid.uuid4()

        async def main():
            async with bring_up_lock(env_id, "create"):
                async with bring_up_lock(env_id, "delete", on_busy="cancel") as held:
                    assert held is None
                    assert holder_kind(env_id) == "create"
                assert holder_kind(env_id) == "create"

        asyncio.run(asyncio.wait_for(main(), WAIT))


class CancellableHolder:
    """A holder whose operation parks, in or out of a ``no_cancel`` section."""

    def __init__(self, env_id, kind="wake", protected=False):
        self.env_id, self.kind, self.protected = env_id, kind, protected
        self.running, self.finish = threading.Event(), threading.Event()
        self.past_section = False
        self.unwound = False

    async def _operation(self):
        try:
            if self.protected:
                with no_cancel(self.env_id):
                    await self._park()
                self.past_section = True
            await self._park()
        finally:
            self.unwound = True

    async def _park(self):
        self.running.set()
        while not self.finish.is_set():
            await asyncio.sleep(0.005)

    async def run(self):
        async with bring_up_lock(self.env_id, self.kind) as holder:
            return await run_cancellable(holder, self._operation())


class TestCancel:
    @pytest.mark.parametrize("own_thread", [False, True])
    def test_cancels_the_operation_but_not_the_calling_task(self, own_thread):
        """Also across threads: the holder runs on a scheduler's own loop."""
        env_id = uuid.uuid4()
        h = CancellableHolder(env_id)
        after = []

        async def caller():
            with pytest.raises(BringUpCancelled, match="wake was cancelled by a stop") as e:
                await h.run()
            assert e.value.by == "stop"
            assert asyncio.current_task().cancelling() == 0
            await asyncio.sleep(0)  # the task is still usable
            after.append("alive")

        async def main():
            job = asyncio.create_task(
                asyncio.to_thread(lambda: asyncio.run(caller()))
                if own_thread
                else caller()
            )
            await _wait_for(h.running)
            async with bring_up_lock(env_id, "stop", on_busy="cancel") as held:
                assert h.unwound
                assert held.interrupted
            await job

        asyncio.run(asyncio.wait_for(main(), WAIT))
        assert after == ["alive"]

    @pytest.mark.parametrize("by_caller", [False, True])
    def test_cancel_lands_at_the_end_of_a_no_cancel_section(self, failed_attempts, by_caller):
        env_id = uuid.uuid4()
        h = CancellableHolder(env_id, protected=True)

        async def main():
            job = asyncio.create_task(h.run())
            await _wait_for(h.running)
            if by_caller:
                job.cancel()
                # Give a wrongly delivered cancel the time to show.
                for _ in range(20):
                    await asyncio.sleep(0)
            async def stop():
                async with bring_up_lock(env_id, "stop", on_busy="cancel"):
                    assert h.unwound

            stopping = asyncio.create_task(stop())
            await _wait_for(failed_attempts["event"])
            assert not h.unwound
            h.finish.set()
            with pytest.raises(asyncio.CancelledError if by_caller else BringUpCancelled):
                await job
            await stopping

        asyncio.run(asyncio.wait_for(main(), WAIT))
        assert h.unwound and not h.past_section

    def test_cancelled_caller_waits_for_the_operation_to_unwind(self):
        env_id = uuid.uuid4()
        unwinding, may_end = threading.Event(), asyncio.Event()

        async def operation():
            try:
                unwinding.clear()
                await asyncio.Event().wait()
            finally:
                unwinding.set()
                await may_end.wait()

        async def run():
            async with bring_up_lock(env_id, "start") as holder:
                await run_cancellable(holder, operation())

        async def main():
            job = asyncio.create_task(run())
            while env_id not in lock_module._held or not lock_module._held[env_id].task:
                await asyncio.sleep(0)
            await asyncio.sleep(0)
            job.cancel()
            await _wait_for(unwinding)
            job.cancel()  # impatient
            await asyncio.sleep(0)
            assert not job.done() and holder_kind(env_id) == "start"
            may_end.set()
            with pytest.raises(asyncio.CancelledError):
                await job
            assert holder_kind(env_id) is None

        asyncio.run(asyncio.wait_for(main(), WAIT))

    @pytest.mark.parametrize(
        ("kind", "dismissed"),
        [("stop", True), ("suspend", True), ("delete", True), ("rebuild", False), ("restart", False)],
    )
    def test_waiters_are_dismissed_by_stop_and_kept_by_rebuild(
        self, failed_attempts, kind, dismissed
    ):
        """Either way the canceller goes first, however often the waiter polls."""
        env_id = uuid.uuid4()
        h = CancellableHolder(env_id)
        order = []

        async def waiter():
            async with bring_up_lock(env_id, "wake"):
                order.append("waiter")

        async def main():
            job = asyncio.create_task(h.run())
            await _wait_for(h.running)
            queued = asyncio.create_task(waiter())
            await _wait_for(failed_attempts["event"])
            with patch.object(lock_module, "_POLL_INTERVAL_SECONDS", 0.05):
                async with bring_up_lock(env_id, kind, on_busy="cancel"):
                    order.append(kind)
                    late = asyncio.create_task(waiter())
                    await asyncio.sleep(0)
            results = await asyncio.gather(job, queued, late, return_exceptions=True)
            assert isinstance(results[0], BringUpCancelled)
            assert isinstance(results[1], BringUpCancelled) is dismissed
            assert results[2] is None  # asked after the canceller

        asyncio.run(asyncio.wait_for(main(), WAIT))
        assert order == [kind, "waiter"] + ([] if dismissed else ["waiter"])

    @pytest.mark.parametrize(
        ("holder", "request_kind"),
        [("create", "stop"), ("create", "suspend"), ("create", "rebuild"),
         ("rebuild", "rebuild"), ("rebuild", "restart")],
    )
    def test_refused_at_once(self, holder, request_kind):
        env_id = uuid.uuid4()

        async def main():
            async with bring_up_lock(env_id, holder) as held:
                with pytest.raises(EnvironmentBusy, match=holder):
                    async with bring_up_lock(env_id, request_kind, on_busy="cancel"):
                        pytest.fail("must not acquire")
                assert not held.cancel_requested

        asyncio.run(asyncio.wait_for(main(), WAIT))

    @pytest.mark.parametrize("gives_up", [True, False])
    def test_update_is_waited_for_but_not_cancelled(self, failed_attempts, gives_up):
        env_id = uuid.uuid4()

        async def stop():
            async with bring_up_lock(env_id, "stop", on_busy="cancel") as held:
                assert not held.interrupted

        async def main():
            async with bring_up_lock(env_id, "update") as held:
                stopping = asyncio.create_task(stop())
                await _wait_for(failed_attempts["event"])
                if gives_up:
                    with pytest.raises(EnvironmentBusy, match="update"):
                        await stopping
                assert not held.cancel_requested
            if not gives_up:
                await stopping

        limit = 0.05 if gives_up else 60
        with patch.object(lock_module, "UNCANCELLABLE_WAIT_TIMEOUT_SECONDS", limit):
            asyncio.run(asyncio.wait_for(main(), WAIT))

    def test_refused_stop_keeps_the_queued_wake(self, failed_attempts):
        env_id = uuid.uuid4()
        woken = []

        async def wake():
            async with bring_up_lock(env_id, "wake"):
                woken.append(True)

        async def main():
            async with bring_up_lock(env_id, "update"):
                waking = asyncio.create_task(wake())
                await _wait_for(failed_attempts["event"])
                with pytest.raises(EnvironmentBusy, match="update"):
                    async with bring_up_lock(env_id, "stop", on_busy="cancel"):
                        pytest.fail("must not acquire")
            await waking

        with patch.object(lock_module, "UNCANCELLABLE_WAIT_TIMEOUT_SECONDS", 0.05):
            asyncio.run(asyncio.wait_for(main(), WAIT))
        assert woken == [True]

    def test_stop_gives_up_on_a_holder_that_does_not_unwind(self):
        env_id = uuid.uuid4()

        async def main():
            async with bring_up_lock(env_id, "start"):  # never runs a child task
                with pytest.raises(EnvironmentBusy):
                    async with bring_up_lock(env_id, "stop", on_busy="cancel"):
                        pytest.fail("must not acquire")

        with patch.object(lock_module, "CANCEL_WAIT_TIMEOUT_SECONDS", 0.05):
            asyncio.run(asyncio.wait_for(main(), WAIT))


# ------------------------------------------------------ the lifecycle manager


class FakeDB:
    """Stands in for the SQLModel session; ``rows`` is the shared "table".

    ``rows`` maps the environment id to its status, ``activity`` to its
    ``last_activity_at``. Like the real session, a commit writes only what the
    added objects changed since they were loaded.
    """

    def __init__(self, rows: dict, activity: dict):
        self.rows = rows
        self.activity = activity
        self.loaded: dict[int, tuple] = {}
        self.added: list[AgentEnvironment] = []
        self.status_writes: list[str] = []
        self.parked: list = []  # (id, pending messages) of the parked sessions

    def track(self, env):
        self.loaded[id(env)] = (env.status, env.last_activity_at)

    def add(self, env):
        self.added.append(env)

    def exec(self, _statement):
        return MagicMock(all=lambda: list(self.parked))

    def rollback(self):
        self.added.clear()

    def commit(self):
        for env in self.added:
            status, activity = self.loaded[id(env)]
            if env.status != status:
                self.rows[env.id] = env.status
                self.status_writes.append(env.status)
            if env.last_activity_at != activity:
                self.activity[env.id] = env.last_activity_at
            self.track(env)
        self.added.clear()

    def refresh(self, env):
        if env.id not in self.rows:
            raise InvalidRequestError("Could not refresh instance")
        env.status = self.rows[env.id]
        env.last_activity_at = self.activity.get(env.id)
        self.track(env)


def _env(env_id=None, status="stopped") -> AgentEnvironment:
    return AgentEnvironment(
        id=env_id or uuid.uuid4(), agent_id=uuid.uuid4(), env_name="general-env",
        instance_name="Default", type="docker", status=status, config={},
    )


def _agent():
    agent = MagicMock()
    agent.id, agent.owner_id = uuid.uuid4(), uuid.uuid4()
    return agent


class Rig:
    """A manager whose start/wake bodies and container stop are scripted and recorded."""

    def __init__(self, env_id=None, status="stopped"):
        self.env_id = env_id or uuid.uuid4()
        self.rows = {self.env_id: status}
        self.activity: dict = {}
        self.db = FakeDB(self.rows, self.activity)
        self.calls: list[str] = []
        self.active = 0
        self.max_active = 0
        self.entered = threading.Event()
        self.release: asyncio.Event | None = None  # set inside the running loop
        self.outcomes: list[str] = []  # per bring-up: "running" or "error"
        self.container_status = "running"  # what the adapter's get_status() reports
        adapter = MagicMock()
        adapter.get_status = AsyncMock(side_effect=lambda: self.container_status)
        adapter.stop = AsyncMock(side_effect=self._stop_container)
        self.stop_error: Exception | None = None
        self.status_at_stop: list[str] = []  # the row when each container stop began
        self.adapter = adapter
        self.mgr = EnvironmentLifecycleManager()
        self.mgr.get_adapter = lambda environment: self.adapter  # type: ignore[method-assign]
        self.mgr._start_environment_unaudited = self._body("start")  # type: ignore[method-assign]
        self.mgr._activate_suspended_environment_unaudited = self._body("wake")  # type: ignore[method-assign]
        self.mgr._rebuild_environment_unaudited = self._rebuild_body  # type: ignore[method-assign]
        self.transitional: str | None = None  # status a parked bring-up has committed
        self.rebuilt_with: list[bool] = []

    def env(self) -> AgentEnvironment:
        env = _env(self.env_id, self.rows[self.env_id])
        env.last_activity_at = self.activity.get(self.env_id)
        self.db.track(env)
        return env

    @asynccontextmanager
    async def _recorded(self, call):
        """Record the call and its overlap with others; the first one parks on ``release``."""
        self.calls.append(call)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.entered.set()
        try:
            if self.release is not None and len(self.calls) == 1:
                await asyncio.wait_for(self.release.wait(), WAIT)
            yield
        finally:
            self.active -= 1

    def _body(self, kind):
        async def body(_db_session, environment, _agent, **_kwargs):
            if self.transitional and not self.calls:
                environment.status = self.transitional
                self.db.add(environment)
                self.db.commit()
            async with self._recorded(kind):
                outcome = self.outcomes.pop(0) if self.outcomes else "running"
                environment.status = outcome
                self.db.add(environment)
                self.db.commit()
                return outcome == "running"

        return body

    async def _rebuild_body(self, db_session, environment, agent, *, bring_up=False):
        self.rebuilt_with.append(bring_up)
        running = await self._body("rebuild")(db_session, environment, agent)
        return RebuildOutcome(was_running=running)

    async def user(self, operation, env):
        """The operation as the user's own request."""
        if operation == "suspend":
            return await self.mgr.suspend_environment(self.db, env)
        agent = () if operation == "stop" else (_agent(),)
        run = getattr(self.mgr, f"{operation}_environment")
        return await run(self.db, env, *agent, on_busy="cancel")

    async def delete(self, env):
        """What ``EnvironmentService.delete_environment`` does with the lock."""
        async with self.mgr.exclusive(self.db, env, "delete", on_busy="cancel"):
            async with self._recorded("delete"):
                del self.rows[self.env_id]

    async def _stop_container(self):
        self.status_at_stop.append(self.rows[self.env_id])
        async with self._recorded("stop"):
            if self.stop_error:
                raise self.stop_error

    async def start(self, env, **kw):
        return await self.mgr.start_environment(self.db, env, _agent(), **kw)

    async def wake(self, env, **kw):
        return await self.mgr.activate_suspended_environment(self.db, env, _agent(), **kw)

    async def restart(self, env, **kw):
        return await self.mgr.restart_environment(self.db, env, _agent(), **kw)

    async def suspend_if_due(self, env, still_due=lambda _env: True):
        return await self.mgr.suspend_environment(self.db, env, still_due=still_due)


@pytest.fixture
def emit():
    with (
        patch(OPEN_OPERATION, return_value=None),
        patch(
            "app.services.events.event_service.event_service.emit_event", AsyncMock()
        ) as emit_event,
    ):
        yield emit_event


async def _hold_first_then(rig: Rig, failed_attempts, first, second):
    """Run ``first`` (parked inside its bring-up), start ``second`` behind it, release."""
    rig.release = asyncio.Event()
    t1 = asyncio.create_task(first())
    await _wait_for(rig.entered)
    t2 = asyncio.create_task(second())
    await _wait_for(failed_attempts["event"])
    assert len(rig.calls) == 1
    rig.release.set()
    return await asyncio.wait_for(asyncio.gather(t1, t2), WAIT)


class TestLifecycleSerialization:
    def test_two_concurrent_wakes_bring_up_once(self, failed_attempts, emit):
        rig = Rig(status="suspended")
        e1, e2 = rig.env(), rig.env()

        async def main():
            return await _hold_first_then(
                rig, failed_attempts, lambda: rig.wake(e1), lambda: rig.wake(e2)
            )

        results = asyncio.run(main())
        assert results == [True, True]
        assert rig.calls == ["wake"]
        assert rig.max_active == 1
        assert e1.status == "running" and e2.status == "running"

    def test_wake_behind_start_does_not_bring_up_again(self, failed_attempts, emit):
        rig = Rig(status="stopped")
        e1, e2 = rig.env(), rig.env()

        async def main():
            return await _hold_first_then(
                rig, failed_attempts, lambda: rig.start(e1), lambda: rig.wake(e2)
            )

        assert asyncio.run(main()) == [True, True]
        assert rig.calls == ["start"]
        assert e2.status == "running"

    def test_reuse_start_behind_start_does_not_bring_up_again(self, failed_attempts, emit):
        rig = Rig(status="stopped")
        e1, e2 = rig.env(), rig.env()

        async def main():
            return await _hold_first_then(
                rig,
                failed_attempts,
                lambda: rig.start(e1),
                lambda: rig.start(e2, reuse_if_running=True),
            )

        assert asyncio.run(main()) == [True, True]
        assert rig.calls == ["start"]
        assert e2.status == "running"

    def test_default_start_behind_start_runs_its_own_after_first_finished(
        self, failed_attempts, emit
    ):
        rig = Rig(status="stopped")
        e1, e2 = rig.env(), rig.env()

        async def main():
            return await _hold_first_then(
                rig, failed_attempts, lambda: rig.start(e1), lambda: rig.start(e2)
            )

        assert asyncio.run(main()) == [True, True]
        assert rig.calls == ["start", "start"]
        assert rig.max_active == 1  # strictly one after the other

    def test_wake_behind_failed_bring_up_runs_its_own(self, failed_attempts, emit):
        rig = Rig(status="stopped")
        rig.outcomes = ["error", "running"]
        e1, e2 = rig.env(), rig.env()

        async def main():
            return await _hold_first_then(
                rig, failed_attempts, lambda: rig.start(e1), lambda: rig.wake(e2)
            )

        assert asyncio.run(main()) == [False, True]
        assert rig.calls == ["start", "wake"]
        assert e1.status == "error"
        assert e2.status == "running"


class TestReuse:
    def test_reuse_emits_environment_activated_and_bumps_activity(self, emit):
        rig = Rig(status="running")
        env = rig.env()
        env.last_activity_at = None

        assert asyncio.run(rig.wake(env)) is True
        assert rig.calls == []
        assert env.last_activity_at is not None
        emit.assert_awaited_once()
        kwargs = emit.await_args.kwargs
        assert kwargs["event_type"] == EventType.ENVIRONMENT_ACTIVATED
        assert kwargs["model_id"] == env.id
        assert kwargs["meta"]["environment_id"] == str(env.id)

    def test_reuse_with_emit_events_false_emits_nothing(self, emit):
        rig = Rig(status="running")
        env = rig.env()

        assert asyncio.run(rig.wake(env, emit_events=False)) is True
        assert rig.calls == []
        emit.assert_not_awaited()


class TestReuseAsksTheContainer:
    def test_wake_with_running_row_but_stopped_container_brings_up(self, emit):
        rig = Rig(status="running")
        rig.container_status = "stopped"
        env = rig.env()

        assert asyncio.run(rig.wake(env)) is True
        assert rig.calls == ["wake"]

    def test_reuse_start_with_running_row_but_stopped_container_brings_up(self, emit):
        rig = Rig(status="running")
        rig.container_status = "stopped"
        env = rig.env()

        assert asyncio.run(rig.start(env, reuse_if_running=True)) is True
        assert rig.calls == ["start"]

    def test_error_container_status_still_reuses(self, emit):
        rig = Rig(status="running")
        rig.container_status = "error"

        assert asyncio.run(rig.wake(rig.env())) is True
        assert asyncio.run(rig.start(rig.env(), reuse_if_running=True)) is True
        assert rig.calls == []
        rig.adapter.get_status.assert_awaited()

    def test_docker_error_while_building_the_adapter_still_reuses(self, emit):
        rig = Rig(status="running")
        rig.mgr.get_adapter = MagicMock(side_effect=RuntimeError("docker API: 500"))  # type: ignore[method-assign]

        assert asyncio.run(rig.wake(rig.env())) is True
        assert rig.calls == []


class TestWaitFailures:
    def test_timeout_writes_no_status_and_does_not_bring_up(self, failed_attempts, emit):
        rig = Rig(status="stopped")
        e2 = rig.env()

        async def main():
            holder_in, release = asyncio.Event(), asyncio.Event()

            async def holder():
                async with bring_up_lock(rig.env_id, "start"):
                    holder_in.set()
                    await release.wait()

            h = asyncio.create_task(holder())
            await asyncio.wait_for(holder_in.wait(), WAIT)
            with patch.object(lock_module, "BRING_UP_WAIT_TIMEOUT_SECONDS", 0.05):
                with pytest.raises(BringUpWaitTimeout):
                    await rig.wake(e2)
            release.set()
            await asyncio.wait_for(h, WAIT)

        asyncio.run(main())
        assert rig.calls == []
        assert rig.rows[rig.env_id] == "stopped"
        assert e2.status == "stopped"
        emit.assert_not_awaited()

    def test_row_deleted_while_waiting_raises_not_found(self, failed_attempts, emit):
        rig = Rig(status="stopped")
        e2 = rig.env()

        async def main():
            holder_in, release = asyncio.Event(), asyncio.Event()

            async def holder():
                async with bring_up_lock(rig.env_id, "start"):
                    holder_in.set()
                    await release.wait()

            h = asyncio.create_task(holder())
            await asyncio.wait_for(holder_in.wait(), WAIT)
            w = asyncio.create_task(rig.wake(e2))
            await _wait_for(failed_attempts["event"])
            del rig.rows[rig.env_id]  # deleted meanwhile
            release.set()
            with pytest.raises(EnvironmentNotFoundError):
                await asyncio.wait_for(w, WAIT)
            await asyncio.wait_for(h, WAIT)

        asyncio.run(main())
        assert rig.calls == []


def _idle(env: AgentEnvironment) -> bool:
    """The activity part of ``is_due_for_suspension``: never used counts as idle."""
    return env.last_activity_at is None


class TestStatusBeforeContainer:
    @pytest.mark.parametrize(
        ("operation", "status"), [("stop", "stopped"), ("suspend", "suspended")]
    )
    def test_status_is_committed_first_and_not_again(self, emit, operation, status):
        rig = Rig(status="running")
        run = getattr(rig.mgr, f"{operation}_environment")

        assert asyncio.run(run(rig.db, rig.env())) is True
        assert rig.status_at_stop == [status]
        assert rig.db.status_writes == [status]

    def test_a_later_status_survives_the_end_of_the_stop(self, emit):
        """Activate writes ``starting`` without the lock."""
        rig = Rig(status="running")

        async def main():
            rig.release = asyncio.Event()
            t = asyncio.create_task(rig.mgr.stop_environment(rig.db, rig.env()))
            await _wait_for(rig.entered)
            rig.rows[rig.env_id] = "starting"
            rig.release.set()
            await asyncio.wait_for(t, WAIT)

        asyncio.run(main())
        assert rig.rows[rig.env_id] == "starting"

    @pytest.mark.parametrize("operation", ["stop", "suspend"])
    def test_failed_container_stop_ends_in_error(self, emit, operation):
        rig = Rig(status="running")
        rig.stop_error = RuntimeError("compose timed out")
        run = getattr(rig.mgr, f"{operation}_environment")

        with pytest.raises(RuntimeError, match="compose timed out"):
            asyncio.run(run(rig.db, rig.env()))
        assert rig.rows[rig.env_id] == "error"

    def test_rebuilds_stop_leaves_the_status_alone(self, emit):
        rig = Rig(status="rebuilding")

        asyncio.run(
            rig.mgr._stop_environment_locked(rig.db, rig.env(), update_status=False)
        )
        assert rig.db.status_writes == []


class TestCancelledDuringTheContainerStop:
    """The daemon finishes a stop whose client was killed: nobody may start before."""

    @staticmethod
    def _slow_stop(rig):
        stopping, exited = asyncio.Event(), asyncio.Event()

        async def stop():
            stopping.set()
            await exited.wait()
            rig.calls.append("exited")

        rig.adapter.stop = AsyncMock(side_effect=stop)
        return stopping, exited

    @staticmethod
    async def _start_behind(rig, job, stopping, exited):
        """Cancel ``job`` again and again during its container stop, then start."""
        await asyncio.wait_for(stopping.wait(), WAIT)
        start = asyncio.create_task(rig.start(rig.env()))
        for _ in range(3):
            job.cancel()
            await asyncio.sleep(0.03)  # several polls of the start
            assert not job.done() and holder_kind(rig.env_id) is not None
        assert "exited" not in rig.calls and not start.done()
        exited.set()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert await start is True

    @pytest.mark.parametrize("operation", ["stop", "suspend"])
    def test_stop_or_suspend(self, emit, operation):
        rig = Rig(status="running")

        async def main():
            stopping, exited = self._slow_stop(rig)
            job = asyncio.create_task(rig.user(operation, rig.env()))
            await self._start_behind(rig, job, stopping, exited)

        asyncio.run(asyncio.wait_for(main(), WAIT))
        assert rig.calls == ["exited", "start"]
        assert rig.rows[rig.env_id] == "running"

    def test_bring_up_cancelled_again_while_it_is_settled(self, emit):
        rig = Rig(status="suspended")
        rig.transitional = "activating"

        async def main():
            rig.release = asyncio.Event()
            stopping, exited = self._slow_stop(rig)
            job = asyncio.create_task(rig.wake(rig.env()))
            await _wait_for(rig.entered)
            job.cancel()
            await self._start_behind(rig, job, stopping, exited)

        asyncio.run(asyncio.wait_for(main(), WAIT))
        assert rig.calls == ["wake", "exited", "start"]
        assert rig.rows[rig.env_id] == "running"

    def test_failed_stop_still_writes_error(self, emit):
        rig = Rig(status="running")

        async def main():
            stopping, fail = asyncio.Event(), asyncio.Event()

            async def stop():
                stopping.set()
                await fail.wait()
                raise RuntimeError("compose timed out")

            rig.adapter.stop = AsyncMock(side_effect=stop)
            job = asyncio.create_task(rig.user("stop", rig.env()))
            await asyncio.wait_for(stopping.wait(), WAIT)
            job.cancel()
            fail.set()
            with pytest.raises(asyncio.CancelledError):
                await job

        asyncio.run(asyncio.wait_for(main(), WAIT))
        assert rig.rows[rig.env_id] == "error"


class TestAutomaticSuspend:
    def test_wake_during_suspend_queues_then_brings_up(self, failed_attempts, emit):
        rig = Rig(status="running")
        e1 = rig.env()

        async def main():
            return await _hold_first_then(
                rig,
                failed_attempts,
                lambda: rig.suspend_if_due(e1),
                lambda: rig.wake(rig.env()),
            )

        # The container still answers while it stops: the wake must not reuse it.
        assert rig.container_status == "running"
        assert asyncio.run(main()) == [True, True]
        assert rig.calls == ["stop", "wake"]
        assert rig.max_active == 1
        assert rig.rows[rig.env_id] == "running"

    @pytest.mark.parametrize("operation", ["start", "wake"])
    def test_busy_environment_is_skipped_without_a_write(self, emit, operation):
        rig = Rig(status="stopped")

        async def main():
            rig.release = asyncio.Event()
            t = asyncio.create_task(getattr(rig, operation)(rig.env()))
            await _wait_for(rig.entered)
            with pytest.raises(EnvironmentBusy):
                await asyncio.wait_for(rig.suspend_if_due(rig.env()), WAIT)
            assert rig.db.status_writes == []
            rig.release.set()
            await asyncio.wait_for(t, WAIT)

        asyncio.run(main())
        assert rig.calls == [operation]
        assert rig.rows[rig.env_id] == "running"

    @pytest.mark.parametrize("status", ["stopped", "suspended", "error", "rebuilding"])
    def test_row_that_is_no_longer_running_is_left_alone(self, emit, status):
        rig = Rig(status="running")
        env = rig.env()
        rig.rows[rig.env_id] = status

        assert asyncio.run(rig.suspend_if_due(env)) is False
        assert rig.calls == []
        assert rig.rows[rig.env_id] == status

    @pytest.mark.parametrize(
        ("status", "request_it"),
        [
            pytest.param("running", lambda rig, env: rig.wake(env), id="reused-wake"),
            pytest.param("stopped", lambda rig, env: rig.start(env), id="start"),
            pytest.param(
                "running",
                lambda rig, env: rig.start(env, reuse_if_running=True),
                id="reused-start",
            ),
            pytest.param(
                "error",
                lambda rig, env: rig.restart(env, reuse_if_running=True),
                id="error-recovery",
            ),
            pytest.param(
                "running",
                lambda rig, env: rig.restart(env, reuse_if_running=True),
                id="reused-error-recovery",
            ),
        ],
    )
    def test_environment_just_brought_up_is_not_suspended(self, emit, status, request_it):
        """The use is on the row by the time the lock is free, not after it."""
        rig = Rig(status=status)
        stale = rig.env()  # what the suspender decided on
        assert _idle(stale)
        activity_at_release = []
        real_release = lock_module._release

        def release(env_id, holder):
            activity_at_release.append(rig.activity.get(env_id))
            real_release(env_id, holder)

        with patch.object(lock_module, "_release", release):
            assert asyncio.run(request_it(rig, rig.env())) is True
        assert len(activity_at_release) == 1 and activity_at_release[0] is not None

        calls = list(rig.calls)
        assert asyncio.run(rig.suspend_if_due(stale, _idle)) is False
        assert rig.calls == calls
        assert rig.rows[rig.env_id] == "running"

    def test_locked_start_does_not_count_as_use(self, emit):
        """A bundle update before an idle suspend must not keep the environment up."""
        rig = Rig(status="stopped")

        asyncio.run(rig.mgr._start_environment_locked(rig.db, rig.env(), _agent()))
        assert asyncio.run(rig.suspend_if_due(rig.env(), _idle)) is True
        assert rig.calls == ["start", "stop"]

    def test_suspend_in_a_scheduler_thread_against_a_wake_on_another_loop(
        self, failed_attempts, emit
    ):
        rig = Rig(status="running")
        e_suspend, e_wake = rig.env(), rig.env()
        stopping, may_exit = threading.Event(), threading.Event()
        result: dict = {}

        async def slow_stop():
            rig.calls.append("stop")
            stopping.set()
            await _wait_for(may_exit)

        rig.adapter.stop = AsyncMock(side_effect=slow_stop)

        def scheduler():
            result["suspended"] = asyncio.run(rig.suspend_if_due(e_suspend))

        async def main():
            t = threading.Thread(target=scheduler)
            t.start()
            await _wait_for(stopping)
            wake = asyncio.create_task(rig.wake(e_wake))
            await _wait_for(failed_attempts["event"])
            assert rig.calls == ["stop"]
            may_exit.set()
            assert await asyncio.wait_for(wake, WAIT) is True
            await asyncio.to_thread(t.join, WAIT)
            assert not t.is_alive()

        asyncio.run(main())
        assert result["suspended"] is True
        assert rig.calls == ["stop", "wake"]
        assert rig.rows[rig.env_id] == "running"


class TestRestart:
    def test_two_error_recoveries_restart_once(self, failed_attempts, emit):
        rig = Rig(status="error")
        e1, e2 = rig.env(), rig.env()

        async def main():
            return await _hold_first_then(
                rig,
                failed_attempts,
                lambda: rig.restart(e1, reuse_if_running=True),
                lambda: rig.restart(e2, reuse_if_running=True),
            )

        assert asyncio.run(main()) == [True, True]
        assert rig.calls == ["stop", "start"]
        assert rig.rows[rig.env_id] == "running"

    @pytest.mark.parametrize("operation", ["start", "wake"])
    @pytest.mark.parametrize("restart_first", [True, False])
    def test_automatic_restart_and_bring_up_do_not_overlap(
        self, failed_attempts, emit, operation, restart_first
    ):
        rig = Rig(status="running" if restart_first else "stopped")
        e1, e2 = rig.env(), rig.env()
        pair = [
            lambda env: rig.restart(env, only_if_running=True),
            lambda env: getattr(rig, operation)(env),
        ]
        first, second = pair if restart_first else reversed(pair)

        async def main():
            return await _hold_first_then(
                rig, failed_attempts, lambda: first(e1), lambda: second(e2)
            )

        assert asyncio.run(main()) == [True, True]
        # A wake behind the restart reuses it; a plain start runs its own.
        expected = {
            ("start", True): ["stop", "start", "start"],
            ("wake", True): ["stop", "start"],
            ("start", False): ["start", "stop", "start"],
            ("wake", False): ["wake", "stop", "start"],
        }
        assert rig.calls == expected[(operation, restart_first)]
        assert rig.max_active == 1
        assert rig.rows[rig.env_id] == "running"

    @pytest.mark.parametrize("status", ["stopped", "suspended", "error"])
    def test_only_if_running_leaves_an_environment_stopped_meanwhile(self, emit, status):
        rig = Rig(status="running")
        env = rig.env()
        rig.rows[rig.env_id] = status

        assert asyncio.run(rig.restart(env, only_if_running=True)) is False
        assert rig.calls == []
        assert rig.rows[rig.env_id] == status

    def test_failed_stop_aborts_the_recovery_and_frees_the_lock(self, emit):
        """A container that may still be exiting must not be started on."""
        rig = Rig(status="error")
        rig.stop_error = RuntimeError("compose timed out")

        with pytest.raises(RuntimeError, match="compose timed out"):
            asyncio.run(rig.restart(rig.env(), reuse_if_running=True))
        assert rig.calls == ["stop"]
        assert rig.rows[rig.env_id] == "error"
        assert holder_kind(rig.env_id) is None


class TestUserOperations:
    @pytest.mark.parametrize("operation", ["start", "wake"])
    @pytest.mark.parametrize("first", ["stop", "suspend", "rebuild", "restart"])
    def test_bring_up_behind_a_user_operation_does_not_overlap(
        self, failed_attempts, emit, first, operation
    ):
        rig = Rig(status="running")
        e1 = rig.env()

        async def main():
            return await _hold_first_then(
                rig,
                failed_attempts,
                lambda: rig.user(first, e1),
                lambda: getattr(rig, operation)(rig.env()),
            )

        assert asyncio.run(main())[1] is True
        assert rig.max_active == 1
        assert rig.rows[rig.env_id] == "running"

    def test_wake_behind_a_delete_gets_not_found(self, failed_attempts, emit):
        rig = Rig(status="running")
        e1, e2 = rig.env(), rig.env()

        async def main():
            rig.release = asyncio.Event()
            deleting = asyncio.create_task(rig.delete(e1))
            await _wait_for(rig.entered)
            waking = asyncio.create_task(rig.wake(e2))
            await _wait_for(failed_attempts["event"])
            rig.release.set()
            await deleting
            with pytest.raises(EnvironmentNotFoundError):
                await waking

        asyncio.run(asyncio.wait_for(main(), WAIT))
        assert rig.calls == ["delete"]

    @pytest.mark.parametrize(
        ("bring_up", "transitional"),
        [("start", "starting"), ("wake", "activating"), ("rebuild", "rebuilding")],
    )
    @pytest.mark.parametrize(
        ("operation", "calls", "status"),
        [("stop", ["stop"], "stopped"), ("suspend", ["stop"], "suspended")],
    )
    def test_stop_cancels_a_running_bring_up(
        self, emit, bring_up, transitional, operation, calls, status
    ):
        rig = Rig(status="stopped")
        rig.transitional = transitional

        async def main():
            rig.release = asyncio.Event()  # never set
            job = asyncio.create_task(
                rig.mgr.rebuild_environment(rig.db, rig.env(), _agent())
                if bring_up == "rebuild"
                else getattr(rig, bring_up)(rig.env())
            )
            await _wait_for(rig.entered)
            assert rig.rows[rig.env_id] == transitional
            assert await rig.user(operation, rig.env()) is True
            with pytest.raises(BringUpCancelled):
                await job

        asyncio.run(asyncio.wait_for(main(), WAIT))
        assert rig.calls == [bring_up, *calls]
        assert rig.max_active == 1
        assert rig.rows[rig.env_id] == status
        failed = [
            c for c in emit.await_args_list
            if c.kwargs["event_type"] == EventType.ENVIRONMENT_ACTIVATION_FAILED
        ]
        assert len(failed) == (bring_up == "wake")

    @pytest.mark.parametrize("bring_up", ["start", "wake"])
    @pytest.mark.parametrize("operation", ["rebuild", "restart"])
    def test_rebuild_cancels_a_bring_up_and_ends_running(self, emit, bring_up, operation):
        rig = Rig(status="suspended")
        rig.transitional = "activating"

        async def main():
            rig.release = asyncio.Event()
            job = asyncio.create_task(getattr(rig, bring_up)(rig.env()))
            await _wait_for(rig.entered)
            await rig.user(operation, rig.env())
            with pytest.raises(BringUpCancelled):
                await job

        asyncio.run(asyncio.wait_for(main(), WAIT))
        assert rig.max_active == 1
        assert rig.rows[rig.env_id] == "running"
        assert rig.activity[rig.env_id] is not None
        if operation == "rebuild":
            assert rig.rebuilt_with == [True]
        assert EventType.ENVIRONMENT_ACTIVATION_FAILED not in [
            c.kwargs["event_type"] for c in emit.await_args_list
        ]

    @pytest.mark.parametrize(
        ("bring_up", "transitional"),
        [("start", "starting"), ("wake", "activating"), ("rebuild", "rebuilding")],
    )
    def test_cancelled_caller_leaves_a_stopped_environment(self, emit, bring_up, transitional):
        """No canceller takes over, so the container is stopped too."""
        rig = Rig(status="stopped")
        rig.transitional = transitional

        async def main():
            rig.release = asyncio.Event()
            job = asyncio.create_task(
                rig.mgr.rebuild_environment(rig.db, rig.env(), _agent())
                if bring_up == "rebuild"
                else getattr(rig, bring_up)(rig.env())
            )
            await _wait_for(rig.entered)
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job

        asyncio.run(asyncio.wait_for(main(), WAIT))
        assert rig.rows[rig.env_id] == "stopped"
        assert rig.calls == [bring_up, "stop"]
        assert holder_kind(rig.env_id) is None

    def test_bring_up_cancelled_by_a_closed_stream_is_settled(self, emit):
        """An anyio scope re-cancels its task on every await; the cleanup is shielded."""
        rig = Rig(status="suspended")
        rig.transitional = "activating"

        async def main():
            rig.release = asyncio.Event()
            async with anyio.create_task_group() as tg:
                tg.start_soon(rig.wake, rig.env())
                await _wait_for(rig.entered)
                tg.cancel_scope.cancel()

        asyncio.run(asyncio.wait_for(main(), WAIT))
        assert rig.rows[rig.env_id] == "stopped"
        assert rig.calls == ["wake", "stop"]

    @pytest.mark.parametrize("critical_before", [False, True])
    def test_critical_state_of_the_cancelled_setup_is_cleared(self, emit, critical_before):
        rig = Rig(status="suspended")
        env = rig.env()
        env.critical_state = critical_before

        async def failing_setup(_db, environment, _agent, **_kwargs):
            environment.critical_state = True
            rig.entered.set()
            await asyncio.Event().wait()

        rig.mgr._activate_suspended_environment_unaudited = failing_setup  # type: ignore[method-assign]

        async def main():
            job = asyncio.create_task(rig.wake(env))
            await _wait_for(rig.entered)
            await rig.user("stop", rig.env())
            with pytest.raises(BringUpCancelled):
                await job

        with patch(
            "app.services.environments.env_audit.writer.EnvAuditWriter.record_step"
        ):
            asyncio.run(asyncio.wait_for(main(), WAIT))
        assert env.critical_state is critical_before

    def test_audit_context_reaches_the_operation_and_does_not_leak_back(self, emit):
        rig = Rig(status="suspended")
        seen = []

        async def body(_db, _environment, _agent, **_kwargs):
            seen.append(current_env_action())
            return True

        rig.mgr._activate_suspended_environment_unaudited = body  # type: ignore[method-assign]

        async def main():
            with env_action_context(trigger="owner_ui"):
                before = current_env_action()
                await rig.wake(rig.env())
                assert current_env_action() is before

        log_id = uuid.uuid4()
        writer = "app.services.environments.env_audit.writer.EnvAuditWriter"
        with (
            patch(OPEN_OPERATION, return_value=log_id),
            patch(f"{writer}.finish_operation"),
            patch("app.services.environments.env_audit.operation._schedule_window_capture"),
        ):
            asyncio.run(asyncio.wait_for(main(), WAIT))
        assert seen[0].trigger == "owner_ui"
        assert seen[0].open_operation.id == log_id


class TestParkedSessions:
    SERVICE = "app.services.sessions.session_service.SessionService"

    @pytest.mark.parametrize("operation", ["stop", "suspend"])
    def test_stop_unparks_the_sessions_parked_before_it(self, emit, operation):
        rig = Rig(status="running")
        before = {uuid.uuid4(): 1}
        rig.db.parked = list(before.items())
        holders = []

        with (
            patch(f"{self.SERVICE}.unpark_sessions", AsyncMock()) as unpark,
            patch(
                f"{self.SERVICE}.resume_parked_sessions",
                side_effect=lambda _db, env_id: holders.append(holder_kind(env_id)),
            ),
        ):
            asyncio.run(rig.user(operation, rig.env()))
        unpark.assert_awaited_once_with(rig.db, before)
        assert holders == [None]  # for those parked meanwhile, after the release

    def test_automatic_stop_leaves_them_parked(self, emit):
        rig = Rig(status="running")
        rig.db.parked = [(uuid.uuid4(), 1)]

        with (
            patch(f"{self.SERVICE}.unpark_sessions", AsyncMock()) as unpark,
            patch(f"{self.SERVICE}.resume_parked_sessions") as resume,
        ):
            asyncio.run(rig.suspend_if_due(rig.env()))
            asyncio.run(rig.mgr.stop_environment(rig.db, rig.env()))
        assert rig.calls == ["stop", "stop"]
        unpark.assert_not_awaited()
        resume.assert_not_called()

    @pytest.mark.parametrize("outcome", ["running", "suspended"])
    def test_rebuild_that_stays_down_resumes_them_after_the_release(self, emit, outcome):
        rig = Rig(status="suspended")
        rig.outcomes = [outcome]
        holders = []

        with patch(
            f"{self.SERVICE}.resume_parked_sessions",
            side_effect=lambda _db, env_id: holders.append(holder_kind(env_id)),
        ):
            asyncio.run(rig.user("rebuild", rig.env()))
        assert holders == ([None] if outcome == "suspended" else [])


# ------------------------------------------------------- multi-step operations


class TestMultiStepOperations:
    @pytest.mark.parametrize("status, stopped", [("running", True), ("suspended", False)])
    def test_stop_only_if_running(self, emit, status, stopped):
        rig = Rig(status=status)
        result = asyncio.run(
            rig.mgr.stop_environment(rig.db, rig.env(), only_if_running=True)
        )
        assert result is stopped
        assert rig.rows[rig.env_id] == ("stopped" if stopped else status)
        assert rig.calls == (["stop"] if stopped else [])

    def test_stop_that_is_no_longer_wanted(self, emit):
        rig = Rig(status="running")

        def still_wanted():
            assert holder_kind(rig.env_id) == "stop"
            return False

        assert not asyncio.run(
            rig.mgr.stop_environment(rig.db, rig.env(), still_wanted=still_wanted)
        )
        assert rig.calls == []

    def test_wake_tells_who_brought_the_environment_up(self, emit):
        rig = Rig(status="suspended")

        async def main():
            assert await rig.mgr.wake_environment(rig.db, rig.env(), _agent()) is True
            assert await rig.mgr.wake_environment(rig.db, rig.env(), _agent()) is False

        asyncio.run(main())
        assert rig.calls == ["wake"]

    def test_stop_waits_for_the_workspace_copy_and_prevents_the_start(
        self, failed_attempts, emit
    ):
        """Switches end to end: tests/api/agent_environments/test_workspace_switch.py"""
        rig = Rig(status="stopped")

        async def main():
            copying, finish = asyncio.Event(), asyncio.Event()

            async def take_over(_db, _environment, _switch):
                assert holder_kind(rig.env_id) == "start"
                copying.set()
                await asyncio.wait_for(finish.wait(), WAIT)
                rig.calls.append("copied")
                return True

            rig.mgr._take_over_workspace_locked = take_over  # type: ignore[method-assign]
            start = asyncio.create_task(rig.start(rig.env(), switch=MagicMock()))
            await asyncio.wait_for(copying.wait(), WAIT)
            stop = asyncio.create_task(rig.user("stop", rig.env()))
            await _wait_for(failed_attempts["event"])
            assert rig.calls == []
            finish.set()
            with pytest.raises(BringUpCancelled):
                await asyncio.wait_for(start, WAIT)
            await asyncio.wait_for(stop, WAIT)

        asyncio.run(main())
        assert rig.calls == ["copied", "stop"]
        assert rig.rows[rig.env_id] == "stopped"

    @pytest.mark.parametrize("kind", ["update", "wake"])
    def test_discard_outlasts_an_update_and_cancels_a_bring_up(
        self, failed_attempts, emit, kind
    ):
        """The row is gone; whoever still holds the lock could start the container."""
        rig = Rig()
        discarded = []

        async def delete_instance(stand_in):
            assert holder_kind(rig.env_id) == "delete"
            discarded.append(stand_in.id)

        rig.mgr._delete_environment_instance_locked = delete_instance  # type: ignore[method-assign]

        async def main():
            h = CancellableHolder(rig.env_id, kind)
            holder = asyncio.create_task(h.run())
            await _wait_for(h.running)
            discard = asyncio.create_task(
                rig.mgr.discard_instance(rig.env_id, on_busy="cancel")
            )
            if kind == "update":
                # Past the short wait: more attempts than fit into it.
                async with asyncio.timeout(WAIT):
                    while failed_attempts["count"] < 10:
                        await asyncio.sleep(0.005)
                assert discarded == [] and not discard.done()
                h.finish.set()
                await asyncio.wait_for(holder, WAIT)
            else:
                with pytest.raises(BringUpCancelled):
                    await asyncio.wait_for(holder, WAIT)
            await asyncio.wait_for(discard, WAIT)

        with patch.object(lock_module, "UNCANCELLABLE_WAIT_TIMEOUT_SECONDS", 0.02):
            asyncio.run(main())
        assert discarded == [rig.env_id]


class TestUseHolds:
    """CLI requests hold an environment (``use_holds``); suspends honour that."""

    @pytest.fixture(autouse=True)
    def _clean_holds(self):
        from app.services.environments import use_holds

        yield
        with use_holds._guard:
            use_holds._holds.clear()
            use_holds._claims.clear()

    def test_automatic_suspend_refused_by_a_hold_writes_nothing(self, emit):
        from app.services.environments import use_holds

        rig = Rig(status="running")
        hold = use_holds.take(rig.env_id, "exec", 60)
        with patch(OPEN_OPERATION, return_value=None) as open_operation:
            assert asyncio.run(rig.suspend_if_due(rig.env())) is False
        assert open_operation.call_count == 0  # no audit row
        assert rig.calls == []  # the container was not stopped
        assert rig.db.status_writes == []
        assert rig.rows[rig.env_id] == "running"
        assert use_holds.suspend_claimed(rig.env_id) is False
        hold.release()

    def test_user_suspend_ignores_a_hold(self, emit):
        from app.services.environments import use_holds

        rig = Rig(status="running")
        hold = use_holds.take(rig.env_id, "exec", 60)
        assert asyncio.run(rig.user("suspend", rig.env())) is True
        assert rig.rows[rig.env_id] == "suspended"
        hold.release()

    def test_automatic_suspend_goes_ahead_once_the_hold_is_released(self, emit):
        from app.services.environments import use_holds

        rig = Rig(status="running")
        hold = use_holds.take(rig.env_id, "transfer", 60)
        assert asyncio.run(rig.suspend_if_due(rig.env())) is False
        hold.release()
        assert asyncio.run(rig.suspend_if_due(rig.env())) is True
        assert rig.rows[rig.env_id] == "suspended"

    def test_refresh_after_the_claim_sees_activity_recorded_meanwhile(self, emit):
        """A request that began and ended between the due check and the lock is seen."""
        from app.services.environments import use_holds

        rig = Rig(status="running")
        stale = rig.env()
        assert _idle(stale)
        # The request ends (activity recorded, hold released) before the suspend
        # reads the row again.
        rig.activity[rig.env_id] = "now"
        hold = use_holds.take(rig.env_id, "exec", 60)
        hold.release()
        assert asyncio.run(rig.suspend_if_due(stale, _idle)) is False
        assert rig.calls == []
        assert rig.rows[rig.env_id] == "running"

    def test_user_suspend_claims_before_it_has_the_lock(self, failed_attempts, emit):
        from app.services.environments import use_holds

        rig = Rig(status="running")
        seen: dict = {}

        async def main():
            # A start holds the lock; the user's suspend waits behind it.
            rig.release = asyncio.Event()
            start = asyncio.create_task(rig.mgr.start_environment(rig.db, rig.env(), _agent()))
            await _wait_for(rig.entered)
            suspend = asyncio.create_task(rig.user("suspend", rig.env()))
            await _wait_for(failed_attempts["event"])
            seen["claimed_while_waiting"] = use_holds.suspend_claimed(rig.env_id)
            rig.release.set()
            # The user's suspend cancels the start it waited behind.
            await asyncio.wait_for(
                asyncio.gather(start, suspend, return_exceptions=True), WAIT
            )

        asyncio.run(main())
        assert seen["claimed_while_waiting"] is True
        assert use_holds.suspend_claimed(rig.env_id) is False
        assert rig.rows[rig.env_id] == "suspended"
        # An exec arriving afterwards reads "suspended" and wakes it.
        assert asyncio.run(rig.wake(rig.env())) is True
        assert rig.rows[rig.env_id] == "running"
        assert rig.calls[-1] == "wake"

    def test_claim_ends_when_the_suspend_is_busy(self, failed_attempts, emit):
        from app.services.environments import use_holds

        rig = Rig(status="stopped")

        async def main():
            rig.release = asyncio.Event()
            t = asyncio.create_task(rig.start(rig.env()))
            await _wait_for(rig.entered)
            with pytest.raises(EnvironmentBusy):
                await asyncio.wait_for(rig.suspend_if_due(rig.env()), WAIT)
            assert use_holds.suspend_claimed(rig.env_id) is False
            rig.release.set()
            await asyncio.wait_for(t, WAIT)

        asyncio.run(main())
