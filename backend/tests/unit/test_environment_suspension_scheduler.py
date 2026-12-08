"""
Unit tests: the idle suspension tick (``_check_and_suspend_environments``).

Each environment is re-read when its turn comes, the lifecycle manager decides
again under the environment's lock, and only a real suspend emits
ENVIRONMENT_SUSPENDED. No database: the session is a stand-in over a dict.

Run: docker compose exec -T backend python -m pytest tests/unit/test_environment_suspension_scheduler.py -q
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from app.models import Agent, AgentEnvironment
from app.services.environments import environment_suspension_scheduler as scheduler
from app.services.environments.bring_up_lock import EnvironmentBusy

#: An automatic-mode bundle install with an update waiting.
PENDING_UPDATE = {
    "bundle_uuid": uuid.uuid4(),
    "update_mode": "automatic",
    "pending_update": True,
    "is_publisher_install": False,
}


def _idle_env() -> AgentEnvironment:
    return AgentEnvironment(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        status="running",
        is_active=True,
        last_activity_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1),
    )


def _run_tick(
    envs: list[AgentEnvironment],
    suspend: AsyncMock,
    has_active_session=lambda: False,
    **agent_fields,
) -> list[uuid.UUID]:
    """Run one tick over ``envs``; returns the ids ENVIRONMENT_SUSPENDED went out for."""
    by_id = {env.id: env for env in envs}
    db = MagicMock()
    db.__enter__.return_value = db
    db.exec.return_value.all.return_value = list(by_id)
    db.get.side_effect = lambda model, key, **_kw: (
        by_id[key]
        if model is AgentEnvironment
        else Agent(id=key, owner_id=uuid.uuid4(), **agent_fields)
    )
    with (
        patch.object(scheduler, "Session", return_value=db),
        patch.object(
            scheduler.EnvironmentService,
            "get_lifecycle_manager",
            return_value=MagicMock(suspend_environment=suspend),
        ),
        patch.object(scheduler.event_service, "is_user_online", return_value=False),
        patch(
            "app.services.sessions.session_service.SessionService.has_active_session",
            side_effect=lambda _db, _env_id: has_active_session(),
        ),
        patch.object(scheduler.event_service, "emit_event", AsyncMock()) as emit,
    ):
        asyncio.run(scheduler._check_and_suspend_environments())
    return [call.kwargs["model_id"] for call in emit.await_args_list]


def test_only_a_real_suspend_is_announced_and_the_tick_goes_on():
    busy, used_meanwhile, idle = _idle_env(), _idle_env(), _idle_env()
    outcomes = {busy.id: EnvironmentBusy("busy"), used_meanwhile.id: False, idle.id: True}

    async def suspend(_session, env, *, still_due):
        assert still_due(env) is True
        outcome = outcomes[env.id]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    mock = AsyncMock(side_effect=suspend)
    assert _run_tick([busy, used_meanwhile, idle], mock) == [idle.id]
    assert mock.await_count == 3


def test_environment_stopped_during_the_tick_is_left_alone():
    first, second = _idle_env(), _idle_env()

    async def suspend(_session, env, *, still_due):
        second.status = "stopped"  # the user stops it while the first one suspends
        return True

    mock = AsyncMock(side_effect=suspend)
    assert _run_tick([first, second], mock) == [first.id]
    mock.assert_awaited_once()


def test_still_due_sees_activity_that_arrived_after_the_decision():
    env = _idle_env()

    async def suspend(_session, env, *, still_due):
        env.last_activity_at = datetime.now(UTC).replace(tzinfo=None)
        return still_due(env)

    assert _run_tick([env], AsyncMock(side_effect=suspend)) == []


def test_busy_bundle_update_is_skipped_and_the_suspend_still_tried():
    env = _idle_env()
    update = AsyncMock(side_effect=EnvironmentBusy("busy"))
    with (
        patch.object(scheduler.InstallService, "apply_update", update),
        patch.object(scheduler.logger, "error") as log_error,
    ):
        assert _run_tick([env], AsyncMock(return_value=True), **PENDING_UPDATE) == [env.id]
    assert update.await_args.kwargs == {"on_busy": "skip"}
    log_error.assert_not_called()


def test_environment_with_an_active_session_is_neither_updated_nor_suspended():
    suspend, update = AsyncMock(), AsyncMock()
    with patch.object(scheduler.InstallService, "apply_update", update):
        assert _run_tick([_idle_env()], suspend, lambda: True, **PENDING_UPDATE) == []
    update.assert_not_awaited()
    suspend.assert_not_awaited()


def test_session_parked_during_the_bundle_update_prevents_the_suspend():
    """The update's restart releases its messages but does not count as activity."""
    parked = []

    async def update(*_args, **_kwargs):
        parked.append(True)

    async def suspend(_session, env, *, still_due):
        return still_due(env)

    mock = AsyncMock(side_effect=suspend)
    with patch.object(scheduler.InstallService, "apply_update", update):
        assert _run_tick([_idle_env()], mock, lambda: bool(parked), **PENDING_UPDATE) == []
    mock.assert_awaited_once()


def test_environment_with_a_running_cli_command_is_neither_updated_nor_suspended():
    """A long ``cinna exec`` without a tunnel keeps the environment up."""
    from app.services.environments import use_holds

    env = _idle_env()
    hold = use_holds.take(env.id, "exec", 60)
    suspend, update = AsyncMock(return_value=True), AsyncMock()
    try:
        with patch.object(scheduler.InstallService, "apply_update", update):
            assert _run_tick([env], suspend, **PENDING_UPDATE) == []
        update.assert_not_awaited()
        suspend.assert_not_awaited()
    finally:
        hold.release()
    # Once the command is over the same environment is due again.
    assert _run_tick([env], AsyncMock(return_value=True)) == [env.id]


def test_bundle_update_runs_under_a_claim_and_a_waiting_command_gets_it_afterwards():
    """A command starting during the update waits for the claim; the suspend is then refused."""
    from app.services.environments import use_holds

    env = _idle_env()
    seen: dict[str, bool] = {}

    async def update(*_args, **_kwargs):
        seen["claimed"] = use_holds.suspend_claimed(env.id)

    async def suspend(_session, env_, *, still_due):
        # The claim is over; a command that waited for it holds the environment.
        seen["claim_over"] = not use_holds.suspend_claimed(env_.id)
        hold = use_holds.take(env_.id, "exec", 60)
        try:
            return still_due(env_)
        finally:
            hold.release()

    with patch.object(scheduler.InstallService, "apply_update", update):
        assert _run_tick([env], AsyncMock(side_effect=suspend), **PENDING_UPDATE) == []
    assert seen == {"claimed": True, "claim_over": True}
    assert not use_holds.suspend_claimed(env.id)


def test_environment_that_gets_held_before_the_update_claim_is_skipped():
    from app.services.environments import use_holds

    env = _idle_env()
    update, suspend = AsyncMock(), AsyncMock(return_value=True)
    real_claim = use_holds.claim_suspend

    def claim_after_a_hold(env_id, *, automatic):
        use_holds.take(env_id, "exec", 60)
        return real_claim(env_id, automatic=automatic)

    with (
        patch.object(scheduler.InstallService, "apply_update", update),
        patch.object(use_holds, "claim_suspend", claim_after_a_hold),
    ):
        assert _run_tick([env], suspend, **PENDING_UPDATE) == []
    update.assert_not_awaited()
    suspend.assert_not_awaited()
