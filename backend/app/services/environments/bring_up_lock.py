"""Per-environment lock for lifecycle operations.

Start, wake, stop, suspend, restart, rebuild and delete hold it, and so do the
creation, a bundle update or git pull (``update``, from the stop to the restart)
and the status repair. Automatic operations wait for the holder or skip; a user's
stop, suspend, restart, rebuild and delete cancel a running bring-up and go next
(``on_busy="cancel"``).

A task holds one environment's lock at a time: two tasks taking the same two
locks in opposite order would wait for each other.

While an agent is switched to an environment whose workspace is still to be copied
(``workspace_switch.awaits_copy``), only the switch may bring that environment up,
update or repair it. Other requests wait, ``skip`` and ``cancel`` ones are refused.
Stop, suspend, delete and the creation are not held up.

In-process only: the deployment runs one backend worker. It must work across
threads and event loops, because several schedulers run their own loop in a
worker thread, so an ``asyncio.Lock`` cannot be used.

Waiters poll on their own loop instead of parking a thread or a future on the
holder. That keeps cancellation trivial (a cancelled waiter owns nothing), and
the registry holds only ids that are in use now. Not fair (no queue order, but a
canceller reserves the next turn) and not re-entrant: a nested acquire waits for
itself until the timeout. Multi-step operations hold it once and call the
lifecycle manager's ``_..._locked`` methods.

A cancel must not hit the task that called the lifecycle: it may be an A2A stream
or a whole scheduler tick. A cancellable holder therefore runs its operation in a
child task (``run_cancellable``), and only that is cancelled, on its own loop.
``no_cancel`` marks the steps a cancel must not interrupt.

A container stop runs under ``run_to_end``: the daemon finishes a stop whose
compose client was killed, and until then ``up`` does nothing and the dying
container passes its health checks. Cancelling the calling task therefore frees
the lock only after the stop has ended.

The holder releases when its coroutine ends or is cancelled. A loop closed with
the holder still pending does neither: the lock then stays held until the task
is garbage-collected. Run holders on the main loop or under ``asyncio.run``
(which cancels leftover tasks), never on a hand-made loop that is just closed.
"""

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import AsyncIterator, Coroutine, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

import anyio

from .adapters.docker_adapter import (
    COMPOSE_TERMINATE_GRACE_SECONDS,
    COMPOSE_TIMEOUT_SECONDS,
)
from .workspace_switch import awaits_copy

logger = logging.getLogger(__name__)

#: Above the longest legitimate bring-up: a cold template image build plus three
#: workspace setup steps (``WORKSPACE_SETUP_STEP_TIMEOUT_SECONDS`` each), the
#: health check and the plugin sync, with room for a few queued bring-ups.
BRING_UP_WAIT_TIMEOUT_SECONDS = 2 * 60 * 60
#: How long ``cancel`` waits for the holder to unwind. Seconds in practice; the
#: worst case is one hung compose call, in a ``no_cancel`` section or a stop.
CANCEL_WAIT_TIMEOUT_SECONDS = COMPOSE_TIMEOUT_SECONDS + COMPOSE_TERMINATE_GRACE_SECONDS + 50
#: How long ``cancel`` waits for a holder that must not be cancelled.
UNCANCELLABLE_WAIT_TIMEOUT_SECONDS = 60
_POLL_INTERVAL_SECONDS = 0.25

#: What the holder is doing.
HolderKind = Literal[
    "start",
    "wake",
    "restart",
    "rebuild",
    "stop",
    "suspend",
    "delete",
    "create",
    "update",
    "repair",
]

#: Requests that only want the environment up.
BRING_UP_KINDS = frozenset({"start", "wake", "restart"})
_CANCELLABLE_KINDS = BRING_UP_KINDS | {"rebuild"}
#: Half-done, these leave a mixed workspace or a wrong row.
_UNCANCELLABLE_KINDS = frozenset({"update", "repair"})
#: These would use the workspace before a switch has copied it, or write to it.
_NEED_WORKSPACE_KINDS = _CANCELLABLE_KINDS | _UNCANCELLABLE_KINDS
#: User operations after which nobody may bring the environment up for a request
#: made before them.
ENDING_KINDS = frozenset({"stop", "suspend", "delete"})

#: What to do when the environment is held by someone else:
#:
#: - ``wait`` for it;
#: - ``skip``: raise ``EnvironmentBusy`` at once, also when the lock is free but a
#:   bring-up waits for it (waiters poll, so ``skip`` would get in first);
#: - ``cancel``, for a user's operation only: cancel a bring-up or rebuild and take
#:   the next turn. Stop, suspend and delete, once they get it, also dismiss the
#:   bring-ups that were queued when they were requested (a refused one dismisses
#:   nothing); restart and rebuild leave them queued, to reuse the result.
#:   Raises ``EnvironmentBusy`` at once for an environment being created (a delete
#:   runs without the lock instead; the build cleans up after itself) and for a
#:   restart or rebuild during a rebuild; after a short wait for an update.
OnBusy = Literal["wait", "skip", "cancel"]


@dataclass(eq=False)
class Holder:
    """One request for the lock, waiting or holding. Compared by identity.

    Guarded by ``_guard``, apart from ``kind``.
    """

    kind: HolderKind
    #: ``on_busy="skip"``: gives way to waiting bring-ups.
    skip: bool = False
    #: Made by a switch to this environment: not held up by ``awaits_copy``.
    switching: bool = False
    #: Was held up by ``awaits_copy``.
    met_switch: bool = False
    #: The waiting requests to dismiss once this one gets its turn.
    dismisses: frozenset["Holder"] = frozenset()
    #: The request cancelled a bring-up: the environment was wanted up.
    interrupted: bool = False
    #: While waiting: the operation that dismissed this request.
    dismissed_by: HolderKind | None = None
    #: The child task of ``run_cancellable``, while it runs.
    task: asyncio.Task[Any] | None = None
    cancel_requested: bool = False
    #: Who asked for the cancel; None when the calling task itself was cancelled.
    cancelled_by: HolderKind | None = None
    cancel_delivered: bool = False
    in_no_cancel: bool = False


_guard = threading.Lock()
_held: dict[UUID, Holder] = {}
#: The canceller that goes next, per environment.
_reserved: dict[UUID, Holder] = {}
_waiting: dict[UUID, set[Holder]] = {}


class BringUpWaitTimeout(RuntimeError):
    """Another operation held the environment for the whole wait.

    The caller did nothing to the environment, and the holder may still be
    working: do not write a status over it.
    """


class EnvironmentBusy(RuntimeError):
    """Another operation holds the environment and the caller did not wait it out.

    Like ``BringUpWaitTimeout``: nothing was done, do not write a status.
    """


class BringUpCancelled(RuntimeError):
    """A user's operation cancelled this one, running or still queued.

    The row is already settled and belongs to that operation: do not write a
    status. ``queued``: the operation had not begun. ``by="switch"``: the agent was
    switched away again before the operation's turn came.
    """

    def __init__(
        self, kind: HolderKind, by: HolderKind | Literal["switch"], *, queued: bool = False
    ) -> None:
        super().__init__(f"Environment {kind} was cancelled by a {by}")
        self.by = by
        self.queued = queued


def holder_kind(env_id: UUID) -> HolderKind | None:
    """What the current holder is doing, or None when the lock is free.

    A snapshot for logs and messages. To act on a free lock, acquire it.
    """
    with _guard:
        holder = _held.get(env_id) or _reserved.get(env_id)
        return holder.kind if holder else None


def _try_acquire(env_id: UUID, holder: Holder) -> bool:
    with _guard:
        if (
            holder.kind in _NEED_WORKSPACE_KINDS
            and not holder.switching
            and awaits_copy(env_id)
        ):
            holder.met_switch = True
            return False
        if env_id in _held or holder.dismissed_by:
            return False
        if _reserved.get(env_id, holder) is not holder:
            return False
        # A failed switch settles the row all the same: after it, the waiting ones
        # usually do not start the environment.
        if holder.skip and not holder.switching and any(
            not other.dismissed_by for other in _queued_bring_ups(env_id)
        ):
            return False
        _held[env_id] = holder
        _dismiss_queued(holder)
        return True


def _queued_bring_ups(env_id: UUID) -> frozenset[Holder]:
    """Call it under ``_guard``."""
    return frozenset(
        other for other in _waiting.get(env_id, ()) if other.kind in BRING_UP_KINDS
    )


def _dismiss_queued(holder: Holder) -> None:
    """Call it under ``_guard``."""
    for other in holder.dismisses:
        # The dismissed caller must know when the row is going away.
        if holder.kind == "delete" or not other.dismissed_by:
            other.dismissed_by = holder.kind


def _release(env_id: UUID, holder: Holder) -> None:
    with _guard:
        if _held.get(env_id) is holder:
            del _held[env_id]


def _start_waiting(env_id: UUID, holder: Holder, dismiss_bring_ups: bool) -> None:
    with _guard:
        if dismiss_bring_ups:
            holder.dismisses = _queued_bring_ups(env_id)
        _waiting.setdefault(env_id, set()).add(holder)


def _stop_waiting(env_id: UUID, holder: Holder) -> None:
    with _guard:
        waiting = _waiting.get(env_id, set())
        waiting.discard(holder)
        if not waiting:
            _waiting.pop(env_id, None)
        if _reserved.get(env_id) is holder:
            del _reserved[env_id]


def _cancel_limit(blocker: HolderKind | None, kind: HolderKind) -> float:
    """How long a ``cancel`` request waits for this blocker; 0 refuses at once."""
    if blocker == "create" or (blocker == "rebuild" and kind in ("rebuild", "restart")):
        return 0
    if blocker in _UNCANCELLABLE_KINDS:
        return UNCANCELLABLE_WAIT_TIMEOUT_SECONDS
    return CANCEL_WAIT_TIMEOUT_SECONDS


def _cancel_blocker(env_id: UUID, holder: Holder) -> HolderKind | None:
    """Reserve the next turn and cancel whoever is in the way, if that is allowed.

    Called on every poll, as the blocker can change. Returns its kind.
    """
    with _guard:
        blocker = _held.get(env_id)
        if blocker and not _cancel_limit(blocker.kind, holder.kind):
            return blocker.kind
        _reserved.setdefault(env_id, holder)
        if blocker is None:
            return None
        task = None
        if blocker.kind not in _CANCELLABLE_KINDS:
            pass
        elif not blocker.cancel_requested:
            blocker.cancel_requested = True
            blocker.cancelled_by = holder.kind
            holder.interrupted = True
            task = blocker.task
        elif blocker.cancelled_by and holder.kind == "delete":
            # The cancelled caller must know that the row is going away.
            blocker.cancelled_by = "delete"
    if task is not None:
        with contextlib.suppress(RuntimeError):  # its loop is closed
            task.get_loop().call_soon_threadsafe(_deliver_cancel, blocker)
    return blocker.kind


def _deliver_cancel(holder: Holder) -> None:
    """Cancel the child task, unless ``no_cancel`` will. Runs on the holder's loop."""
    with _guard:
        task = holder.task
        if task is None or holder.in_no_cancel or holder.cancel_delivered:
            return
        holder.cancel_delivered = True
    task.cancel()


@contextmanager
def queued_bring_up(env_id: UUID) -> Iterator[Holder]:
    """Queue a switch's start now; it asks for the lock later, with this ``Holder``.

    For work that has to come before the start without the environment's lock.
    Holds nothing, but a user's stop, suspend or delete meanwhile dismisses the
    start, and automatic operations leave the environment alone.
    """
    holder = Holder("start", switching=True)
    _start_waiting(env_id, holder, dismiss_bring_ups=False)
    try:
        yield holder
    finally:
        _stop_waiting(env_id, holder)


@asynccontextmanager
async def bring_up_lock(
    env_id: UUID,
    kind: HolderKind,
    on_busy: OnBusy = "wait",
    *,
    queued: Holder | None = None,
) -> AsyncIterator[Holder | None]:
    """Hold the environment's lock for the block.

    ``queued`` is a request made before: the one of an enclosing
    ``queued_bring_up``, or another one of a switch.

    Yields the holder, or None when a ``cancel`` delete runs without the lock
    because the environment is being created.

    Raises:
        BringUpWaitTimeout: ``wait`` did not get it within
            ``BRING_UP_WAIT_TIMEOUT_SECONDS``.
        EnvironmentBusy: ``skip`` found it taken, or ``cancel`` could not get it.
        BringUpCancelled: a user's stop, suspend or delete dismissed the request.
    """
    holder = queued or Holder(kind, skip=on_busy == "skip")
    held = True
    started = time.monotonic()
    _start_waiting(
        env_id, holder, dismiss_bring_ups=on_busy == "cancel" and kind in ENDING_KINDS
    )
    try:
        while not _try_acquire(env_id, holder):
            if holder.dismissed_by:
                raise BringUpCancelled(kind, holder.dismissed_by, queued=True)
            if holder.met_switch and on_busy != "wait":
                # Before a ``cancel`` reserves its turn: the switch would wait for
                # it, and it for the switch.
                raise EnvironmentBusy(
                    "The agent is being switched to this environment. "
                    "Try again when the switch is done."
                )
            if on_busy == "skip":
                raise EnvironmentBusy(
                    f"Environment {env_id} is busy "
                    f"({holder_kind(env_id) or 'a bring-up is waiting'})"
                )
            waited = time.monotonic() - started
            if on_busy == "cancel":
                blocker = _cancel_blocker(env_id, holder)
                if blocker == "create" and kind == "delete":
                    with _guard:
                        _dismiss_queued(holder)
                    held = False
                    break
                if waited >= _cancel_limit(blocker, kind):
                    raise EnvironmentBusy(
                        f"The environment is busy ({blocker or 'another operation'}). "
                        "Try again later."
                    )
            elif waited >= BRING_UP_WAIT_TIMEOUT_SECONDS:
                raise BringUpWaitTimeout(
                    f"Environment {env_id} is still busy ({holder_kind(env_id)}) "
                    f"after {BRING_UP_WAIT_TIMEOUT_SECONDS} s; gave up waiting"
                )
            await asyncio.sleep(_POLL_INTERVAL_SECONDS)
    finally:
        _stop_waiting(env_id, holder)
    # No await between acquiring and the try: a cancellation cannot leak the lock.
    if not held:
        yield None
        return
    try:
        yield holder
    finally:
        _release(env_id, holder)


async def _outlast(task: asyncio.Task[Any]) -> None:
    """Wait for the task, whatever happens to the calling one.

    Shielded: a cancelled anyio scope (a closed stream) re-cancels the waiting
    task on every loop iteration.
    """
    with anyio.CancelScope(shield=True):
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({task})


async def run_to_end[T](operation: Coroutine[Any, Any, T]) -> T:
    """Run an operation that cancelling the calling task must not interrupt.

    However often the caller is cancelled, ``CancelledError`` is raised only once
    the operation has ended. Runs in a child task, like ``run_cancellable``. Only
    the event loop's own shutdown interrupts it.
    """
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait({task})
    except asyncio.CancelledError:
        await _outlast(task)
        if not task.cancelled() and (error := task.exception()):
            logger.warning(f"Failed after its caller was cancelled: {error!r}")
        raise
    return task.result()


async def run_cancellable[T](holder: Holder, operation: Coroutine[Any, Any, T]) -> T:
    """Run a holder's operation so that a user's operation can cancel it.

    The operation runs in a child task, with a copy of the caller's context. The
    caller does nothing else meanwhile and never returns before the child has
    ended, so the child may use the caller's DB session.

    Raises:
        BringUpCancelled: a user's operation cancelled it.
        CancelledError: the calling task was cancelled (the child too, in turn).
    """
    task = asyncio.create_task(operation)
    with _guard:
        holder.task = task
        cancel_requested = holder.cancel_requested
    if cancel_requested:
        _deliver_cancel(holder)
    caller_cancelled = False
    try:
        await asyncio.wait({task})
    except asyncio.CancelledError:
        caller_cancelled = True
        with _guard:
            holder.cancel_requested = True
        _deliver_cancel(holder)
        await _outlast(task)
    finally:
        with _guard:
            holder.task = None
    if caller_cancelled:
        if not task.cancelled():
            task.exception()  # retrieved: the operation has dealt with it
        raise asyncio.CancelledError
    if task.cancelled() and holder.cancelled_by:
        raise BringUpCancelled(holder.kind, holder.cancelled_by)
    return task.result()


@contextmanager
def no_cancel(env_id: UUID) -> Iterator[None]:
    """Let a cancel of the running operation land only at the end of the block.

    Call it from the operation's own task; elsewhere (a holder that cannot be
    cancelled, or no holder) it does nothing. Do not nest. It does not stop the
    event loop's own shutdown.
    """
    with _guard:
        holder = _held.get(env_id)
        if holder is None or holder.task is None or (
            holder.task is not asyncio.current_task()
        ):
            holder = None
        else:
            holder.in_no_cancel = True
    if holder is None:
        yield
        return
    try:
        yield
    finally:
        with _guard:
            holder.in_no_cancel = False
    with _guard:
        cancel = holder.cancel_requested and not holder.cancel_delivered
        holder.cancel_delivered = holder.cancel_delivered or cancel
    if cancel:
        raise asyncio.CancelledError
