"""Per-user write locks: every write to a ``user_message_side`` row takes them.

A client syncs with a cursor on ``(updated_at, id)``. Without the lock, two
senders could commit to one recipient in the opposite order of their
timestamps, and a client polling in between would skip the earlier one for
good. So the timestamp of a write is read **after** the lock, with
``clock_timestamp()`` (``now()`` is the transaction's start).

The locks last until the transaction ends. Two rules keep that safe:

- A lock holder never awaits. Message routes are plain ``def`` and
  :func:`user_locks` ends the transaction itself instead of leaving that to the
  request's teardown. The account deletion routes are ``async def``, so they
  take the locks (``UserMessageService.before_account_delete``) in a function
  that runs on a worker thread, start to commit, and await nothing meanwhile:
  a lock held on the event loop would block it for everyone.
- Locks are taken in sorted order, all of a transaction's at once.
"""
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

from sqlalchemy import text
from sqlmodel import Session

# Keeps these keys apart from any other advisory lock on a user id.
_LOCK_NAMESPACE = 0x757365726D7367  # "usermsg"

_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, :namespace))")


def lock_users(session: Session, *user_ids: uuid.UUID | None) -> datetime:
    """Lock these users until the transaction ends; returns the time to write."""
    connection = session.connection()
    for key in sorted({str(user_id) for user_id in user_ids if user_id}):
        connection.execute(_LOCK, {"key": key, "namespace": _LOCK_NAMESPACE})
    now: datetime = connection.execute(text("SELECT clock_timestamp()")).scalar_one()
    return now.astimezone(UTC)


@contextmanager
def user_locks(session: Session, *user_ids: uuid.UUID | None) -> Iterator[datetime]:
    """Lock, run the block, then commit (roll back if it raised)."""
    try:
        yield lock_users(session, *user_ids)
        session.commit()
    except BaseException:
        session.rollback()
        raise
