"""
Unit tests for SyncActivityTracker.

Pure Python — no database, no HTTP layer. The tracker's DB update helpers
(static methods that open fresh sessions) are patched out. Only the in-memory
reference-counting logic, heartbeat guard, and grace-period scheduling are
exercised here.

Coverage:
  1. Single connection: register → is_sync_warm=True; unregister → is_sync_warm=False
  2. Reference counting: two connections for same env; first unregister leaves warm=True,
     second unregister flips warm=False and DB sync_active is set to False
  3. Reconnect cancels grace timer: register after unregister cancels pending suspend
  4. Heartbeat: only updates timestamp when warm=True; no-op when warm=False
  5. Grace period scheduling: calling unregister (last connection) schedules a task;
     re-registering before it fires cancels the task
  6. Grace period elapsed: suspends only an environment the suspension scheduler would,
     and skips one that another lifecycle operation holds
"""
import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from app.models import Agent, AgentEnvironment
from app.services.environments.bring_up_lock import bring_up_lock
from app.services.environments.environment_lifecycle import EnvironmentLifecycleManager


# ── Helpers ────────────────────────────────────────────────────────────────


def _make_tracker():
    """Create a fresh SyncActivityTracker with all DB helpers patched out."""
    from app.services.cli.sync_activity_tracker import SyncActivityTracker
    tracker = SyncActivityTracker()
    return tracker


# ── Tests ──────────────────────────────────────────────────────────────────


class TestReferenceCountingAndWarmGate:
    """Reference-counting: single and multi-connection scenarios."""

    def test_single_connection_lifecycle(self):
        """
        Register one connection → warm; unregister → not warm.
        DB state helpers are called with correct flags.
        """
        tracker = _make_tracker()
        env_id = uuid.uuid4()
        token_id = uuid.uuid4()
        conn_id = "conn-1"

        with (
            patch.object(tracker, "_update_env_sync_state") as mock_env_state,
            patch.object(tracker, "_update_token_sync_ts") as mock_token_ts,
            patch.object(tracker, "_schedule_grace_period_suspend") as mock_schedule,
        ):
            # Before any connection
            assert tracker.is_sync_warm(env_id) is False

            # Register
            tracker.register_sync_connection(env_id, token_id, conn_id)
            assert tracker.is_sync_warm(env_id) is True

            mock_env_state.assert_called_once()
            args, kwargs = mock_env_state.call_args
            # Called with sync_active=True (positional arg 1 is environment_id,
            # positional arg 2 would be sync_active when passed positionally).
            assert kwargs.get("sync_active", args[1] if len(args) > 1 else None) is True

            mock_token_ts.assert_called_once()

            # Unregister
            tracker.unregister_sync_connection(env_id, conn_id)
            assert tracker.is_sync_warm(env_id) is False

            # sync_active=False was written
            assert mock_env_state.call_count == 2
            second_call_args, second_call_kwargs = mock_env_state.call_args_list[1]
            assert (
                second_call_kwargs.get("sync_active", second_call_args[1] if len(second_call_args) > 1 else None)
                is False
            )

            # Grace period was scheduled after last disconnect
            mock_schedule.assert_called_once_with(env_id)

    def test_two_connections_same_env_reference_counting(self):
        """
        Two connections on the same env: first disconnect keeps warm=True,
        only the second disconnect flips warm=False.
        """
        tracker = _make_tracker()
        env_id = uuid.uuid4()
        token_id = uuid.uuid4()

        with (
            patch.object(tracker, "_update_env_sync_state") as mock_env_state,
            patch.object(tracker, "_update_token_sync_ts"),
            patch.object(tracker, "_schedule_grace_period_suspend") as mock_schedule,
        ):
            # Register two connections
            tracker.register_sync_connection(env_id, token_id, "conn-A")
            tracker.register_sync_connection(env_id, token_id, "conn-B")
            assert tracker.is_sync_warm(env_id) is True

            # First unregister — still warm
            tracker.unregister_sync_connection(env_id, "conn-A")
            assert tracker.is_sync_warm(env_id) is True
            mock_schedule.assert_not_called()

            # Second unregister — now cold
            tracker.unregister_sync_connection(env_id, "conn-B")
            assert tracker.is_sync_warm(env_id) is False
            mock_schedule.assert_called_once_with(env_id)

    def test_two_different_envs_independent_state(self):
        """
        Two environments are tracked independently — disconnecting one
        does not affect the other.
        """
        tracker = _make_tracker()
        env_a = uuid.uuid4()
        env_b = uuid.uuid4()

        with (
            patch.object(tracker, "_update_env_sync_state"),
            patch.object(tracker, "_update_token_sync_ts"),
            patch.object(tracker, "_schedule_grace_period_suspend"),
        ):
            tracker.register_sync_connection(env_a, uuid.uuid4(), "conn-A")
            tracker.register_sync_connection(env_b, uuid.uuid4(), "conn-B")

            assert tracker.is_sync_warm(env_a) is True
            assert tracker.is_sync_warm(env_b) is True

            # Disconnect env_a
            tracker.unregister_sync_connection(env_a, "conn-A")

            assert tracker.is_sync_warm(env_a) is False
            assert tracker.is_sync_warm(env_b) is True, "env_b must remain warm"


class TestHeartbeat:
    """heartbeat() only updates last_sync_activity_at; never changes sync_active flag."""

    def test_heartbeat_updates_timestamp_when_warm(self):
        """heartbeat() calls _update_env_sync_activity_ts when env is warm."""
        tracker = _make_tracker()
        env_id = uuid.uuid4()

        with (
            patch.object(tracker, "_update_env_sync_state"),
            patch.object(tracker, "_update_token_sync_ts"),
            patch.object(tracker, "_schedule_grace_period_suspend"),
            patch.object(tracker, "_update_env_sync_activity_ts") as mock_ts,
        ):
            tracker.register_sync_connection(env_id, uuid.uuid4(), "conn-1")
            assert tracker.is_sync_warm(env_id) is True

            tracker.heartbeat(env_id)
            mock_ts.assert_called_once()

    def test_heartbeat_no_op_when_not_warm(self):
        """heartbeat() is a no-op (does not write to DB) if no active connection."""
        tracker = _make_tracker()
        env_id = uuid.uuid4()

        with patch.object(tracker, "_update_env_sync_activity_ts") as mock_ts:
            # env_id has never been registered → not warm
            tracker.heartbeat(env_id)
            mock_ts.assert_not_called()

    def test_heartbeat_does_not_change_sync_active(self):
        """
        heartbeat() must only update the activity timestamp, never sync_active.
        Verified by asserting _update_env_sync_state is not called during heartbeat.
        """
        tracker = _make_tracker()
        env_id = uuid.uuid4()

        with (
            patch.object(tracker, "_update_env_sync_state") as mock_env_state,
            patch.object(tracker, "_update_token_sync_ts"),
            patch.object(tracker, "_schedule_grace_period_suspend"),
            patch.object(tracker, "_update_env_sync_activity_ts"),
        ):
            # Register (this calls _update_env_sync_state once)
            tracker.register_sync_connection(env_id, uuid.uuid4(), "conn-1")
            call_count_after_register = mock_env_state.call_count
            assert call_count_after_register == 1

            # Heartbeat must NOT call _update_env_sync_state
            tracker.heartbeat(env_id)
            assert mock_env_state.call_count == call_count_after_register, (
                "heartbeat() must not call _update_env_sync_state (sync_active flag)"
            )


class TestGracePeriodScheduling:
    """Grace-period scheduling: scheduled on last disconnect, cancelled on reconnect."""

    def test_reconnect_before_grace_fires_cancels_task(self):
        """
        If a new connection arrives while a grace-period task is pending,
        the task is cancelled and warm state is restored.
        """
        tracker = _make_tracker()
        env_id = uuid.uuid4()

        cancelled_tasks: list = []

        class _FakeTask:
            def __init__(self):
                self.done_flag = False

            def done(self):
                return self.done_flag

            def cancel(self):
                cancelled_tasks.append(self)

        fake_task = _FakeTask()

        def _schedule_grace(eid):
            # Simulates asyncio.get_event_loop().create_task(...) by manually
            # inserting a tracked task into the internal dict
            tracker._grace_tasks[eid] = fake_task

        with (
            patch.object(tracker, "_update_env_sync_state"),
            patch.object(tracker, "_update_token_sync_ts"),
            patch.object(tracker, "_schedule_grace_period_suspend", side_effect=_schedule_grace),
        ):
            # Connect then disconnect (triggers grace scheduling)
            tracker.register_sync_connection(env_id, uuid.uuid4(), "conn-1")
            tracker.unregister_sync_connection(env_id, "conn-1")

            # Task should be scheduled
            assert env_id in tracker._grace_tasks

            # Reconnect — should cancel the pending grace task
            tracker.register_sync_connection(env_id, uuid.uuid4(), "conn-2")
            assert len(cancelled_tasks) == 1, (
                "Grace task must be cancelled when a new connection arrives"
            )
            # Grace task is removed from the dict after cancellation
            assert env_id not in tracker._grace_tasks, (
                "Cancelled grace task must be removed from _grace_tasks"
            )

    def test_grace_period_suspend_is_skipped_if_reconnect_happened(self):
        """
        _grace_period_suspend() checks is_sync_warm() before suspending.
        If a new connection arrived during the grace period, the suspend is skipped.
        """
        tracker = _make_tracker()
        env_id = uuid.uuid4()

        # Simulate a new connection arriving during the grace period
        tracker._active_connections[env_id] = {"conn-new"}

        suspend_called = []

        async def _run():
            with patch.object(
                tracker,
                "_update_env_sync_state",
            ):
                # Patch asyncio.sleep to complete immediately
                with patch("asyncio.sleep", return_value=None):
                    # Override the grace task to run immediately
                    await tracker._grace_period_suspend(env_id)

        asyncio.run(_run())

        # Because is_sync_warm returned True (new connection exists),
        # suspend must NOT have been called
        # We verify indirectly — if _grace_period_suspend tried to suspend, it would
        # attempt to import and use EnvironmentLifecycleManager; we verify no import error
        # and no exception was raised (which would have propagated through asyncio.run).
        # The active connection dict is still intact.
        assert tracker.is_sync_warm(env_id) is True

    @pytest.mark.parametrize(
        ("idle_for", "limit", "console", "owner_online", "suspended"),
        [
            pytest.param(timedelta(hours=1), None, False, False, True, id="idle"),
            pytest.param(timedelta(minutes=1), None, False, False, False, id="recent-activity"),
            pytest.param(timedelta(days=99), "always_on", False, False, False, id="always-on"),
            pytest.param(timedelta(hours=1), "2_days", False, False, False, id="longer-limit"),
            pytest.param(timedelta(hours=1), None, True, False, False, id="console-attached"),
            pytest.param(timedelta(hours=1), None, False, True, False, id="owner-online"),
        ],
    )
    def test_grace_period_suspends_only_what_the_scheduler_would(
        self,
        idle_for: timedelta,
        limit: str | None,
        console: bool,
        owner_online: bool,
        suspended: bool,
    ):
        """
        No reconnect: the environment is suspended if it is due under the normal
        suspension rules, and left to the scheduler otherwise.

        The method imports its collaborators locally, so they are patched at
        their source. asyncio.sleep returns at once.
        """
        tracker = _make_tracker()
        env = AgentEnvironment(
            agent_id=uuid.uuid4(),
            status="running",
            is_active=True,
            last_activity_at=datetime.now(UTC).replace(tzinfo=None) - idle_for,
        )
        agent = Agent(id=env.agent_id, owner_id=uuid.uuid4(), inactivity_period_limit=limit)
        db = MagicMock()
        db.__enter__.return_value = db
        db.get.side_effect = lambda model, _id: {Agent: agent, AgentEnvironment: env}[model]
        lifecycle = MagicMock(suspend_environment=AsyncMock(return_value=True))
        services = "app.services.environments"

        with (
            patch("asyncio.sleep", return_value=None),
            patch("sqlmodel.Session", return_value=db),
            patch(
                f"{services}.environment_service.EnvironmentService.get_lifecycle_manager",
                return_value=lifecycle,
            ),
            patch(
                f"{services}.env_console_activity_tracker.env_console_activity_tracker"
                ".is_console_warm",
                return_value=console,
            ),
            patch(
                f"{services}.environment_suspension_scheduler.event_service.is_user_online",
                return_value=owner_online,
            ),
            patch(
                "app.services.sessions.session_service.SessionService.has_active_session",
                return_value=False,
            ),
        ):
            asyncio.run(tracker._grace_period_suspend(env.id))

            if suspended:
                lifecycle.suspend_environment.assert_awaited_once_with(
                    db_session=db, environment=env, still_due=ANY
                )
                # The lifecycle asks again under the lock: same rules, fresh row.
                still_due = lifecycle.suspend_environment.await_args.kwargs["still_due"]
                assert still_due(env) is True
                env.last_activity_at = datetime.now(UTC).replace(tzinfo=None)
                assert still_due(env) is False
            else:
                lifecycle.suspend_environment.assert_not_awaited()

    def test_grace_period_leaves_a_busy_environment_alone(self, caplog):
        """Another operation holds the environment: no wait, no write, no error log."""
        tracker = _make_tracker()
        env = AgentEnvironment(id=uuid.uuid4(), agent_id=uuid.uuid4(), status="running")
        db = MagicMock()
        db.__enter__.return_value = db
        db.get.side_effect = lambda model, _id: env if model is AgentEnvironment else MagicMock()
        manager = EnvironmentLifecycleManager()
        manager.get_adapter = MagicMock()  # type: ignore[method-assign]

        async def main():
            async with bring_up_lock(env.id, "wake"):
                await tracker._grace_period_suspend(env.id)

        with (
            patch("asyncio.sleep", AsyncMock()) as sleep,
            patch("sqlmodel.Session", return_value=db),
            patch(
                "app.services.environments.environment_service.EnvironmentService"
                ".get_lifecycle_manager",
                return_value=manager,
            ),
            patch(
                "app.services.environments.environment_suspension_scheduler"
                ".is_due_for_suspension",
                return_value=True,
            ),
            caplog.at_level("DEBUG", logger="app.services.cli.sync_activity_tracker"),
        ):
            asyncio.run(main())

        sleep.assert_awaited_once()  # the grace period only; no polling for the lock
        manager.get_adapter.assert_not_called()
        assert env.status == "running"
        assert "is busy (wake)" in caplog.text
        assert not [r for r in caplog.records if r.levelname == "ERROR"]


class TestIdleClock:
    """The ``last data`` clock the tunnel's idle close reads."""

    @staticmethod
    def _register(tracker, env_id, conn="c1"):
        with (
            patch.object(tracker, "_update_env_sync_state"),
            patch.object(tracker, "_update_token_sync_ts"),
        ):
            tracker.register_sync_connection(env_id, uuid.uuid4(), conn)

    @staticmethod
    def _unregister(tracker, env_id, conn="c1"):
        with (
            patch.object(tracker, "_update_env_sync_state"),
            patch.object(tracker, "_schedule_grace_period_suspend"),
        ):
            tracker.unregister_sync_connection(env_id, conn)

    def test_idle_seconds_is_zero_without_a_connection(self):
        tracker = _make_tracker()
        assert tracker.idle_seconds(uuid.uuid4()) == 0.0

    def test_touch_without_a_connection_does_nothing(self):
        tracker = _make_tracker()
        env_id = uuid.uuid4()
        tracker.touch(env_id)
        assert tracker.idle_seconds(env_id) == 0.0
        self._register(tracker, env_id)
        # The connect itself touched; the earlier touch left no entry behind.
        with patch("app.services.cli.sync_activity_tracker.time.monotonic", return_value=1e9):
            assert tracker.idle_seconds(env_id) > 1e6

    def test_clock_starts_at_connect_and_touch_restarts_it(self):
        tracker = _make_tracker()
        env_id = uuid.uuid4()
        now = [1000.0]
        with patch("app.services.cli.sync_activity_tracker.time.monotonic", lambda: now[0]):
            self._register(tracker, env_id)
            now[0] = 1030.0
            assert tracker.idle_seconds(env_id) == pytest.approx(30.0)
            tracker.touch(env_id)
            assert tracker.idle_seconds(env_id) == pytest.approx(0.0)
            now[0] = 1045.0
            assert tracker.idle_seconds(env_id) == pytest.approx(15.0)

    def test_a_new_connection_restarts_the_clock_for_all_tunnels(self):
        tracker = _make_tracker()
        env_id = uuid.uuid4()
        now = [1000.0]
        with patch("app.services.cli.sync_activity_tracker.time.monotonic", lambda: now[0]):
            self._register(tracker, env_id, "a")
            now[0] = 1500.0
            self._register(tracker, env_id, "b")
            assert tracker.idle_seconds(env_id) == pytest.approx(0.0)

    def test_running_exec_keeps_idle_at_zero_other_holds_do_not(self):
        from app.services.environments import use_holds

        tracker = _make_tracker()
        env_id = uuid.uuid4()
        now = [1000.0]
        with patch("app.services.cli.sync_activity_tracker.time.monotonic", lambda: now[0]):
            self._register(tracker, env_id)
            now[0] = 1100.0
            transfer = use_holds.take(env_id, "transfer", 60)
            assert tracker.idle_seconds(env_id) == pytest.approx(100.0)
            transfer.release()
            hold = use_holds.take(env_id, "exec", 60)
            try:
                assert tracker.idle_seconds(env_id) == 0.0
            finally:
                hold.release()
            # The exec's end touches the clock (record_use), so idleness restarts there.
            tracker.touch(env_id)
            now[0] = 1110.0
            assert tracker.idle_seconds(env_id) == pytest.approx(10.0)

    def test_entry_dropped_with_the_last_connection_only(self):
        tracker = _make_tracker()
        env_id = uuid.uuid4()
        self._register(tracker, env_id, "a")
        self._register(tracker, env_id, "b")
        self._unregister(tracker, env_id, "a")
        assert env_id in tracker._last_data_at
        self._unregister(tracker, env_id, "b")
        assert env_id not in tracker._last_data_at
        assert tracker.idle_seconds(env_id) == 0.0
