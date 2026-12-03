"""Unit tests: env audit context propagation, operation nesting, writer
defaults, noise rule and the retention setting (agent_env_audit_log plan §2,
§3.4, §4.1, §10.2).

No database: the writer's ``app.core.db.create_session`` is replaced by a
MagicMock session that records the rows it is given, and the operation
wrapper's writer calls are MagicMocks.

The API-observable side (rows written by real routes) is covered in
``tests/api/agent_environments/test_env_audit_log.py``.
"""
import asyncio
import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import anyio
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.services.environments.env_audit import (
    EnvAuditWriter,
    bind_env_action_context,
    current_env_action,
    env_action_context,
    env_action_default,
)
from app.services.environments.env_audit.catalog import is_noise
from app.services.environments.env_audit.operation import audited_operation
from app.utils import create_task_with_error_logging

_WRITER = "app.services.environments.env_audit.operation.EnvAuditWriter"


# ── Context semantics ────────────────────────────────────────────────────────


def test_no_context_reads_as_unknown() -> None:
    ctx = current_env_action()
    assert ctx.actor_type == "unknown"
    assert ctx.trigger == "unknown"
    assert ctx.actor_user_id is None
    assert ctx.operation_id is None


def test_override_wins_inside_and_resets_on_exit() -> None:
    with env_action_context(actor_type="user", trigger="owner_ui", actor_label="a@x"):
        with env_action_context(trigger="env_reconfigure"):
            ctx = current_env_action()
            assert ctx.trigger == "env_reconfigure"
            # Fields not passed keep the outer value.
            assert ctx.actor_type == "user"
            assert ctx.actor_label == "a@x"
        assert current_env_action().trigger == "owner_ui"
    assert current_env_action().trigger == "unknown"


def test_default_fills_only_unset_fields() -> None:
    with env_action_context(trigger="owner_ui"):
        with env_action_default(trigger="cron_run", actor_type="scheduler"):
            ctx = current_env_action()
            assert ctx.trigger == "owner_ui"  # outer wins
            assert ctx.actor_type == "scheduler"  # was unknown → filled
    with env_action_default(trigger="cron_run"):
        assert current_env_action().trigger == "cron_run"


def test_default_fills_actor_fields_as_one_group() -> None:
    """Depends on review fix 3: an outer scheduler actor keeps
    ``actor_user_id``/``actor_label`` empty even when inner code (session
    autowake) offers the owner as a default."""
    owner = uuid.uuid4()
    with env_action_context(actor_type="scheduler", trigger="cron_run"):
        with env_action_default(
            actor_type="user", actor_user_id=owner, actor_label="o@x", trigger="session_autowake"
        ):
            ctx = current_env_action()
            assert (ctx.actor_type, ctx.actor_user_id, ctx.actor_label, ctx.trigger) == (
                "scheduler", None, None, "cron_run",
            )
    with env_action_default(actor_type="user", actor_user_id=owner, actor_label="o@x"):
        ctx = current_env_action()
        assert (ctx.actor_type, ctx.actor_user_id, ctx.actor_label) == ("user", owner, "o@x")


def test_unknown_field_is_rejected() -> None:
    with pytest.raises(TypeError):
        with env_action_context(not_a_field=1):
            pass


def test_bound_coroutine_restores_the_snapshot_when_run_later() -> None:
    seen: list[str] = []

    async def _work() -> str:
        seen.append(current_env_action().trigger)
        return "done"

    with env_action_context(trigger="webhook"):
        bound = bind_env_action_context(_work())
    # Run outside the block (as the test collector / a later loop would).
    assert current_env_action().trigger == "unknown"
    assert asyncio.run(_run(bound)) == "done"
    assert seen == ["webhook"]


async def _run(coro):
    return await coro


def test_closing_an_unstarted_bound_coroutine_closes_the_inner_one() -> None:
    async def _work() -> None:
        pass

    inner = _work()
    bound = bind_env_action_context(inner)
    bound.close()
    with pytest.raises(RuntimeError):
        inner.send(None)  # closed → "cannot reuse already awaited coroutine"


def test_context_survives_to_thread_and_create_task_same_loop() -> None:
    async def _main() -> tuple[str, str]:
        def _in_thread() -> str:
            return current_env_action().trigger

        async def _in_task() -> str:
            return current_env_action().trigger

        with env_action_context(trigger="cli_wake"):
            from_thread = await asyncio.to_thread(_in_thread)
            task = create_task_with_error_logging(_in_task(), task_name="t")
        return from_thread, await task

    assert asyncio.run(_main()) == ("cli_wake", "cli_wake")


def test_context_survives_create_task_from_a_worker_thread() -> None:
    """The cross-thread branch (no running loop in the caller) hands the
    caller's context to the task it schedules on the main loop."""
    seen: list[str] = []

    async def _in_task() -> None:
        seen.append(current_env_action().trigger)

    def _worker() -> None:
        with env_action_context(trigger="cron_run"):
            assert create_task_with_error_logging(_in_task(), task_name="t") is None

    async def _main() -> None:
        await anyio.to_thread.run_sync(_worker)
        for _ in range(20):
            if seen:
                break
            await asyncio.sleep(0.01)

    anyio.run(_main, backend="asyncio")
    assert seen == ["cron_run"]


# ── Operation wrapper nesting ────────────────────────────────────────────────


def _env(env_id: uuid.UUID | None = None) -> MagicMock:
    env = MagicMock()
    env.id = env_id or uuid.uuid4()
    env.agent_id = uuid.uuid4()
    return env


@contextmanager
def _writer(root_id: uuid.UUID | None):
    with patch(_WRITER) as writer, patch(
        "app.services.environments.env_audit.operation.create_task_with_error_logging",
        side_effect=lambda coro, **kw: coro.close(),
    ):
        writer.open_operation.return_value = root_id
        yield writer


def test_same_env_call_inside_an_operation_is_a_step() -> None:
    root_id = uuid.uuid4()
    env = _env()

    async def _main() -> None:
        async with audited_operation(env, None, "restart") as op:
            assert op == root_id
            assert current_env_action().operation_id == root_id
            async with audited_operation(env, None, "stop") as inner:
                assert inner == root_id
        assert current_env_action().operation_id is None

    with _writer(root_id) as writer:
        asyncio.run(_main())
    writer.open_operation.assert_called_once()
    writer.record_step.assert_called_once()
    assert writer.record_step.call_args.args[2:] == ("stop", "success")
    assert writer.finish_operation.call_args.args[2] == "success"


def test_other_env_inside_an_operation_opens_its_own_root() -> None:
    env_a, env_b = _env(), _env()
    roots = [uuid.uuid4(), uuid.uuid4()]

    async def _main() -> None:
        async with audited_operation(env_a, None, "delete"):
            async with audited_operation(env_b, None, "start") as inner:
                assert inner == roots[1]

    with _writer(None) as writer:
        writer.open_operation.side_effect = roots
        asyncio.run(_main())
    assert writer.open_operation.call_count == 2
    writer.record_step.assert_not_called()


def test_a_raising_body_finishes_error_and_re_raises() -> None:
    env = _env()

    async def _main() -> None:
        async with audited_operation(env, None, "start"):
            raise ValueError("boom")

    with _writer(uuid.uuid4()) as writer, pytest.raises(ValueError):
        asyncio.run(_main())
    args, kwargs = writer.finish_operation.call_args
    assert args[2] == "error"
    assert kwargs["summary"] == "start failed: boom"
    assert kwargs["detail"] == "boom"


def test_a_cancelled_operation_finishes_interrupted() -> None:
    """Depends on review fix 4 (docs/plans/agent_env_audit_log_review_p1p3.md)."""
    env = _env()

    async def _main() -> None:
        async with audited_operation(env, None, "rebuild"):
            raise asyncio.CancelledError()

    with _writer(uuid.uuid4()) as writer, pytest.raises(asyncio.CancelledError):
        asyncio.run(_main())
    args, kwargs = writer.finish_operation.call_args
    assert args[2] == "interrupted"
    assert kwargs["summary"] == "rebuild interrupted (cancelled)"


def test_a_cancelled_step_records_interrupted() -> None:
    """Depends on review fix 4."""
    env = _env()

    async def _main() -> None:
        async with audited_operation(env, None, "restart"):
            async with audited_operation(env, None, "stop"):
                raise asyncio.CancelledError()

    with _writer(uuid.uuid4()) as writer, pytest.raises(asyncio.CancelledError):
        asyncio.run(_main())
    step_args, step_kwargs = writer.record_step.call_args
    assert step_args[2:] == ("stop", "interrupted")
    assert step_kwargs["summary"] == "stop interrupted (cancelled)"
    assert writer.finish_operation.call_args.args[2] == "interrupted"


def test_a_task_spawned_in_an_operation_opens_its_own_root_once_it_closed() -> None:
    """Depends on review fix 1: a task created inside the op (copying its
    context) that runs after the root finished does not nest into it."""
    env = _env()
    root_ids = [uuid.uuid4(), uuid.uuid4()]
    later: list = []

    async def _spawned() -> None:
        async with audited_operation(env, None, "start") as op:
            assert op == root_ids[1]

    async def _main() -> None:
        async with audited_operation(env, None, "rebuild"):
            later.append(bind_env_action_context(_spawned()))
        await later[0]

    with _writer(None) as writer:
        writer.open_operation.side_effect = root_ids
        asyncio.run(_main())
    assert writer.open_operation.call_count == 2
    writer.record_step.assert_not_called()


def test_unavailable_audit_runs_the_body_unaudited() -> None:
    env = _env()
    ran: list[bool] = []

    async def _main() -> None:
        async with audited_operation(env, None, "stop") as op:
            assert op is None
            ran.append(True)

    with _writer(None) as writer:
        asyncio.run(_main())
    assert ran == [True]
    writer.finish_operation.assert_not_called()


# ── Writer defaults (no entry point) ─────────────────────────────────────────


@contextmanager
def _fake_session():
    session = MagicMock()
    session.get.return_value = None
    added: list = []
    session.add.side_effect = added.append

    @contextmanager
    def _create_session():
        yield session

    with patch("app.core.db.create_session", _create_session):
        yield added


def test_writer_without_context_records_unknown_actor_and_trigger() -> None:
    env = _env()
    env.instance_name = "Default"
    env.env_name = "python-env-advanced"
    with _fake_session() as added:
        log_id = EnvAuditWriter.open_operation(env, None, "start")
        EnvAuditWriter.record_step(env.id, env.agent_id, "start", "success")
    assert log_id is not None
    root, event = added
    assert (root.kind, root.actor_type, root.trigger, root.status) == (
        "operation", "unknown", "unknown", "in_progress",
    )
    assert root.operation_id == root.id == log_id
    # No open operation in the context → a standalone event, not a step.
    assert (event.kind, event.actor_type, event.trigger) == ("event", "unknown", "unknown")
    assert event.operation_id == event.id
    assert event.is_noise is True  # a start nobody asked for


def test_writer_swallows_session_errors() -> None:
    def _broken():
        raise RuntimeError("db down")

    with patch("app.core.db.create_session", _broken):
        assert EnvAuditWriter.open_operation(_env(), None, "start") is None
        assert EnvAuditWriter.record_step(uuid.uuid4(), None, "stop", "success") is None
        assert EnvAuditWriter.record_read(uuid.uuid4(), None, "logs_snapshot") is None
        EnvAuditWriter.finish_operation(uuid.uuid4(), None, "success")
        EnvAuditWriter.finish_read(uuid.uuid4())


# ── Noise rule and retention setting ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("kind", "action", "trigger", "status", "expected"),
    [
        ("operation", "start", "owner_ui", "success", False),
        ("operation", "start", "admin_ui", "success", False),
        ("operation", "wake", "cli_wake", "success", False),
        ("operation", "start", "session_autowake", "success", True),
        ("operation", "suspend", "suspension_idle", "success", True),
        ("operation", "stop", "unknown", "success", True),
        ("operation", "start", "session_autowake", "error", False),
        ("operation", "stop", "unknown", "interrupted", False),
        ("operation", "rebuild", "bundle_auto_update", "success", False),
        ("operation", "create", "agent_create", "success", False),
        ("read", "terminal_session", "console", "success", True),
        ("read", "terminal_session", "console", "error", False),
    ],
)
def test_noise_rule(kind, action, trigger, status, expected) -> None:
    assert is_noise(kind, action, trigger, status) is expected


@pytest.mark.parametrize("days", [0, -1])
def test_retention_setting_rejects_less_than_one_day(days: int) -> None:
    with pytest.raises(ValidationError, match="ENV_AUDIT_LOG_RETENTION_DAYS"):
        Settings(ENV_AUDIT_LOG_RETENTION_DAYS=days)


def test_retention_setting_accepts_one_day() -> None:
    assert Settings(ENV_AUDIT_LOG_RETENTION_DAYS=1).ENV_AUDIT_LOG_RETENTION_DAYS == 1
