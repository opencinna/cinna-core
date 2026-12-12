"""User messages API (``/api/v1/messages``), user JWT.

Every handler is a plain ``def`` on purpose: writes wait on a database lock
(``user_message_locks``), which would stall the event loop.
"""
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    File,
    Form,
    HTTPException,
    Query,
    Response,
    UploadFile,
)
from pydantic import ValidationError
from starlette.background import BackgroundTask
from starlette.responses import FileResponse, JSONResponse

from app.api.deps import CurrentUser, SessionDep
from app.models import InputTaskPublic, Message
from app.models.messages.user_message import (
    UserMessageBox,
    UserMessageCreate,
    UserMessageMakeTask,
    UserMessageOpen,
    UserMessageOpened,
    UserMessagePublic,
    UserMessagesPublic,
    UserMessageThreadPublic,
    UserMessageUpdate,
)
from app.models.messages.user_message_draft import (
    UserMessageDraftPublic,
    UserMessageDraftSend,
    UserMessageDraftSent,
    UserMessageDraftsPublic,
    UserMessageDraftStatusFilter,
    UserMessageDraftUpdate,
)
from app.models.messages.user_message_mute import UserMessageMutesPublic
from app.services.artifacts.artifact_ingest import SourceFile
from app.services.messages.user_message_draft_effects import (
    DraftEffects,
    run_draft_post_commit,
)
from app.services.messages.user_message_draft_service import (
    DraftExpired,
    UserMessageDraftService,
)
from app.services.messages.user_message_errors import (
    UserMessageError,
    user_message_errors,
)
from app.services.messages.user_message_open_service import UserMessageOpenService
from app.services.messages.user_message_post_commit import run_post_commit
from app.services.messages.user_message_send_service import UserMessageSendService
from app.services.messages.user_message_service import UserMessageService

router = APIRouter(prefix="/messages", tags=["user-messages"])


def _parse_payload(payload: str) -> UserMessageCreate:
    try:
        return UserMessageCreate.model_validate_json(payload)
    except ValidationError as exc:
        # Never echo the input: it is the message.
        raise HTTPException(
            status_code=422,
            detail=exc.errors(
                include_url=False, include_context=False, include_input=False
            ),
        ) from exc


@router.post(
    "", response_model=UserMessagePublic, status_code=201, include_in_schema=False
)
@router.post(
    "/",
    response_model=UserMessagePublic,
    status_code=201,
    responses={200: {"model": UserMessagePublic, "description": "Already sent"}},
)
def send_user_message(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    background_tasks: BackgroundTasks,
    response: Response,
    payload: str = Form(...),
    files: list[UploadFile] | None = File(None),
) -> Any:
    """Send a message to another user.

    ``payload`` is JSON: ``{client_ref, recipient_id, title, summary, body,
    reply_to?}``; each file's name is its relative path. Sending again with the
    same ``client_ref`` and content returns the first message (200).
    """
    data = _parse_payload(payload)
    uploads = files or []
    if any(not upload.filename for upload in uploads):
        raise HTTPException(status_code=422, detail="Every uploaded file needs a filename")
    with user_message_errors():
        result = UserMessageSendService.send(
            session,
            current_user,
            data,
            [SourceFile(upload.filename or "", upload.file) for upload in uploads],
        )
    if not result.created:
        response.status_code = 200
    background_tasks.add_task(run_post_commit, result.effects)
    return result.message


@router.get("", response_model=UserMessagesPublic, include_in_schema=False)
@router.get("/", response_model=UserMessagesPublic)
def list_user_messages(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    box: UserMessageBox = "inbox",
    updated_since: datetime | None = None,
    updated_since_id: uuid.UUID | None = None,
    skip: int | None = Query(None, ge=0, le=2**31 - 1),
    limit: int = Query(50, ge=1, le=100),
) -> Any:
    """List one box, newest first.

    With ``updated_since`` (and ``updated_since_id`` for ties), only what
    changed after that point, ascending by ``(updated_at, id)``; ``skip`` is
    then refused. Deletions are not part of that delta.
    """
    with user_message_errors():
        return UserMessageService.list_messages(
            session,
            current_user.id,
            box=box,
            updated_since=updated_since,
            updated_since_id=updated_since_id,
            skip=skip,
            limit=limit,
        )


# ``/mutes``, ``/threads`` and ``/drafts`` stay above ``/{message_id}``.


@router.get("/mutes", response_model=UserMessageMutesPublic)
def list_user_message_mutes(session: SessionDep, current_user: CurrentUser) -> Any:
    """The people whose messages arrive archived, without a notification."""
    return UserMessageService.list_mutes(session, current_user.id)


@router.put("/mutes/{user_id}", response_model=Message)
def mute_user(session: SessionDep, current_user: CurrentUser, user_id: uuid.UUID) -> Any:
    """Mute a person. They are not told."""
    with user_message_errors():
        UserMessageService.mute(session, current_user.id, user_id)
    return Message(message="User muted")


@router.delete("/mutes/{user_id}", response_model=Message)
def unmute_user(session: SessionDep, current_user: CurrentUser, user_id: uuid.UUID) -> Any:
    """Unmute a person. Messages already archived stay where they are."""
    UserMessageService.unmute(session, current_user.id, user_id)
    return Message(message="User unmuted")


@router.get("/threads/{thread_id}", response_model=UserMessageThreadPublic)
def get_user_message_thread(
    session: SessionDep, current_user: CurrentUser, thread_id: uuid.UUID
) -> Any:
    """The thread's messages the caller still has, oldest first."""
    with user_message_errors():
        return UserMessageService.get_thread(session, current_user.id, thread_id)


# ── Drafts (an agent or the CLI prepared them; only the owner sends) ──


def _draft_write[T](
    background_tasks: BackgroundTasks, call: Callable[[], tuple[T, DraftEffects]]
) -> T | JSONResponse:
    """Run a draft write and schedule its effects after the response.

    A write to a draft found past its expiry first expires it (committed, with
    its continuation), then answers 409 ``draft_expired``: those effects must
    run too, so that answer is a response of its own, not an exception.
    """
    try:
        result, effects = call()
    except DraftExpired as exc:
        return JSONResponse(
            status_code=409,
            content={"detail": exc.detail},
            background=BackgroundTask(run_draft_post_commit, exc.effects),
        )
    except UserMessageError as exc:
        raise HTTPException(
            status_code=exc.status, detail=exc.detail, headers=exc.headers
        ) from exc
    background_tasks.add_task(run_draft_post_commit, effects)
    return result


@router.get("/drafts", response_model=UserMessageDraftsPublic)
def list_user_message_drafts(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    status: UserMessageDraftStatusFilter = "pending",
    session_id: uuid.UUID | None = None,
    agent_message_id: uuid.UUID | None = None,
    skip: int = Query(0, ge=0, le=2**31 - 1),
    limit: int = Query(50, ge=1, le=100),
) -> Any:
    """The caller's drafts, newest first. ``pending`` leaves out expired ones."""
    return UserMessageDraftService.list_drafts(
        session,
        current_user.id,
        status=status,
        session_id=session_id,
        agent_message_id=agent_message_id,
        skip=skip,
        limit=limit,
    )


@router.get("/drafts/{draft_id}", response_model=UserMessageDraftPublic)
def get_user_message_draft(
    session: SessionDep, current_user: CurrentUser, draft_id: uuid.UUID
) -> Any:
    """One draft, with its body and, while pending, the people matching ``to``."""
    with user_message_errors():
        return UserMessageDraftService.get(session, current_user.id, draft_id)


@router.get("/drafts/{draft_id}/files/{file_id}", response_class=FileResponse)
def download_user_message_draft_file(
    session: SessionDep,
    current_user: CurrentUser,
    draft_id: uuid.UUID,
    file_id: uuid.UUID,
) -> Any:
    """A draft's file, always as a download."""
    with user_message_errors():
        path, filename = UserMessageDraftService.get_file(
            session, current_user.id, draft_id, file_id
        )
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=filename,
        content_disposition_type="attachment",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.patch("/drafts/{draft_id}", response_model=UserMessageDraftPublic)
def update_user_message_draft(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    background_tasks: BackgroundTasks,
    draft_id: uuid.UUID,
    body: UserMessageDraftUpdate,
) -> Any:
    """Edit a pending draft: recipient, title, summary, body; drop files."""
    return _draft_write(
        background_tasks,
        lambda: UserMessageDraftService.update(session, current_user.id, draft_id, body),
    )


@router.post(
    "/drafts/{draft_id}/send",
    response_model=UserMessageDraftSent,
    status_code=201,
    responses={200: {"model": UserMessageDraftSent, "description": "Already sent"}},
)
def send_user_message_draft(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    background_tasks: BackgroundTasks,
    response: Response,
    draft_id: uuid.UUID,
    body: UserMessageDraftSend,
) -> Any:
    """Send a pending draft, with last edits, as ``POST /messages`` would.

    Sending again with the same ``client_ref`` returns the same result (200).
    """

    def call() -> tuple[UserMessageDraftSent, DraftEffects]:
        sent, created, effects = UserMessageDraftService.send(
            session, current_user, draft_id, body
        )
        if not created:
            response.status_code = 200
        return sent, effects

    return _draft_write(background_tasks, call)


@router.post("/drafts/{draft_id}/decline", response_model=UserMessageDraftPublic)
def decline_user_message_draft(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    background_tasks: BackgroundTasks,
    draft_id: uuid.UUID,
) -> Any:
    """Decline a pending draft; nothing is sent. Declining again changes nothing."""
    return _draft_write(
        background_tasks,
        lambda: UserMessageDraftService.decline(session, current_user.id, draft_id),
    )


@router.get("/{message_id}", response_model=UserMessagePublic)
def get_user_message(
    session: SessionDep, current_user: CurrentUser, message_id: uuid.UUID
) -> Any:
    """One message. Does not mark it as read."""
    with user_message_errors():
        return UserMessageService.get(session, current_user.id, message_id)


@router.get("/{message_id}/files/{file_id}", response_class=FileResponse)
def download_user_message_file(
    session: SessionDep,
    current_user: CurrentUser,
    message_id: uuid.UUID,
    file_id: uuid.UUID,
) -> Any:
    """An attached file, always as a download."""
    with user_message_errors():
        path, filename = UserMessageService.get_file(
            session, current_user.id, message_id, file_id
        )
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=filename,
        content_disposition_type="attachment",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.patch("/{message_id}", response_model=UserMessagePublic)
def update_user_message(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    background_tasks: BackgroundTasks,
    message_id: uuid.UUID,
    body: UserMessageUpdate,
) -> Any:
    """Mark the caller's copy read or handled (recipient only), or (un)archive it."""
    with user_message_errors():
        message, effects = UserMessageService.update(
            session, current_user.id, message_id, body
        )
    background_tasks.add_task(run_post_commit, effects)
    return message


@router.post("/{message_id}/open", response_model=UserMessageOpened)
def open_user_message(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    background_tasks: BackgroundTasks,
    message_id: uuid.UUID,
    body: UserMessageOpen,
) -> Any:
    """Open a received message with one of the caller's agents.

    Prepares a chat (``session_id``, or a new one) with the message as
    ``message.md`` and its files, marks the chat as carrying another person's
    words, and marks the message handled. Nothing is sent: the client puts
    ``files`` and ``prefill`` in its composer.
    """
    with user_message_errors():
        opened, effects = UserMessageOpenService.open(
            session, current_user.id, message_id, body.agent_id, body.session_id
        )
    background_tasks.add_task(run_post_commit, effects)
    return opened


@router.post("/{message_id}/task", response_model=InputTaskPublic, status_code=201)
def make_task_from_user_message(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    background_tasks: BackgroundTasks,
    message_id: uuid.UUID,
    body: UserMessageMakeTask,
) -> Any:
    """Make a Backlog task for one of the caller's agents from a received message.

    The task carries ``message.md`` and the files, and runs only once its
    owner confirmed it (``approve_outside_content`` on execute). The message
    is marked handled.
    """
    with user_message_errors():
        task, effects = UserMessageOpenService.make_task(
            session, current_user.id, message_id, body.agent_id
        )
    background_tasks.add_task(run_post_commit, effects)
    return task


@router.delete("/{message_id}", response_model=Message)
def delete_user_message(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    background_tasks: BackgroundTasks,
    message_id: uuid.UUID,
) -> Any:
    """Delete the caller's copy. The other person keeps theirs."""
    with user_message_errors():
        effects = UserMessageService.delete(session, current_user.id, message_id)
    background_tasks.add_task(run_post_commit, effects)
    return Message(message="Message deleted")
