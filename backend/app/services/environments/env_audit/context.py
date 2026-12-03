"""Actor/trigger propagation for the agent-environment audit log.

A contextvar carries "who/what triggered this" from an entry point (route,
scheduler job, CLI handler) down to the lifecycle manager, which stamps it on
every audit row. Rules (plan §2):

- Entry points set it with ``env_action_context(...)`` **inside** the coroutine
  or thread body that does the work, never around a spawn call.
- Intermediate service layers use ``env_action_default(...)`` so an outer
  entry point wins.
- Fire-and-forget spawn sites wrap the coroutine in
  ``bind_env_action_context(coro)`` so the context survives a spawn that runs
  it later in another context (the test background-task collector, the
  cross-thread branch of ``create_task_with_error_logging``).
- Missing context records ``actor_type="unknown"``, ``trigger="unknown"``.
"""

import inspect
import uuid
from collections.abc import Awaitable, Coroutine, Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields, replace
from typing import Any

from app.services.environments.env_audit.catalog import (
    ACTOR_ADMIN,
    ACTOR_UNKNOWN,
    ACTOR_USER,
    TRIGGER_ADMIN_UI,
    TRIGGER_OWNER_UI,
    TRIGGER_UNKNOWN,
)


@dataclass(eq=False)
class OpenOperation:
    """The operation root a block runs under; shared by reference.

    A task spawned inside the operation copies the context, and with it this
    object. The wrapper sets ``closed`` when the root finishes, so work that
    outlives the root (a task spawned from an event emitted mid-operation)
    stops nesting under it and records its own root / standalone rows.
    """

    id: uuid.UUID
    env_id: uuid.UUID
    closed: bool = False


@dataclass(frozen=True)
class EnvActionCtx:
    """Who/what triggered the env operations running in this context."""

    actor_type: str = ACTOR_UNKNOWN
    actor_user_id: uuid.UUID | None = None
    actor_label: str | None = None
    trigger: str = TRIGGER_UNKNOWN
    batch_id: uuid.UUID | None = None
    # Set by the lifecycle operation wrapper only.
    open_operation: OpenOperation | None = None

    @property
    def operation_id(self) -> uuid.UUID | None:
        """The open (not yet finished) operation's root id, else None."""
        op = self.open_operation
        return op.id if op is not None and not op.closed else None

    @property
    def operation_env_id(self) -> uuid.UUID | None:
        """The env of the open (not yet finished) operation, else None."""
        op = self.open_operation
        return op.env_id if op is not None and not op.closed else None


_EMPTY = EnvActionCtx()
_FIELD_NAMES = frozenset(f.name for f in fields(EnvActionCtx))
_UNSET_VALUES: dict[str, Any] = {f.name: getattr(_EMPTY, f.name) for f in fields(EnvActionCtx)}
# Filled as one group by ``env_action_default``: an actor already chosen by an
# outer entry point is never completed with another actor's id/label.
_ACTOR_FIELDS = frozenset({"actor_type", "actor_user_id", "actor_label"})

_ctx: ContextVar[EnvActionCtx | None] = ContextVar("env_action_ctx", default=None)


def current_env_action() -> EnvActionCtx:
    """The active context (an all-unknown default when none is set)."""
    return _ctx.get() or _EMPTY


def _validate(values: dict[str, Any]) -> None:
    unknown = set(values) - _FIELD_NAMES
    if unknown:
        raise TypeError(f"Unknown env action context fields: {sorted(unknown)}")


@contextmanager
def env_action_context(**values: Any) -> Iterator[EnvActionCtx]:
    """Set context fields for the block; inner values override outer ones.

    A sync context manager, usable from async code. Fields not passed keep
    the outer value. Resets on exit.
    """
    _validate(values)
    new_ctx = replace(current_env_action(), **values)
    token = _ctx.set(new_ctx)
    try:
        yield new_ctx
    finally:
        _ctx.reset(token)


@contextmanager
def env_action_default(**values: Any) -> Iterator[EnvActionCtx]:
    """Fill only the fields that are still unknown/None; an outer value wins.

    The actor fields (``actor_type``, ``actor_user_id``, ``actor_label``) are
    one group: they are filled only while ``actor_type`` is still unknown, so
    a scheduler-actored context (``actor_user_id=None``) never picks up the
    owner's id from an inner default.
    """
    _validate(values)
    outer = current_env_action()
    actor_set = outer.actor_type != _UNSET_VALUES["actor_type"]
    fill = {
        name: value
        for name, value in values.items()
        if not (actor_set and name in _ACTOR_FIELDS)
        and getattr(outer, name) == _UNSET_VALUES[name]
    }
    new_ctx = replace(outer, **fill)
    token = _ctx.set(new_ctx)
    try:
        yield new_ctx
    finally:
        _ctx.reset(token)


def actor_from_user(user: Any, owner_id: uuid.UUID | None) -> dict[str, Any]:
    """Actor fields for a human user acting on an env owned by ``owner_id``.

    ``admin`` when a superuser acts on someone else's env, else ``user``.
    Returns kwargs for ``env_action_context``.
    """
    is_admin = bool(getattr(user, "is_superuser", False)) and user.id != owner_id
    return {
        "actor_type": ACTOR_ADMIN if is_admin else ACTOR_USER,
        "actor_user_id": user.id,
        "actor_label": getattr(user, "email", None),
    }


def actor_from_ui(user: Any, owner_id: uuid.UUID | None) -> dict[str, Any]:
    """``actor_from_user`` plus the UI trigger: ``admin_ui`` for an admin
    acting on someone else's env, else ``owner_ui``."""
    actor = actor_from_user(user, owner_id)
    trigger = TRIGGER_ADMIN_UI if actor["actor_type"] == ACTOR_ADMIN else TRIGGER_OWNER_UI
    return {**actor, "trigger": trigger}


def bind_env_action_context[T](coro: Awaitable[T]) -> Coroutine[Any, Any, T]:
    """Snapshot the current context now; re-enter it when ``coro`` runs.

    A plain function (call it at the spawn site, not inside the task). The
    returned coroutine awaits ``coro`` with the snapshot active, whatever
    context the scheduler eventually runs it in.
    """
    return _BoundCoroutine(coro, _ctx.get())


class _BoundCoroutine[T](Coroutine[Any, Any, T]):
    """A coroutine running ``inner`` with a context snapshot re-entered.

    A thin delegate rather than a plain ``async def`` wrapper so that closing
    it before it ever ran (the test background-task collector's cleanup, or a
    dropped cross-thread schedule) also closes ``inner`` — no "coroutine was
    never awaited" warning for the wrapped work.
    """

    def __init__(self, inner: Awaitable[T], snapshot: EnvActionCtx | None) -> None:
        self._inner = inner
        self._snapshot = snapshot
        self._runner = self._run()

    async def _run(self) -> T:
        token = _ctx.set(self._snapshot)
        try:
            return await self._inner
        finally:
            _ctx.reset(token)

    def send(self, value: Any) -> Any:
        return self._runner.send(value)

    def _started(self) -> bool:
        return inspect.getcoroutinestate(self._runner) != inspect.CORO_CREATED

    def _close_inner(self) -> None:
        close_inner = getattr(self._inner, "close", None)
        if callable(close_inner):
            close_inner()

    def throw(self, *args: Any) -> Any:
        # Throwing into a never-started runner (a task cancelled before its
        # first step, e.g. at loop shutdown) raises without running ``_run``,
        # so ``inner`` would never be awaited: close it too.
        started = self._started()
        try:
            return self._runner.throw(*args)
        finally:
            if not started:
                self._close_inner()

    def close(self) -> None:
        started = self._started()
        self._runner.close()
        if not started:
            self._close_inner()

    def __await__(self) -> Generator[Any, None, T]:
        return self._runner.__await__()
