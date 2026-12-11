"""What happens after a user message write has committed.

Every write returns :class:`UserMessageEffects`, and its route schedules
:func:`run_post_commit` as a background task. This is the one place that
removes purged files and the one place to notify people from: the send, the
PATCH, the DELETE and both account deletion routes all pass through it.

It runs after the response, so a muted or deleting counterpart cannot be told
apart by timing.
"""
import asyncio
import uuid
from dataclasses import dataclass

from app.services.messages.user_message_storage import UserMessageStorage


@dataclass(frozen=True)
class UserMessageRef:
    """One user's copy of one message."""

    user_id: uuid.UUID
    message_id: uuid.UUID


@dataclass(frozen=True)
class UserMessageEffects:
    # A new message in this user's inbox. None when muted (and for anything
    # but a send): the recipient then gets no event and no email.
    received: UserMessageRef | None = None
    # Copies that changed, for their owner's other devices.
    updated: tuple[UserMessageRef, ...] = ()
    # Purged messages, whose files are still on disk.
    purged_message_ids: tuple[uuid.UUID, ...] = ()


async def run_post_commit(effects: UserMessageEffects) -> None:
    for message_id in effects.purged_message_ids:
        await asyncio.to_thread(UserMessageStorage.remove_message, message_id)
