"""Holds that keep an environment up while a CLI request uses it.

A live hold refuses automatic suspends (``suspend_environment`` with
``still_due``), not a user's own. A suspend registers a claim for as long as it
runs. Holds and claims share one lock, so one side always sees the other:

- a hold taken before an automatic claim refuses the claim;
- a hold taken after a claim sees it, waits for it to end and then reads
  ``suspended`` (``CLIService.hold_running_environment``).

Every hold has a lease, so a holder that vanished cannot keep an environment up
for ever.

In-process only, like ``bring_up_lock``: the deployment runs one backend worker.
Thread-safe, because the suspension scheduler runs in a thread of its own.
"""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal
from uuid import UUID

#: ``exec``: a running command. ``transfer``: a workspace download or upload.
#: ``wake``: a request that only wants the environment up.
HoldKind = Literal["exec", "transfer", "wake"]


class Hold:
    """One use of an environment. Made by ``take``; compared by identity."""

    def __init__(self, env_id: UUID, kind: HoldKind) -> None:
        self.env_id = env_id
        self.kind = kind
        self._expires_at = 0.0
        self._released = False
        self._superseded = False

    @property
    def released(self) -> bool:
        return self._released

    @property
    def superseded(self) -> bool:
        """A user's suspend began while this hold was live: do not wake for it."""
        return self._superseded

    def renew(self, seconds: float) -> None:
        """Let the hold expire ``seconds`` from now.

        Revives an expired hold, but not a released one. After an expiry check
        ``suspend_claimed`` again, as for a new hold.
        """
        with _guard:
            if self._released:
                return
            self._expires_at = time.monotonic() + seconds
            _holds.setdefault(self.env_id, set()).add(self)

    def release(self) -> None:
        """End the hold. Safe to call more than once."""
        with _guard:
            self._released = True
            _drop(self)


_guard = threading.Lock()
_holds: dict[UUID, set[Hold]] = {}
_claims: dict[UUID, set[object]] = {}


def _drop(hold: Hold) -> None:
    """Call it under ``_guard``."""
    holds = _holds.get(hold.env_id, set())
    holds.discard(hold)
    if not holds:
        _holds.pop(hold.env_id, None)


def _live_holds(env_id: UUID) -> set[Hold]:
    """Call it under ``_guard``. Forgets the expired ones."""
    now = time.monotonic()
    for hold in list(_holds.get(env_id, ())):
        if hold._expires_at <= now:
            _drop(hold)
    return _holds.get(env_id, set())


def take(env_id: UUID, kind: HoldKind, lease_seconds: float) -> Hold:
    """Hold the environment. Never refused: check ``suspend_claimed`` next."""
    hold = Hold(env_id, kind)
    hold.renew(lease_seconds)
    return hold


def is_held(env_id: UUID, kind: HoldKind | None = None) -> bool:
    """Whether a live hold (of that kind) exists."""
    with _guard:
        return any(kind in (None, hold.kind) for hold in _live_holds(env_id))


@contextmanager
def claim_suspend(env_id: UUID, *, automatic: bool) -> Iterator[bool]:
    """Announce a suspend for the block.

    Yields False, with nothing announced, when ``automatic`` and the environment
    is held. A user's own suspend is never refused, and marks every live hold
    ``superseded``: a request that began before it must not undo it by waking
    the environment. A request that arrives after the claim still wakes.
    """
    claim = object()
    with _guard:
        claimed = not (automatic and _live_holds(env_id))
        if claimed:
            _claims.setdefault(env_id, set()).add(claim)
            if not automatic:
                for hold in _live_holds(env_id):
                    hold._superseded = True
    try:
        yield claimed
    finally:
        if claimed:
            with _guard:
                claims = _claims[env_id]
                claims.discard(claim)
                if not claims:
                    del _claims[env_id]


def suspend_claimed(env_id: UUID) -> bool:
    """Whether a suspend of the environment is under way or waits for its turn."""
    with _guard:
        return env_id in _claims
