"""Message drafts as A2A ``message_draft`` parts (user messages step 2, §8).

Loads the drafts an agent prepared with ``messages_send`` and turns them into
``MessageDraftView``s for ``a2a_event_mapper``: the live part at the end of a
turn (``A2AStreamEventHandler``) and the stored placement in task history
(``A2ATaskStore``). A view carries the draft's current status (a pending draft
past ``expires_at`` reads ``expired``), the recipient's name when resolved and
the title; never the body, the files or the recipient's email.
"""
import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

from sqlmodel import Session, col, select

from app.models import User, UserMessageDraft
from app.models.messages.user_message_draft import UserMessageDraftStatus
from app.services.a2a.a2a_event_mapper import MessageDraftView


def _status(draft: UserMessageDraft, now: datetime) -> str:
    """As ``UserMessageDraftService``: a pending draft past ``expires_at`` is expired."""
    if draft.status == UserMessageDraftStatus.PENDING and draft.expires_at <= now:
        return UserMessageDraftStatus.EXPIRED
    return draft.status


def _views(db: Session, drafts: Sequence[UserMessageDraft]) -> list[MessageDraftView]:
    recipient_ids = {d.recipient_id for d in drafts if d.recipient_id}
    names: dict[uuid.UUID, str] = {}
    if recipient_ids:
        names = {
            user_id: full_name or email
            for user_id, full_name, email in db.exec(
                select(User.id, User.full_name, User.email).where(
                    col(User.id).in_(recipient_ids)
                )
            )
        }
    now = datetime.now(UTC)
    return [
        MessageDraftView(
            draft_id=d.id,
            status=_status(d, now),
            to=names.get(d.recipient_id, d.to_text) if d.recipient_id else d.to_text,
            title=d.title,
            call_title=d.call_title,
        )
        for d in drafts
    ]


def drafts_created_since(
    db: Session, session_id: uuid.UUID, since: datetime
) -> list[MessageDraftView]:
    """The session's drafts created at or after ``since``, oldest first (live part)."""
    drafts = db.exec(
        select(UserMessageDraft)
        .where(UserMessageDraft.session_id == session_id)
        .where(col(UserMessageDraft.created_at) >= since)
        .order_by(col(UserMessageDraft.created_at))
    ).all()
    return _views(db, drafts)


def drafts_by_agent_message(
    db: Session, message_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[MessageDraftView]]:
    """Drafts by the agent row (``agent_message_id``) they were prepared in, oldest first."""
    ids = list(message_ids)
    if not ids:
        return {}
    drafts = db.exec(
        select(UserMessageDraft)
        .where(col(UserMessageDraft.agent_message_id).in_(ids))
        .order_by(col(UserMessageDraft.created_at))
    ).all()
    grouped: dict[uuid.UUID, list[MessageDraftView]] = {}
    for draft, view in zip(drafts, _views(db, drafts), strict=True):
        if draft.agent_message_id is not None:
            grouped.setdefault(draft.agent_message_id, []).append(view)
    return grouped
