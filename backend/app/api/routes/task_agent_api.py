"""
Agent Task API Routes — internal endpoints called by MCP tools in agent environments.

Authentication: scoped agent-environment token via ``AgentEnvContextDep``. The
Bearer token is the env's ``AGENT_AUTH_TOKEN`` (``token_type == "agent_env"``),
bound to exactly one ``(env, agent, owner)`` triple. It is REJECTED by the
generic ``CurrentUser`` dependency — these routes are the only task surface it
can reach, and only for its own owner.

Scope model: every task service call is owner-scoped (``task.owner_id ==
ctx.owner.id``), which closes cross-owner access — a compromised container can
never touch another owner's tasks. Within the owner, the existing team model
deliberately lets an agent operate on teammates' tasks (subtasks / team scope),
so we do NOT additionally pin every task to ``ctx.agent`` (that would break team
workflows); ``ctx.agent`` is the authoritative *acting* agent identity for the
calling env, used where a route previously trusted unauthenticated derivation.

Routes:
  POST  /agent/tasks/create              — Agent creates a new standalone task
  GET   /agent/tasks/by-code/{code}      — Resolve short code to task_id UUID
  POST  /agent/tasks/current/comment     — Agent posts comment (session-resolved task)
  POST  /agent/tasks/current/status      — Agent updates status (session-resolved task)
  GET   /agent/tasks/current/details     — Agent gets details (session-resolved task)
  POST  /agent/tasks/current/subtask     — Agent creates subtask under its current task
  POST  /agent/tasks/current/delegation-result — Agent reports a delegated task's structured result
  POST  /agent/tasks/{task_id}/comment   — Agent posts comment (explicit task_id)
  POST  /agent/tasks/{task_id}/status    — Agent updates task status (explicit task_id)
  POST  /agent/tasks/{task_id}/subtask   — Agent creates subtask (explicit task_id)
  GET   /agent/tasks/my-tasks            — Agent lists assigned tasks
  GET   /agent/tasks/{task_id}/details   — Agent gets task detail (explicit task_id)
"""
import logging
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException

from app.api.deps import AgentEnvContext, AgentEnvContextDep, SessionDep
from app.models import (
    InputTask,
    InputTasksPublicExtended,
    AgentTaskCreate,
    AgentTaskStatusUpdate,
    AgentSubtaskCreate,
    AgentTaskOperationResponse,
    AgentCommentResponse,
    AgentTaskCommentCreate,
    Session,
)
from app.services.tasks.input_task_service import (
    InputTaskService,
    InputTaskError,
    PermissionDeniedError,
    ValidationError,
)
from app.services.tasks.task_comment_service import TaskCommentService, AgentCommentResult
from app.models.tasks.delegation import AgentDelegationReport, DelegationResultPublic
from app.services.tasks.delegation_service import DelegationService

logger = logging.getLogger(__name__)

router = APIRouter(tags=["agent-tasks"])


@router.post('/agent/tasks/current/delegation-result', response_model=DelegationResultPublic)
def agent_report_delegation(
    data: AgentDelegationReport, db_session: SessionDep, ctx: AgentEnvContextDep,
) -> Any:
    """Report only for this authenticated environment's current task session."""
    try:
        task = _resolve_task_from_session(db_session, data.source_session_id, ctx)
        return DelegationService.report(
            db_session, task.id, data, data.source_session_id, changed_by_agent_id=ctx.agent.id,
        )
    except InputTaskError as error:
        _handle_error(error)


def _handle_error(e: InputTaskError) -> None:
    """Convert service exceptions to HTTP exceptions."""
    raise HTTPException(status_code=e.status_code, detail=e.message)


def _resolve_task_from_session(
    db_session, session_id: uuid.UUID, ctx: AgentEnvContext,
) -> InputTask:
    """Resolve the current task linked to a session, scoped to the calling env.

    Uses Session.source_task_id (immutable FK set at session creation) rather
    than InputTask.session_id which is overwritten on task re-execution and
    would break resolution for agents still running in older sessions.

    Security: the ``source_session_id`` is supplied by the (untrusted) container,
    so we MUST verify the session — and the task it resolves to — belong to the
    env's owner before acting. The session must additionally belong to the env's
    own agent (a session always runs for exactly one agent). Without this a
    compromised container could drive comment/status/subtask actions against
    another owner's task by guessing a session UUID.
    """
    session_obj = db_session.get(Session, session_id)
    if not session_obj:
        raise ValidationError("Session not found")
    # Scope the session to this env's owner + agent.
    if session_obj.user_id != ctx.owner.id or session_obj.agent_id != ctx.agent.id:
        raise PermissionDeniedError("Session does not belong to this environment")
    if not session_obj.source_task_id:
        raise ValidationError("No task linked to this session")
    task = db_session.get(InputTask, session_obj.source_task_id)
    if not task:
        raise ValidationError("No task linked to this session")
    # Defense-in-depth: the linked task must also belong to the env's owner.
    if task.owner_id != ctx.owner.id:
        raise PermissionDeniedError("Task does not belong to this environment")
    return task


def _build_agent_comment_response(
    task: InputTask, result: AgentCommentResult,
) -> AgentCommentResponse:
    """Map service result to agent-facing response model."""
    message = None
    if result.attachments_failed > 0:
        message = (
            f"{result.attachments_failed} of "
            f"{result.attachments_created + result.attachments_failed} "
            f"file(s) could not be attached. "
            f"Check that the file paths exist in the agent workspace."
        )
    return AgentCommentResponse(
        comment_id=str(result.comment.id),
        task=task.short_code or "",
        attachments_count=result.attachments_created,
        failed_attachments=result.attachments_failed,
        message=message,
    )


@router.post("/agent/tasks/create", response_model=AgentTaskOperationResponse)
async def agent_create_task(
    *,
    db_session: SessionDep,
    ctx: AgentEnvContextDep,
    data: AgentTaskCreate,
) -> Any:
    """
    Agent creates a new standalone task.

    If assigned_to is provided, resolves agent by name and auto-executes.
    For team agents, the task inherits team context from the calling session's task.

    For environments built before the Cinna Task Protocol (their ``create_task`` tool). Current environments call the `cinna` server's tasks_create, served by ``/agent/tasks/protocol/*``.
    """
    try:
        task, resolved_name = await InputTaskService.create_task_from_agent(
            db_session=db_session,
            user_id=ctx.owner.id,
            data=data,
            sender_agent_id=ctx.agent.id,
        )
        return AgentTaskOperationResponse(
            success=True,
            task=task.short_code,
            assigned_to=resolved_name,
            message=f"Task {task.short_code} created",
        )
    except InputTaskError as e:
        _handle_error(e)


@router.get("/agent/tasks/by-code/{short_code}")
def agent_resolve_task_by_code(
    *,
    db_session: SessionDep,
    ctx: AgentEnvContextDep,
    short_code: str,
) -> Any:
    """
    Resolve a task short code (e.g. HR-17) to a task_id UUID.

    Called by MCP tools that accept a short_code param and need the UUID
    for subsequent API calls.
    """
    try:
        task = InputTaskService.get_task_by_short_code(
            db_session=db_session,
            short_code=short_code,
            user_id=ctx.owner.id,
        )
        return {"task_id": str(task.id), "short_code": task.short_code}
    except InputTaskError as e:
        _handle_error(e)


@router.post("/agent/tasks/current/comment", response_model=AgentCommentResponse)
async def agent_add_comment_current(
    *,
    db_session: SessionDep,
    ctx: AgentEnvContextDep,
    data: AgentTaskCommentCreate,
) -> Any:
    """
    Agent posts a comment on its current task (resolved from session).

    For environments built before the Cinna Task Protocol (their ``add_comment`` tool). Current environments call the `cinna` server's tasks_comment, served by ``/agent/tasks/protocol/*``.
    """
    try:
        if not data.source_session_id:
            raise ValidationError("source_session_id is required")
        task = _resolve_task_from_session(db_session, data.source_session_id, ctx)
        result = TaskCommentService.add_comment_from_agent(
            db_session=db_session,
            task_id=task.id,
            agent_id=task.selected_agent_id,
            data=data,
        )
        return _build_agent_comment_response(task, result)
    except InputTaskError as e:
        _handle_error(e)


@router.post("/agent/tasks/current/status", response_model=AgentTaskOperationResponse)
async def agent_update_status_current(
    *,
    db_session: SessionDep,
    ctx: AgentEnvContextDep,
    data: AgentTaskStatusUpdate,
) -> Any:
    """
    Agent updates status of its current task (resolved from session).

    For environments built before the Cinna Task Protocol (their ``update_status`` tool). Current environments call the `cinna` server's tasks_report / tasks_update, served by ``/agent/tasks/protocol/*``.
    """
    try:
        if not data.source_session_id:
            raise ValidationError("source_session_id is required")
        task = _resolve_task_from_session(db_session, data.source_session_id, ctx)
        if not task.selected_agent_id:
            raise ValidationError("Current task has no assigned agent")
        updated = InputTaskService.update_task_status_from_agent(
            db_session=db_session,
            task_id=task.id,
            agent_id=task.selected_agent_id,
            data=data,
        )
        return AgentTaskOperationResponse(
            success=True,
            task=updated.short_code,
            message=f"Status updated to {data.status}",
        )
    except InputTaskError as e:
        _handle_error(e)


@router.get("/agent/tasks/current/details")
async def agent_get_task_details_current(
    db_session: SessionDep,
    ctx: AgentEnvContextDep,
    source_session_id: uuid.UUID,
) -> Any:
    """
    Agent gets details of its current task (resolved from session).

    For environments built before the Cinna Task Protocol (their ``get_details`` tool). Current environments call the `cinna` server's tasks_get, served by ``/agent/tasks/protocol/*``.
    Automatically uploads task files to the calling agent's workspace.
    """
    try:
        task = _resolve_task_from_session(db_session, source_session_id, ctx)
        details = InputTaskService.get_agent_task_details(
            db_session=db_session,
            task_id=task.id,
            user_id=ctx.owner.id,
        )
        return await InputTaskService.upload_task_files_to_agent_env(
            db_session, details, source_session_id,
        )
    except InputTaskError as e:
        _handle_error(e)


@router.post("/agent/tasks/current/subtask", response_model=AgentTaskOperationResponse)
async def agent_create_subtask_current(
    *,
    db_session: SessionDep,
    ctx: AgentEnvContextDep,
    data: AgentSubtaskCreate,
) -> Any:
    """
    Agent creates a subtask under its current task (resolved from session).

    For environments built before the Cinna Task Protocol (their ``create_subtask`` tool). Current environments call the `cinna` server's tasks_create with `parent`, served by ``/agent/tasks/protocol/*``.
    """
    try:
        if not data.source_session_id:
            raise ValidationError("source_session_id is required")
        current_task = _resolve_task_from_session(db_session, data.source_session_id, ctx)
        if not current_task.selected_agent_id:
            raise ValidationError("Current task has no assigned agent")

        subtask = InputTaskService.create_subtask(
            db_session=db_session,
            parent_task_id=current_task.id,
            creating_agent_id=current_task.selected_agent_id,
            data=data,
            sender_agent_id=ctx.agent.id,
        )
        return AgentTaskOperationResponse(
            success=True,
            task=subtask.short_code,
            parent_task=current_task.short_code,
            assigned_to=data.assigned_to,
            message=f"Subtask {subtask.short_code} created under {current_task.short_code}",
        )
    except InputTaskError as e:
        _handle_error(e)


@router.post("/agent/tasks/{task_id}/comment", response_model=AgentCommentResponse)
async def agent_add_comment(
    *,
    db_session: SessionDep,
    ctx: AgentEnvContextDep,
    task_id: uuid.UUID,
    data: AgentTaskCommentCreate,
) -> Any:
    """
    Agent posts a comment on a task (with optional workspace file attachments).

    For environments built before the Cinna Task Protocol (their ``add_comment`` tool). Current environments call the `cinna` server's tasks_comment, served by ``/agent/tasks/protocol/*``.
    """
    try:
        task = InputTaskService.get_task_with_ownership_check(
            db_session=db_session,
            task_id=task_id,
            user_id=ctx.owner.id,
        )
        result = TaskCommentService.add_comment_from_agent(
            db_session=db_session,
            task_id=task_id,
            agent_id=task.selected_agent_id,
            data=data,
        )
        return _build_agent_comment_response(task, result)
    except InputTaskError as e:
        _handle_error(e)


@router.post("/agent/tasks/{task_id}/status", response_model=AgentTaskOperationResponse)
async def agent_update_status(
    *,
    db_session: SessionDep,
    ctx: AgentEnvContextDep,
    task_id: uuid.UUID,
    data: AgentTaskStatusUpdate,
) -> Any:
    """
    Agent explicitly updates task status.

    Only for edge cases: blocked, completed (explicit), cancelled.
    Standard transitions (in_progress, completed) are handled automatically
    by the backend session lifecycle events.

    For environments built before the Cinna Task Protocol (their ``update_status`` tool). Current environments call the `cinna` server's tasks_report / tasks_update, served by ``/agent/tasks/protocol/*``.
    """
    try:
        task = InputTaskService.get_task_with_ownership_check(
            db_session=db_session,
            task_id=task_id,
            user_id=ctx.owner.id,
        )
        if not task.selected_agent_id:
            raise ValidationError("Task has no assigned agent")

        updated = InputTaskService.update_task_status_from_agent(
            db_session=db_session,
            task_id=task_id,
            agent_id=task.selected_agent_id,
            data=data,
        )
        return AgentTaskOperationResponse(
            success=True,
            task=updated.short_code,
            message=f"Status updated to {data.status}",
        )
    except InputTaskError as e:
        _handle_error(e)


@router.post("/agent/tasks/{task_id}/subtask", response_model=AgentTaskOperationResponse)
async def agent_create_subtask(
    *,
    db_session: SessionDep,
    ctx: AgentEnvContextDep,
    task_id: uuid.UUID,
    data: AgentSubtaskCreate,
) -> Any:
    """
    Agent creates a subtask (team context required).

    Validates team membership and connection topology before creating the subtask.

    For environments built before the Cinna Task Protocol (their ``create_subtask`` tool). Current environments call the `cinna` server's tasks_create with `parent`, served by ``/agent/tasks/protocol/*``.
    """
    try:
        task = InputTaskService.get_task_with_ownership_check(
            db_session=db_session,
            task_id=task_id,
            user_id=ctx.owner.id,
        )
        if not task.selected_agent_id:
            raise ValidationError("Task has no assigned agent")

        subtask = InputTaskService.create_subtask(
            db_session=db_session,
            parent_task_id=task_id,
            creating_agent_id=task.selected_agent_id,
            data=data,
            sender_agent_id=ctx.agent.id,
        )
        return AgentTaskOperationResponse(
            success=True,
            task=subtask.short_code,
            parent_task=task.short_code,
            assigned_to=data.assigned_to,
            message=f"Subtask {subtask.short_code} created under {task.short_code}",
        )
    except InputTaskError as e:
        _handle_error(e)


@router.get("/agent/tasks/my-tasks", response_model=InputTasksPublicExtended)
def agent_list_tasks(
    db_session: SessionDep,
    ctx: AgentEnvContextDep,
    status: str | None = None,
    scope: str = "assigned",
) -> Any:
    """
    Agent lists tasks assigned to them or created by them.

    scope values:
    - "assigned" (default): tasks where selected_agent_id matches the calling agent
    - "created": tasks created by this agent (agent_initiated=True from this agent)
    - "team": all tasks in the agent's team

    For environments built before the Cinna Task Protocol (their ``list_tasks`` tool). Current environments call the `cinna` server's tasks_list, served by ``/agent/tasks/protocol/*``.
    """
    try:
        data, count = InputTaskService.list_agent_tasks(
            db_session=db_session,
            user_id=ctx.owner.id,
            status=status,
            scope=scope,
        )
        return InputTasksPublicExtended(data=data, count=count)
    except InputTaskError as e:
        _handle_error(e)


@router.get("/agent/tasks/{task_id}/details")
async def agent_get_task_details(
    db_session: SessionDep,
    ctx: AgentEnvContextDep,
    task_id: uuid.UUID,
    source_session_id: uuid.UUID | None = None,
) -> Any:
    """
    Agent gets full task details including recent comments and subtask progress.

    For environments built before the Cinna Task Protocol (their ``get_details`` tool). Current environments call the `cinna` server's tasks_get, served by ``/agent/tasks/protocol/*``.
    Returns a simplified view optimized for agent consumption.
    Automatically uploads task files to the calling agent's workspace when
    source_session_id is provided.
    """
    try:
        details = InputTaskService.get_agent_task_details(
            db_session=db_session,
            task_id=task_id,
            user_id=ctx.owner.id,
        )
        if source_session_id:
            return await InputTaskService.upload_task_files_to_agent_env(
                db_session, details, source_session_id,
            )
        # No session to upload to — strip internal storage paths
        details.pop("files", None)
        return details
    except InputTaskError as e:
        _handle_error(e)
