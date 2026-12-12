"""
Run gate: who is running an agent right now, and who has run it before.

A command inside an agent container cannot prove which turn started it: every
process is root in one container. So core hands out the owner's GitHub token,
and forwards a plugin MCP call, only while

* a run made only of the owner's own messages is live (an *owner lease*), and
* nobody else has used the agent since the owner last allowed it
  (``agent.outsider_ran_at`` is NULL) and nobody else is using it now (no
  *outsider lease*).

Everything fails closed. A message is the owner's only when a place that
authenticated the owner stamped ``message.acting_user_id``; an unstamped message
is someone else's. The leases are per process (production runs one worker): a
second worker has no owner lease and therefore refuses.
"""
import logging
import threading
import uuid
from collections import Counter
from collections.abc import AsyncGenerator, Callable, Iterator, Sequence
from contextlib import AbstractContextManager, aclosing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import or_, text, update
from sqlmodel import Session as DbSession
from sqlmodel import select
from starlette.responses import StreamingResponse

from app.core import db as core_db
from app.models.agents.agent import Agent
from app.models.sessions.session import Session as ChatSession
from app.models.sessions.session import SessionMessage

logger = logging.getLogger(__name__)

# A recorded outsider run is re-dated when it is older than this, so that
# ``outsider_ran_at`` stays close to the latest run without a write per run.
_REMARK_AFTER = timedelta(hours=1)

# A restart drops the leases, but a turn it cut off may still be finishing in
# its container: for this long after start-up ...
_RESTART_GRACE = timedelta(minutes=10)
# ... a run recorded this recently before start-up counts as still live.
_RESTART_LOOKBACK = timedelta(hours=6)

_started_at = datetime.now(UTC)

_lock = threading.Lock()
_owner_runs: Counter[uuid.UUID] = Counter()
_outsider_runs: Counter[uuid.UUID] = Counter()


@dataclass(frozen=True, eq=False)
class _Watcher:
    callback: Callable[[], object]
    needs_owner_run: bool


_watchers: dict[uuid.UUID, set[_Watcher]] = {}


class RunRefusal(StrEnum):
    """Why the gate is closed."""

    NO_OWNER_RUN = "no_owner_run"
    SOMEONE_ELSE = "someone_else"


# ── Leases ──────────────────────────────────────────────────────────────────


@contextmanager
def _lease(runs: Counter[uuid.UUID], agent_id: uuid.UUID) -> Iterator[None]:
    """Count one live run of ``agent_id`` in ``runs``."""
    with _lock:
        runs[agent_id] += 1
    try:
        yield
    finally:
        with _lock:
            runs[agent_id] -= 1
            if runs[agent_id] <= 0:
                del runs[agent_id]


def _is_live(runs: Counter[uuid.UUID], agent_id: uuid.UUID) -> bool:
    with _lock:
        return runs[agent_id] > 0


@contextmanager
def owner_run(agent_id: uuid.UUID) -> Iterator[None]:
    """The owner is running this agent."""
    try:
        with _lease(_owner_runs, agent_id):
            yield
    finally:
        if not _is_live(_owner_runs, agent_id):
            _tell_watchers(agent_id, owner_run_ended=True)


@contextmanager
def someone_else_run(agent_id: uuid.UUID) -> Iterator[None]:
    """Somebody other than the owner is running this agent.

    Takes the lease first, then records the run and commits it, so every
    interleaving with ``allow_again`` ends closed. Enter it before anything is
    sent to the container: if the record cannot be written this raises, and the
    run must not start.

    The run is recorded again at its end. With one worker that changes nothing;
    with several it catches an ``allow_again`` in a process that could not see
    this lease.
    """
    with _lease(_outsider_runs, agent_id):
        _tell_watchers(agent_id)
        _record_outsider_run(agent_id)
        try:
            yield
        finally:
            try:
                _record_outsider_run(agent_id)
            except Exception:
                logger.exception(
                    "run gate: could not record the end of a run of agent %s", agent_id
                )


def user_access(
    agent_id: uuid.UUID, owner_id: uuid.UUID, user_id: uuid.UUID
) -> AbstractContextManager[None]:
    """Lease for direct access (terminal, CLI, API preview) by an authenticated user.

    The owner's own access is neither an owner run nor someone else's: it gets
    no token and closes nothing. Anybody else's (a superuser's) closes the gate.
    """
    return nullcontext() if user_id == owner_id else someone_else_run(agent_id)


@contextmanager
def watch(
    agent_id: uuid.UUID, callback: Callable[[], object], *, needs_owner_run: bool
) -> Iterator[None]:
    """Call ``callback`` when the gate closes: somebody else starts a run, or,
    with ``needs_owner_run``, the owner's last one ends.

    It may be called from any thread, more than once, and must not raise. Enter
    this before asking :func:`refusal`, so no closing goes unnoticed. It notices
    what this process starts; :func:`refusal` also reads the record.
    """
    watcher = _Watcher(callback, needs_owner_run)
    with _lock:
        _watchers.setdefault(agent_id, set()).add(watcher)
    try:
        yield
    finally:
        with _lock:
            watchers = _watchers[agent_id]
            watchers.discard(watcher)
            if not watchers:
                del _watchers[agent_id]


def _tell_watchers(agent_id: uuid.UUID, *, owner_run_ended: bool = False) -> None:
    with _lock:
        watchers = list(_watchers.get(agent_id, ()))
    for watcher in watchers:
        if watcher.needs_owner_run or not owner_run_ended:
            watcher.callback()


async def lease_stream(
    lease: Callable[[], AbstractContextManager[None]],
    stream: AsyncGenerator[bytes],
) -> AsyncGenerator[bytes]:
    """Hold ``lease()`` while ``stream`` is read.

    The lease is taken when the first chunk is asked for, so a response whose
    body is never read leaves none behind.
    """
    with lease():
        async with aclosing(stream):
            async for chunk in stream:
                yield chunk


class LeasedStreamingResponse(StreamingResponse):
    """A ``StreamingResponse`` that closes its body when the response ends.

    When the client goes away Starlette can leave the iterator parked at a
    ``yield``, and the lease ``lease_stream`` holds with it. Closing it here
    releases the lease.
    """

    async def __call__(self, scope, receive, send) -> None:  # type: ignore[no-untyped-def]
        try:
            await super().__call__(scope, receive, send)
        finally:
            close = getattr(self.body_iterator, "aclose", None)
            if close is not None:
                await close()


# ── The record ──────────────────────────────────────────────────────────────


def _record_outsider_run(agent_id: uuid.UUID) -> None:
    """Set ``agent.outsider_ran_at`` and commit, in a session of its own."""
    now = datetime.now(UTC)
    needs_date = Agent.outsider_ran_at.is_(None)  # type: ignore[union-attr]
    # Not right after start-up: the date of a run the restart cut off is what
    # ``allow_again`` then goes by.
    if now - _started_at >= _RESTART_GRACE:
        needs_date = or_(needs_date, Agent.outsider_ran_at < now - _REMARK_AFTER)  # type: ignore[operator]
    with core_db.create_session() as db:
        # Never wait long on a locked agent row: this runs on the event loop.
        db.execute(text("SET LOCAL lock_timeout = '5s'"))
        db.execute(
            update(Agent)
            .where(Agent.id == agent_id, needs_date)
            .values(outsider_ran_at=now)
            .execution_options(synchronize_session=False)
        )
        db.commit()


def _recorded_at(db: DbSession, agent_id: uuid.UUID) -> datetime | None:
    """``agent.outsider_ran_at`` as the database has it now."""
    return db.exec(select(Agent.outsider_ran_at).where(Agent.id == agent_id)).first()


def _may_have_survived_restart(recorded_at: datetime | None) -> bool:
    """Whether a run recorded before start-up may still be going in its container."""
    return (
        recorded_at is not None
        and datetime.now(UTC) - _started_at < _RESTART_GRACE
        and _started_at - _RESTART_LOOKBACK < recorded_at < _started_at
    )


# ── Questions ───────────────────────────────────────────────────────────────


def refusal(db: DbSession, agent: Agent) -> RunRefusal | None:
    """Why this agent gets no token now, or None. Reads the record fresh.

    Ask again right before answering: somebody else may have started meanwhile.
    """
    if _is_live(_outsider_runs, agent.id) or _recorded_at(db, agent.id) is not None:
        return RunRefusal.SOMEONE_ELSE
    if not _is_live(_owner_runs, agent.id):
        return RunRefusal.NO_OWNER_RUN
    return None


def is_someone_else_running(agent_id: uuid.UUID) -> bool:
    """Whether somebody other than the owner is running this agent just now."""
    return _is_live(_outsider_runs, agent_id)


def is_owner_running(agent_id: uuid.UUID) -> bool:
    """Whether a run made only of the owner's messages is live in this process."""
    return _is_live(_owner_runs, agent_id)


def allow_again(db: DbSession, agent: Agent) -> bool:
    """Forget that somebody else used the agent. The caller has checked the owner.

    Commits ``db``. False: somebody else is using the agent (or may be, shortly
    after a restart), and it stays closed.
    """
    agent_id = agent.id
    if _is_live(_outsider_runs, agent_id):
        return False
    if _may_have_survived_restart(_recorded_at(db, agent_id)):
        return False
    _set_recorded_at(db, agent_id, None)
    # Looked at after the commit: a run that started before it has its lease.
    if _is_live(_outsider_runs, agent_id):
        _set_recorded_at(db, agent_id, datetime.now(UTC))
        return False
    return True


def _set_recorded_at(
    db: DbSession, agent_id: uuid.UUID, value: datetime | None
) -> None:
    db.execute(
        update(Agent)
        .where(Agent.id == agent_id)
        .values(outsider_ran_at=value)
        .execution_options(synchronize_session=False)
    )
    db.commit()


# ── Stamps ──────────────────────────────────────────────────────────────────


def is_owner_batch(messages: Sequence[SessionMessage], agent: Agent | None) -> bool:
    """Whether every message of a run is the owner's."""
    return (
        agent is not None
        and bool(messages)
        and all(m.acting_user_id == agent.owner_id for m in messages)
    )


def agent_stamp(
    db: DbSession,
    source_session_id: uuid.UUID | None,
    target: Agent | None,
    *,
    sender_agent_id: uuid.UUID | None = None,
) -> uuid.UUID | None:
    """The stamp of a message one agent sends to another.

    The owner's id when the agent that ``source_session_id`` belongs to has the
    same owner and nobody else has used it; else None, so a closed agent cannot
    launder its words through an open one.

    ``sender_agent_id``: the agent whose environment made the request. Pass it
    wherever the container supplies ``source_session_id``: naming another
    agent's session earns no stamp.
    """
    if source_session_id is None or target is None:
        return None
    chat_session = db.get(ChatSession, source_session_id)
    source_id = chat_session.agent_id if chat_session else None
    if source_id is None:
        return None
    if sender_agent_id is not None and sender_agent_id != source_id:
        return None
    source_owner_id = db.exec(select(Agent.owner_id).where(Agent.id == source_id)).first()
    if source_owner_id != target.owner_id:
        return None
    if _is_live(_outsider_runs, source_id) or _recorded_at(db, source_id) is not None:
        return None
    return target.owner_id


def restamp_for_resend(
    db: DbSession,
    message: SessionMessage,
    chat_session: ChatSession,
    requester_id: uuid.UUID | None,
) -> None:
    """Clear the stamp of a message queued again, unless its owner asked for it."""
    agent = db.get(Agent, chat_session.agent_id) if chat_session.agent_id else None
    if agent is None or requester_id != agent.owner_id:
        message.acting_user_id = None
        db.add(message)
