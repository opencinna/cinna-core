"""Tells people about user messages: Socket.IO events and the email.

Called from :func:`.user_message_post_commit.run_post_commit` only. Events carry
the message id and nothing else; the email carries the sender's name and the
title, and neither the summary, the body nor the file names.
"""
import logging
import uuid

import anyio.to_thread
from sqlmodel import select

from app.core.config import settings
from app.core.db import create_session
from app.models.events.event import EventType
from app.models.messages.user_message import UserMessage
from app.models.users.user import User
from app.services.events.event_service import event_service
from app.services.notifications.notification_catalog import NotificationType
from app.services.notifications.notification_service import SystemNotificationService
from app.services.users.email_confirmation_service import EmailConfirmationService
from app.utils import EmailData

logger = logging.getLogger(__name__)


class UserMessageNotifier:
    @staticmethod
    async def emit_received(user_id: uuid.UUID, message_id: uuid.UUID) -> None:
        await event_service.emit_event(
            EventType.USER_MESSAGE_RECEIVED,
            meta={"message_id": str(message_id)},
            user_id=user_id,
        )

    @staticmethod
    async def emit_updated(user_id: uuid.UUID, message_id: uuid.UUID) -> None:
        await event_service.emit_event(
            EventType.USER_MESSAGE_UPDATED,
            meta={"message_id": str(message_id)},
            user_id=user_id,
        )

    @staticmethod
    async def emit_draft(
        event_type: str,
        owner_id: uuid.UUID,
        draft_id: uuid.UUID,
        session_id: uuid.UUID | None,
        status: str,
    ) -> None:
        """A draft's event, to its owner only; no content (I4)."""
        await event_service.emit_event(
            event_type,
            meta={
                "draft_id": str(draft_id),
                "session_id": str(session_id) if session_id else None,
                "status": status,
            },
            user_id=owner_id,
        )

    @staticmethod
    async def email_received(user_id: uuid.UUID, message_id: uuid.UUID) -> None:
        # The queries and the render run in a worker thread so that neither
        # the load nor a muted sender's early exit shows on the event loop.
        try:
            job = await anyio.to_thread.run_sync(
                UserMessageNotifier._prepare_email, user_id, message_id
            )
        except Exception as e:
            logger.error(f"Failed to prepare message email: {e}", exc_info=True)
            return
        if job is None:
            return
        context, recipient, email_data = job
        SystemNotificationService.schedule_send(
            user_id=user_id,
            notification_type=NotificationType.USER_MESSAGE,
            context=context,
            recipient=recipient,
            email_data=email_data,
        )

    @staticmethod
    def _prepare_email(
        user_id: uuid.UUID, message_id: uuid.UUID
    ) -> tuple[dict, str, EmailData] | None:
        with create_session() as session:
            # Two columns only: a failure here must not carry the body in its
            # frame locals.
            row = session.exec(
                select(UserMessage.sender_id, UserMessage.title).where(
                    UserMessage.id == message_id
                )
            ).first()
            if row is None or row.sender_id is None:
                return None
            sender_id, title = row
            sender = session.get(User, sender_id)
            # ``prepare`` gates the recipient. An unconfirmed account must not
            # make the platform email anyone either, so its message only arrives.
            if sender is None or not EmailConfirmationService.is_outbound_email_allowed(
                sender
            ):
                return None
            context = {
                "project_name": settings.PROJECT_NAME,
                "sender_name": sender.full_name or sender.email,
                "title": title,
                "link": f"{settings.FRONTEND_HOST}/message/{message_id}",
                # Not rendered: the dedup key.
                "message_id": str(message_id),
            }
            prepared = SystemNotificationService.prepare(
                session,
                user_id=user_id,
                notification_type=NotificationType.USER_MESSAGE,
                context=context,
            )
            if prepared is None:
                return None
            recipient, email_data = prepared
            return context, recipient, email_data
