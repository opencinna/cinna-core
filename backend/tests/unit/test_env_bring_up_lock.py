"""
Unit tests: per-environment bring-up lock and its use in the lifecycle manager.

``bring_up_lock`` serializes start and wake of one environment across threads and
event loops. ``start_environment`` / ``activate_suspended_environment`` take it,
re-read the row, and skip a second bring-up when another one already made the
environment ``running`` (wake always, start only with ``reuse_if_running``).

No database, no Docker: the ``_..._unaudited`` bodies are stubbed and the DB
session is a small fake whose ``refresh`` copies the "row" status onto the
object. Waits are bounded and synchronized on events, never on sleeps.

Run: docker compose exec -T backend timeout 90 python -m pytest tests/unit/test_env_bring_up_lock.py -q
"""

import asyncio
import threading
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import InvalidRequestError

from app.models import AgentEnvironment
from app.models.events.event import EventType
from app.services.environments import bring_up_lock as lock_module
from app.services.environments.bring_up_lock import BringUpWaitTimeout, bring_up_lock
from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager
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

    def wrapper(env_id):
        ok = real(env_id)
        if not ok:
            state["count"] += 1
            state["event"].set()
        return ok

    with patch.object(lock_module, "_try_acquire", wrapper):
        yield state


@pytest.fixture(autouse=True)
def _clean_registry():
    yield
    assert lock_module._held == set(), "a test leaked a held bring-up lock"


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
                async with bring_up_lock(env_id):
                    order.append("holder-in")
                    holder_in.set()
                    await release.wait()
                    order.append("holder-out")

            async def waiter():
                async with bring_up_lock(env_id):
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
                async with bring_up_lock(env_id):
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
            async with bring_up_lock(env_id):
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
                async with bring_up_lock(env_id):
                    holder_in.set()
                    await release.wait()

            async def waiter():
                async with bring_up_lock(env_id):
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
            async with bring_up_lock(env_id):
                pass

        asyncio.run(main())

    def test_cancelled_holder_releases(self):
        env_id = uuid.uuid4()

        async def main():
            holder_in = asyncio.Event()

            async def holder():
                async with bring_up_lock(env_id):
                    holder_in.set()
                    await asyncio.Event().wait()

            h = asyncio.create_task(holder())
            await asyncio.wait_for(holder_in.wait(), WAIT)
            h.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(h, WAIT)
            assert env_id not in lock_module._held
            async with bring_up_lock(env_id):
                pass

        asyncio.run(main())

    def test_failing_holder_releases(self):
        env_id = uuid.uuid4()

        async def main():
            with pytest.raises(ValueError):
                async with bring_up_lock(env_id):
                    raise ValueError("bring-up failed")
            assert env_id not in lock_module._held
            async with bring_up_lock(env_id):
                pass

        asyncio.run(main())

    def test_timeout_raises_and_keeps_holders_lock(self, failed_attempts):
        env_id = uuid.uuid4()

        async def main():
            holder_in, release = asyncio.Event(), asyncio.Event()

            async def holder():
                async with bring_up_lock(env_id):
                    holder_in.set()
                    await release.wait()

            h = asyncio.create_task(holder())
            await asyncio.wait_for(holder_in.wait(), WAIT)
            with patch.object(lock_module, "BRING_UP_WAIT_TIMEOUT_SECONDS", 0.05):
                with pytest.raises(BringUpWaitTimeout):
                    async with bring_up_lock(env_id):
                        pytest.fail("must not acquire")
            assert failed_attempts["count"] >= 1
            assert env_id in lock_module._held  # the timed-out waiter did not release it
            release.set()
            await asyncio.wait_for(h, WAIT)
            assert env_id not in lock_module._held

        asyncio.run(main())


# ------------------------------------------------------ the lifecycle manager


class FakeDB:
    """Stands in for the SQLModel session; ``rows`` is the shared "table"."""

    def __init__(self, rows: dict):
        self.rows = rows
        self.commits = 0

    def add(self, obj):
        pass

    def commit(self):
        self.commits += 1

    def refresh(self, env):
        if env.id not in self.rows:
            raise InvalidRequestError("Could not refresh instance")
        env.status = self.rows[env.id]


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
    """A manager whose start/wake bodies are scripted and recorded."""

    def __init__(self, env_id=None, status="stopped"):
        self.env_id = env_id or uuid.uuid4()
        self.rows = {self.env_id: status}
        self.db = FakeDB(self.rows)
        self.calls: list[str] = []
        self.active = 0
        self.max_active = 0
        self.entered = threading.Event()
        self.release: asyncio.Event | None = None  # set inside the running loop
        self.outcomes: list[str] = []  # per bring-up: "running" or "error"
        self.container_status = "running"  # what the adapter's get_status() reports
        adapter = MagicMock()
        adapter.get_status = AsyncMock(side_effect=lambda: self.container_status)
        self.adapter = adapter
        self.mgr = EnvironmentLifecycleManager()
        self.mgr.get_adapter = lambda environment: self.adapter  # type: ignore[method-assign]
        self.mgr._start_environment_unaudited = self._body("start")  # type: ignore[method-assign]
        self.mgr._activate_suspended_environment_unaudited = self._body("wake")  # type: ignore[method-assign]

    def env(self) -> AgentEnvironment:
        return _env(self.env_id, self.rows[self.env_id])

    def _body(self, kind):
        async def body(_db_session, environment, _agent, **_kwargs):
            self.calls.append(kind)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.entered.set()
            try:
                if self.release is not None and len(self.calls) == 1:
                    await asyncio.wait_for(self.release.wait(), WAIT)
                outcome = self.outcomes.pop(0) if self.outcomes else "running"
                self.rows[self.env_id] = outcome
                environment.status = outcome
                return outcome == "running"
            finally:
                self.active -= 1

        return body

    async def start(self, env, **kw):
        return await self.mgr.start_environment(self.db, env, _agent(), **kw)

    async def wake(self, env, **kw):
        return await self.mgr.activate_suspended_environment(self.db, env, _agent(), **kw)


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


class TestWaitFailures:
    def test_timeout_writes_no_status_and_does_not_bring_up(self, failed_attempts, emit):
        rig = Rig(status="stopped")
        e2 = rig.env()

        async def main():
            holder_in, release = asyncio.Event(), asyncio.Event()

            async def holder():
                async with bring_up_lock(rig.env_id):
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
                async with bring_up_lock(rig.env_id):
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
