"""Run gate: leases, the record's order, allow-again interleavings, restart.

No database: ``FakeDb`` holds one agent's ``outsider_ran_at``. What the marks
look like on real rows, and every entry point that takes a lease, is covered in
tests/api/agents/sessions/run_gate_test.py.
"""
import asyncio
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.models.sessions.session import MessageCreate, MessagePublic
from app.services.agents import run_gate

OWNER = uuid.uuid4()
AGENT = uuid.uuid4()
OTHER_AGENT = uuid.uuid4()


class FakeDb:
    """The one column ``run_gate`` reads and writes, plus a log of what happened."""

    def __init__(self) -> None:
        self.outsider_ran_at: datetime | None = None
        self.log: list[str] = []
        self.on_commit: Callable[[], None] = lambda: None
        self.fail = False
        self._pending: list[datetime | None] = []

    def __enter__(self) -> "FakeDb":
        return self

    def __exit__(self, *args: object) -> None:
        self._pending.clear()

    def execute(self, statement: object) -> None:
        if not getattr(statement, "is_update", False):
            return  # SET LOCAL lock_timeout
        if self.fail:
            raise RuntimeError("canceling statement due to lock timeout")
        self._pending.append(statement.compile().params["outsider_ran_at"])
        self.log.append("execute")

    def commit(self) -> None:
        for value in self._pending:
            self.outsider_ran_at = value
        self._pending.clear()
        self.log.append("commit")
        hook, self.on_commit = self.on_commit, lambda: None
        hook()

    def exec(self, _statement: object) -> SimpleNamespace:
        return SimpleNamespace(first=lambda: self.outsider_ran_at)


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeDb]:
    fake = FakeDb()
    monkeypatch.setattr("app.core.db.create_session", lambda: fake)
    # Long after start-up, unless a test says otherwise.
    monkeypatch.setattr(run_gate, "_started_at", datetime.now(UTC) - timedelta(days=1))
    run_gate._owner_runs.clear()
    run_gate._outsider_runs.clear()
    yield fake
    run_gate._owner_runs.clear()
    run_gate._outsider_runs.clear()


def _agent(agent_id: uuid.UUID = AGENT) -> SimpleNamespace:
    return SimpleNamespace(id=agent_id, owner_id=OWNER)


def _refusal(db: FakeDb, agent_id: uuid.UUID = AGENT) -> str | None:
    return run_gate.refusal(db, _agent(agent_id))


def _no_leases() -> bool:
    return not run_gate._owner_runs and not run_gate._outsider_runs


# ── Leases ──────────────────────────────────────────────────────────────────


def test_an_owner_run_opens_the_gate_for_its_own_agent_until_the_last_one_ends(
    db: FakeDb,
) -> None:
    assert _refusal(db) == "no_owner_run"
    with run_gate.owner_run(AGENT):
        assert _refusal(db) is None
        assert _refusal(db, OTHER_AGENT) == "no_owner_run"
        with run_gate.owner_run(AGENT):  # re-entrant
            assert _refusal(db) is None
        assert _refusal(db) is None
    assert _refusal(db) == "no_owner_run"
    assert db.log == []  # an owner run writes nothing
    assert _no_leases()


@pytest.mark.parametrize("lease", ["owner_run", "someone_else_run"])
@pytest.mark.usefixtures("db")
def test_a_lease_is_given_back_when_the_run_raises(lease: str) -> None:
    with pytest.raises(asyncio.CancelledError):
        with getattr(run_gate, lease)(AGENT):
            raise asyncio.CancelledError
    assert _no_leases()


def test_someone_elses_run_closes_the_gate_even_while_the_owner_runs(db: FakeDb) -> None:
    with run_gate.owner_run(AGENT):
        with run_gate.someone_else_run(AGENT):
            # The live lease alone refuses, whatever the column says.
            db.outsider_ran_at = None
            assert _refusal(db) == "someone_else"
        # Marked again at the end, so it stays closed for the owner's live run ...
        assert _refusal(db) == "someone_else"
    # ... and for the next one. SOMEONE_ELSE wins over NO_OWNER_RUN.
    assert _refusal(db) == "someone_else"
    with run_gate.owner_run(AGENT):
        assert _refusal(db) == "someone_else"


def test_the_lease_comes_before_the_mark_and_the_mark_before_the_run(
    db: FakeDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    def create_session() -> FakeDb:
        db.log.append(f"mark, {run_gate._outsider_runs[AGENT]} live")
        return db

    monkeypatch.setattr("app.core.db.create_session", create_session)
    with run_gate.someone_else_run(AGENT):
        db.log.append("run")
    assert db.log == [
        "mark, 1 live", "execute", "commit", "run", "mark, 1 live", "execute", "commit",
    ]
    assert _no_leases()


def test_a_run_that_cannot_be_recorded_does_not_start(db: FakeDb) -> None:
    db.fail = True
    started = False
    with pytest.raises(RuntimeError, match="lock timeout"):
        with run_gate.someone_else_run(AGENT):
            started = True
    assert started is False
    assert _no_leases()


def test_failing_to_record_the_end_of_a_run_is_not_the_runs_failure(db: FakeDb) -> None:
    with run_gate.someone_else_run(AGENT):
        db.fail = True
    assert db.outsider_ran_at is not None  # from the start
    assert _no_leases()


def test_user_access_is_the_owners_for_free_and_closes_for_anybody_else(db: FakeDb) -> None:
    with run_gate.user_access(AGENT, OWNER, OWNER):
        assert _refusal(db) == "no_owner_run"  # neither opens nor closes
    assert db.log == []
    with run_gate.user_access(AGENT, OWNER, uuid.uuid4()):
        assert _refusal(db) == "someone_else"
    assert db.outsider_ran_at is not None


def test_a_streamed_response_holds_its_lease_only_while_it_is_read(db: FakeDb) -> None:
    closed: list[str] = []

    async def body():
        try:
            yield b"a"
            yield b"b"
        finally:
            closed.append("inner")

    def stream():
        return run_gate.lease_stream(lambda: run_gate.someone_else_run(AGENT), body())

    async def scenario() -> None:
        # Never read: no lease, no mark.
        unread = stream()
        assert _no_leases() and db.log == []
        await unread.aclose()
        assert _no_leases() and db.outsider_ran_at is None

        # Read to the end.
        chunks = []
        async for chunk in stream():
            assert run_gate._outsider_runs[AGENT] == 1
            chunks.append(chunk)
        assert chunks == [b"a", b"b"] and _no_leases() and closed == ["inner"]

        # The client goes away after the first chunk.
        left = stream()
        assert await anext(left) == b"a"
        assert run_gate._outsider_runs[AGENT] == 1
        await left.aclose()
        assert _no_leases() and closed == ["inner", "inner"]

    asyncio.run(scenario())


# ── Allow again ─────────────────────────────────────────────────────────────


def test_allow_again_clears_the_record(db: FakeDb) -> None:
    with run_gate.someone_else_run(AGENT):
        pass
    assert run_gate.allow_again(db, _agent()) is True
    with run_gate.owner_run(AGENT):
        assert _refusal(db) is None


def test_allow_again_with_a_live_run_stays_closed(db: FakeDb) -> None:
    """Order 1: the run is live when the owner asks."""
    with run_gate.someone_else_run(AGENT):
        assert run_gate.allow_again(db, _agent()) is False
        assert db.outsider_ran_at is not None
    with run_gate.owner_run(AGENT):
        assert _refusal(db) == "someone_else"


def test_a_run_that_starts_during_allow_again_leaves_the_agent_closed(db: FakeDb) -> None:
    """Order 2: the run starts right after the clear is committed."""
    with run_gate.someone_else_run(AGENT):
        pass
    late = run_gate.someone_else_run(AGENT)
    db.on_commit = lambda: late.__enter__() and None
    assert run_gate.allow_again(db, _agent()) is False
    assert db.outsider_ran_at is not None
    late.__exit__(None, None, None)
    assert _refusal(db) == "someone_else"


def test_a_run_whose_mark_is_late_still_closes_after_allow_again(
    db: FakeDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Order 3: allow-again falls between the run's lease and its mark."""
    asked: list[bool] = []

    def create_session() -> FakeDb:
        if not asked:
            asked.append(run_gate.allow_again(db, _agent()))
        return db

    monkeypatch.setattr("app.core.db.create_session", create_session)
    with run_gate.someone_else_run(AGENT):
        assert asked == [False]
        assert db.outsider_ran_at is not None
    assert _refusal(db) == "someone_else"


def test_the_end_of_a_run_closes_again_what_another_process_allowed(db: FakeDb) -> None:
    with run_gate.someone_else_run(AGENT):
        db.outsider_ran_at = None  # a worker that cannot see this lease
    assert db.outsider_ran_at is not None


@pytest.mark.parametrize(
    ("up_for", "ran_before_start", "allowed"),
    [
        (timedelta(minutes=1), timedelta(minutes=5), False),
        (timedelta(minutes=1), timedelta(hours=5, minutes=59), False),
        (timedelta(minutes=1), timedelta(hours=6, minutes=1), True),
        (timedelta(minutes=9), timedelta(minutes=5), False),
        (timedelta(minutes=11), timedelta(minutes=5), True),
        # Recorded after start-up: a live run would hold a lease.
        (timedelta(minutes=5), -timedelta(minutes=1), True),
    ],
)
def test_allow_again_after_a_restart(
    db: FakeDb,
    monkeypatch: pytest.MonkeyPatch,
    up_for: timedelta,
    ran_before_start: timedelta,
    allowed: bool,
) -> None:
    started_at = datetime.now(UTC) - up_for
    monkeypatch.setattr(run_gate, "_started_at", started_at)
    db.outsider_ran_at = started_at - ran_before_start
    assert run_gate.allow_again(db, _agent()) is allowed
    assert (db.outsider_ran_at is None) is allowed


# ── Whose run ───────────────────────────────────────────────────────────────


def test_a_batch_is_the_owners_only_if_every_message_is() -> None:
    def batch(*stamps: uuid.UUID | None) -> list[SimpleNamespace]:
        return [SimpleNamespace(acting_user_id=stamp) for stamp in stamps]

    assert run_gate.is_owner_batch(batch(OWNER), _agent()) is True
    assert run_gate.is_owner_batch(batch(OWNER, OWNER), _agent()) is True
    for stamps in ((), (None,), (uuid.uuid4(),), (OWNER, None), (None, OWNER)):
        assert run_gate.is_owner_batch(batch(*stamps), _agent()) is False, stamps
    assert run_gate.is_owner_batch(batch(OWNER), None) is False


def test_no_client_can_send_or_see_the_stamp() -> None:
    assert "acting_user_id" not in MessageCreate.model_fields
    assert "acting_user_id" not in MessagePublic.model_fields


def test_allow_again_is_refused_first_while_an_outsider_lease_is_live(db: FakeDb) -> None:
    """A live lease means no write at all: neither the clear nor a re-mark."""
    marked = datetime.now(UTC) - timedelta(hours=2)
    db.outsider_ran_at = marked
    with run_gate._lease(run_gate._outsider_runs, AGENT):
        db.log.clear()
        assert run_gate.allow_again(db, _agent()) is False
        assert db.log == []
        assert db.outsider_ran_at == marked
