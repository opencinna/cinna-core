"""What happens after a draft write has committed.

Every draft write returns :class:`DraftEffects`; its route schedules
:func:`run_draft_post_commit` as a background task, the expiry job awaits it.
Order: remove decided drafts' folders, run the send's own effects, emit the
draft events, then start the agent turns.
"""
import asyncio
import logging
import uuid
from dataclasses import dataclass

from app.core.db import create_session
from app.models.events.event import EventType
from app.services.messages.user_message_notifier import UserMessageNotifier
from app.services.messages.user_message_post_commit import (
    UserMessageEffects,
    run_post_commit,
)
from app.services.messages.user_message_storage import UserMessageStorage
from app.utils import create_task_with_error_logging

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DraftEvent:
    created: bool
    owner_id: uuid.UUID
    draft_id: uuid.UUID
    session_id: uuid.UUID | None
    status: str


@dataclass(frozen=True)
class DraftEffects:
    events: tuple[DraftEvent, ...] = ()
    # Decided drafts, whose folders are still on disk.
    removed_draft_ids: tuple[uuid.UUID, ...] = ()
    # The message a send created.
    message: UserMessageEffects | None = None
    # Chats to start a turn in, for their continuation.
    turn_session_ids: tuple[uuid.UUID, ...] = ()

    def __add__(self, other: "DraftEffects") -> "DraftEffects":
        return DraftEffects(
            events=self.events + other.events,
            removed_draft_ids=self.removed_draft_ids + other.removed_draft_ids,
            message=self.message or other.message,
            turn_session_ids=self.turn_session_ids + other.turn_session_ids,
        )


async def run_draft_post_commit(effects: DraftEffects) -> None:
    for draft_id in effects.removed_draft_ids:
        try:
            await asyncio.to_thread(UserMessageStorage.remove_draft, draft_id)
        except Exception:
            logger.exception("Could not remove the folder of draft %s", draft_id)
    if effects.message is not None:
        await run_post_commit(effects.message)
    for event in effects.events:
        try:
            await UserMessageNotifier.emit_draft(
                EventType.USER_MESSAGE_DRAFT_CREATED
                if event.created
                else EventType.USER_MESSAGE_DRAFT_UPDATED,
                event.owner_id,
                event.draft_id,
                event.session_id,
                event.status,
            )
        except Exception:
            logger.exception("Could not emit the event of draft %s", event.draft_id)
    for session_id in effects.turn_session_ids:
        from app.services.sessions.session_service import SessionService

        # While a stream runs, initiate_stream queues the pending notice
        # behind the per-session lock.
        create_task_with_error_logging(
            SessionService.initiate_stream(
                session_id=session_id, get_fresh_db_session=create_session
            ),
            task_name=f"message_draft_continuation_{session_id}",
        )
