"""What happens after a user message write has committed.

Every write returns :class:`UserMessageEffects`, and its route schedules
:func:`run_post_commit` as a background task. This is the one place that
removes purged files and the one place people are notified from: the send, the
PATCH, the DELETE and both account deletion routes all pass through it.

It runs after the response, so a muted or deleting counterpart cannot be told
apart by timing. For the same reason the actor's own events go out first,
before the steps that only happen for some counterparts.
"""
import asyncio
import logging
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass

from app.services.messages.user_message_notifier import UserMessageNotifier
from app.services.messages.user_message_storage import UserMessageStorage

logger = logging.getLogger(__name__)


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


async def _attempt(step: Awaitable[object], message_id: uuid.UUID) -> None:
    """Run one step; its failure must not stop the others."""
    try:
        await step
    except Exception:
        logger.exception("Post-commit step failed for user message %s", message_id)


async def run_post_commit(effects: UserMessageEffects) -> None:
    for ref in effects.updated:
        await _attempt(
            UserMessageNotifier.emit_updated(ref.user_id, ref.message_id),
            ref.message_id,
        )
    if ref := effects.received:
        await _attempt(
            UserMessageNotifier.emit_received(ref.user_id, ref.message_id),
            ref.message_id,
        )
        await _attempt(
            UserMessageNotifier.email_received(ref.user_id, ref.message_id),
            ref.message_id,
        )
    for message_id in effects.purged_message_ids:
        await _attempt(
            asyncio.to_thread(UserMessageStorage.remove_message, message_id),
            message_id,
        )
