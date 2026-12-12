"""The agent's ``messages_send`` tool, called by env-core (``AgentEnvContextDep``).

``POST /agent/messages/drafts`` prepares a draft for the agent owner to
approve; nothing is sent. The answer is only ``{status, draft_id, message}``:
agents never read messages (D6). Refusals are HTTP errors whose ``detail`` is
a bare code (``invalid_session``, ``not_owner_run``, ``building_mode``,
``recipient_self``, ``reply_to_not_opened``, ``reply_recipient_mismatch``,
``recipient_unavailable``, ``too_many_drafts``) or a sentence (file refusals).

A plain ``def``: the workspace pull runs on the event loop from this thread.
"""
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Response

from app.api.deps import AgentEnvContextDep, SessionDep
from app.models.messages.user_message_draft import (
    AgentMessageDraftCreate,
    UserMessageDraftCreated,
)
from app.services.messages.user_message_draft_effects import run_draft_post_commit
from app.services.messages.user_message_draft_service import UserMessageDraftService
from app.services.messages.user_message_errors import user_message_errors

router = APIRouter(prefix="/agent/messages", tags=["agent-messages"])


@router.post("/drafts", response_model=UserMessageDraftCreated, status_code=201)
def agent_create_message_draft(
    *,
    body: AgentMessageDraftCreate,
    db: SessionDep,
    ctx: AgentEnvContextDep,
    background_tasks: BackgroundTasks,
    response: Response,
) -> Any:
    """Prepare a message for the owner to approve (``messages_send``)."""
    response.headers["Cache-Control"] = "no-store"
    with user_message_errors():
        created, effects = UserMessageDraftService.create_from_agent(
            db, agent=ctx.agent, environment=ctx.environment, data=body
        )
    background_tasks.add_task(run_draft_post_commit, effects)
    return created
