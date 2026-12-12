"""Telling an agent, inside its chat, what became of something it started.

A capability proposal or a message draft is decided by the user after the turn
that made it. The outcome reaches the agent as a ``[Cinna] `` user message (a
*continuation*) that carries a ``system_notice`` for clients to render.

The notice is added uncommitted: the caller commits it together with the
decision (and its own ``continuation_message_id``), so a crash between the two
cannot post twice. Whether a turn starts for it is the caller's decision.
"""
import uuid
from typing import Any

from sqlmodel import Session, col, select

from app.models.agents.agent import Agent
from app.models.sessions.session import Session as ChatSession
from app.models.sessions.session import SessionMessage
from app.services.agents import run_gate

CONTINUATION_PREFIX = "[Cinna] "


def streaming_message_id(db: Session, session_id: uuid.UUID) -> uuid.UUID | None:
    """The newest agent row still streaming: the message a tool call is in."""
    rows = db.exec(
        select(SessionMessage)
        .where(SessionMessage.session_id == session_id)
        .where(SessionMessage.role == "agent")
        .order_by(col(SessionMessage.sequence_number).desc())
        .limit(3)
    ).all()
    for row in rows:
        if (row.message_metadata or {}).get("streaming_in_progress") is True:
            return row.id
    return None


def continuation_stamp(db: Session, chat: ChatSession) -> uuid.UUID | None:
    """The owner's id if the conversation's last user message was theirs.

    The continuation carries on that message's turn, so it counts as the same
    person's (see ``run_gate``).
    """
    agent = db.get(Agent, chat.agent_id) if chat.agent_id else None
    last = db.exec(
        select(SessionMessage)
        .where(SessionMessage.session_id == chat.id, SessionMessage.role == "user")
        .order_by(col(SessionMessage.sequence_number).desc())
        .limit(1)
    ).first()
    if last is None or not run_gate.is_owner_batch([last], agent):
        return None
    return last.acting_user_id


def post_cinna_notice(
    db: Session, session_id: uuid.UUID, text: str, notice: dict[str, Any]
) -> SessionMessage | None:
    """Add ``[Cinna] <text>`` as a pending user message (uncommitted).

    ``notice`` becomes ``message_metadata.system_notice``. None when the chat
    no longer exists.
    """
    from app.services.sessions.message_service import MessageService

    chat = db.get(ChatSession, session_id)
    if chat is None:
        return None
    return MessageService.create_message(
        session=db,
        session_id=session_id,
        role="user",
        content=CONTINUATION_PREFIX + text,
        message_metadata={"system_notice": notice},
        sent_to_agent_status="pending",
        acting_user_id=continuation_stamp(db, chat),
        commit=False,
    )
