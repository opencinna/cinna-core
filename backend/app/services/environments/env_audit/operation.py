"""Operation wrapper for the lifecycle manager's public methods (plan §4.1).

``audited_operation(env, agent, action)`` is an async context manager:

- When an operation for the **same env** is already open in this context
  (restart → stop + start, rebuild → stop, delete → stop), the call is a
  ``step`` of that operation: it records one step row on exit and captures
  no output.
- Otherwise it opens a root (``kind="operation"``, ``in_progress``), makes it
  the open operation for the block, and on exit finishes it ``success`` or
  ``error`` (the writer rolls step errors up, D14) — ``interrupted`` when
  the body was cancelled — then schedules the
  container-output window capture for the actions that run a container.

It never suppresses the body's exception and never raises its own; every
audit write is best-effort (the writer swallows its own errors).
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from app.services.environments.env_audit.catalog import (
    ACTION_CREATE,
    ACTION_REBUILD,
    ACTION_RESTART,
    ACTION_START,
    ACTION_STOP,
    ACTION_SUSPEND,
    ACTION_WAKE,
    STATUS_ERROR,
    STATUS_INTERRUPTED,
    STATUS_SUCCESS,
)
from app.services.environments.env_audit.context import (
    OpenOperation,
    bind_env_action_context,
    current_env_action,
    env_action_context,
)
from app.services.environments.env_audit.writer import EnvAuditWriter
from app.utils import create_task_with_error_logging

logger = logging.getLogger(__name__)

# Actions whose time window holds container output worth keeping (§6).
CAPTURE_WINDOW_ACTIONS = frozenset(
    {
        ACTION_CREATE,
        ACTION_START,
        ACTION_STOP,
        ACTION_SUSPEND,
        ACTION_WAKE,
        ACTION_RESTART,
        ACTION_REBUILD,
    }
)

_SUMMARY_MAX = 500


def _error_summary(action: str, exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    return f"{action} failed: {text}"[:_SUMMARY_MAX]


def _failure_status(exc: BaseException) -> str:
    """``interrupted`` for a cancelled call (never noise, no error rollup)."""
    return STATUS_INTERRUPTED if isinstance(exc, asyncio.CancelledError) else STATUS_ERROR


def _failure_summary(action: str, exc: BaseException) -> str:
    if isinstance(exc, asyncio.CancelledError):
        return f"{action} interrupted (cancelled)"
    return _error_summary(action, exc)


def _agent_id_of(env: Any, agent: Any) -> uuid.UUID | None:
    if agent is not None:
        return getattr(agent, "id", None)
    return getattr(env, "agent_id", None)


def _schedule_window_capture(
    log_id: uuid.UUID,
    env_id: uuid.UUID,
    started_at: datetime,
    finished_at: datetime,
) -> None:
    """Fire-and-forget the post-operation window capture (never raises)."""
    capture: Any = None
    bound: Any = None
    try:
        from app.services.environments.env_audit.output_capture import capture_window

        capture = capture_window(log_id, env_id, started_at, finished_at)
        bound = bind_env_action_context(capture)
        create_task_with_error_logging(
            bound,
            task_name=f"env_audit_capture_window_{log_id}",
        )
    except Exception as e:
        # Scheduler (or the binder) raised before taking ownership: close what
        # was created, or it warns "never awaited" at GC. Closing ``bound``
        # also closes ``capture``; a second close is a no-op.
        for coro in (bound, capture):
            if coro is not None:
                coro.close()
        logger.debug(f"Env audit: could not schedule output capture for {log_id}: {e}")


@asynccontextmanager
async def audited_operation(
    env: Any, agent: Any, action: str
) -> AsyncIterator[uuid.UUID | None]:
    """Audit one lifecycle call; yields the open operation id (or None)."""
    env_id: uuid.UUID | None = getattr(env, "id", None)
    agent_id = _agent_id_of(env, agent)
    ctx = current_env_action()

    if ctx.operation_id is not None and env_id is not None and ctx.operation_env_id == env_id:
        try:
            yield ctx.operation_id
        except BaseException as exc:
            EnvAuditWriter.record_step(
                env_id,
                agent_id,
                action,
                _failure_status(exc),
                summary=_failure_summary(action, exc),
                detail=str(exc) or None,
            )
            raise
        EnvAuditWriter.record_step(env_id, agent_id, action, STATUS_SUCCESS)
        return

    log_id = EnvAuditWriter.open_operation(env, agent, action) if env_id else None
    if log_id is None:
        # Auditing unavailable: run the body unaudited rather than block it.
        yield None
        return

    started_at = datetime.now(UTC)
    open_op = OpenOperation(id=log_id, env_id=env_id)
    with env_action_context(open_operation=open_op):
        try:
            yield log_id
        except BaseException as exc:
            open_op.closed = True
            EnvAuditWriter.finish_operation(
                log_id,
                env,
                _failure_status(exc),
                summary=_failure_summary(action, exc),
                detail=str(exc) or None,
            )
            if action in CAPTURE_WINDOW_ACTIONS:
                _schedule_window_capture(log_id, env_id, started_at, datetime.now(UTC))
            raise
        open_op.closed = True
        EnvAuditWriter.finish_operation(log_id, env, STATUS_SUCCESS)
        if action in CAPTURE_WINDOW_ACTIONS:
            _schedule_window_capture(log_id, env_id, started_at, datetime.now(UTC))
