import logging
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, status
from pydantic import BaseModel
from sqlmodel import Session

from app.api.deps import (
    AgentEnvContextDep,
    CurrentUser,
    EnvConsoleContext,
    SessionDep,
    get_env_console_context_ws,
)
from app.models import (
    AgentEnvironment,
    AgentEnvironmentUpdate,
    AgentEnvironmentReconfigure,
    AgentEnvironmentPublic,
    AgentEnvActionLogDetailPublic,
    AgentEnvActionLogPublic,
    AgentEnvActionLogsPublic,
    UsageIntentResponse,
    Message,
)
from app.services.agents import run_gate
from app.services.environments.agent_env_action_log_service import (
    AgentEnvActionLogService,
)
from app.services.environments.environment_service import (
    EnvironmentService,
    AgentEnvironmentError,
)
from app.services.environments.env_audit import (
    EnvAuditWriter,
    actor_from_ui,
    env_action_context,
)
from app.services.environments.env_audit.catalog import (
    ACTION_LOGS_SNAPSHOT,
    TRIGGER_ENV_RECONFIGURE,
)

router = APIRouter(prefix="/environments", tags=["environments"])

# Browser-facing WebSocket routes (web terminal + live logs follow) live under a
# dedicated ``/env-console`` prefix rather than ``/environments`` so the reverse
# proxy can enable WebSocket upgrade with a single prefix ``location`` block
# without touching the REST environment endpoints. See
# ``docs/infrastructure/nginx_setup.md``.
console_ws_router = APIRouter(prefix="/env-console", tags=["environments"])
logger = logging.getLogger(__name__)


def _handle_service_error(e: AgentEnvironmentError) -> None:
    raise HTTPException(status_code=e.status_code, detail=e.message)


@router.get("/{id}", response_model=AgentEnvironmentPublic)
def get_environment(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Any:
    """
    Get environment details.
    """
    try:
        environment, _ = EnvironmentService.get_environment_with_access_check(
            session, id, current_user.id, current_user.is_superuser
        )
        return EnvironmentService.to_public_with_health(session, environment)
    except AgentEnvironmentError as e:
        _handle_service_error(e)


@router.post("/{id}/usage-intent", response_model=UsageIntentResponse)
def register_environment_usage_intent(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Any:
    """
    Signal intent to use an environment (REST fallback for the WebSocket
    ``agent_usage_intent`` event).

    Bumps ``last_activity_at`` and triggers background activation when the
    resolved environment is suspended. Unlike the WebSocket handler, this route
    enforces ownership/access control (mirrors ``GET /environments/{id}``).
    """
    from app.services.environments.usage_intent import register_usage_intent

    # Access control: same check used by GET /environments/{id}. Raises 404/403
    # via AgentEnvironmentError if the user may not access this environment.
    try:
        EnvironmentService.get_environment_with_access_check(
            session, id, current_user.id, current_user.is_superuser
        )
    except AgentEnvironmentError as e:
        _handle_service_error(e)

    try:
        return register_usage_intent(
            db_session=session,
            user_id=current_user.id,
            environment_id=id,
        )
    except ValueError as e:
        # The access check above already resolved the env, so this is unexpected;
        # surface as 404 to match "not found" semantics.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


@router.patch("/{id}", response_model=AgentEnvironmentPublic)
def update_environment(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    id: uuid.UUID,
    environment_in: AgentEnvironmentUpdate,
) -> Any:
    """
    Update environment config.
    """
    try:
        EnvironmentService.get_environment_with_access_check(
            session, id, current_user.id, current_user.is_superuser
        )
        updated_environment = EnvironmentService.update_environment(
            session=session, env_id=id, data=environment_in
        )
        return EnvironmentService.to_public_with_health(session, updated_environment)
    except AgentEnvironmentError as e:
        _handle_service_error(e)


@router.post("/{id}/reconfigure", response_model=AgentEnvironmentPublic)
async def reconfigure_environment(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    id: uuid.UUID,
    data: AgentEnvironmentReconfigure,
) -> Any:
    """
    Dynamically change an environment's per-mode SDK / AI credential / model
    override and (by default) rebuild it immediately.

    Validates the new SDK↔credential pairing up front (400 on mismatch / missing
    key) so the change is rejected before any rebuild starts. Owner / superuser
    only (enforced by the access check).
    """
    try:
        _, agent = EnvironmentService.get_environment_with_access_check(
            session, id, current_user.id, current_user.is_superuser
        )
        with env_action_context(
            **{**actor_from_ui(current_user, agent.owner_id), "trigger": TRIGGER_ENV_RECONFIGURE}
        ):
            updated_environment = await EnvironmentService.reconfigure_environment(
                session=session,
                env_id=id,
                user=current_user,
                data=data,
                rebuild=data.rebuild,
            )
        return EnvironmentService.to_public_with_health(session, updated_environment)
    except AgentEnvironmentError as e:
        _handle_service_error(e)


@router.delete("/{id}")
async def delete_environment(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Message:
    """
    Delete environment.
    """
    try:
        _, agent = EnvironmentService.get_environment_with_access_check(
            session, id, current_user.id, current_user.is_superuser
        )
        with env_action_context(**actor_from_ui(current_user, agent.owner_id)):
            await EnvironmentService.delete_environment(session=session, env_id=id)
        return Message(message="Environment deleted successfully")
    except AgentEnvironmentError as e:
        _handle_service_error(e)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete environment: {str(e)}")


# Lifecycle endpoints
@router.post("/{id}/start")
async def start_environment(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Message:
    """
    Start environment.
    """
    try:
        _, agent = EnvironmentService.get_environment_with_access_check(
            session, id, current_user.id, current_user.is_superuser
        )
        with env_action_context(**actor_from_ui(current_user, agent.owner_id)):
            await EnvironmentService.start_environment(session=session, env_id=id)
        return Message(message="Environment started successfully")
    except AgentEnvironmentError as e:
        _handle_service_error(e)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to start environment: {str(e)}")


@router.post("/{id}/stop")
async def stop_environment(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Message:
    """
    Stop environment.
    """
    try:
        _, agent = EnvironmentService.get_environment_with_access_check(
            session, id, current_user.id, current_user.is_superuser
        )
        with env_action_context(**actor_from_ui(current_user, agent.owner_id)):
            await EnvironmentService.stop_environment(session=session, env_id=id)
        return Message(message="Environment stopped successfully")
    except AgentEnvironmentError as e:
        _handle_service_error(e)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to stop environment: {str(e)}")


@router.post("/{id}/suspend")
async def suspend_environment(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Message:
    """
    Suspend environment to save resources.

    Stops the container and sets status to 'suspended' instead of 'stopped',
    indicating it can be quickly reactivated when needed.
    """
    try:
        _, agent = EnvironmentService.get_environment_with_access_check(
            session, id, current_user.id, current_user.is_superuser
        )
        with env_action_context(**actor_from_ui(current_user, agent.owner_id)):
            await EnvironmentService.suspend_environment(session=session, env_id=id)
        return Message(message="Environment suspended successfully")
    except AgentEnvironmentError as e:
        _handle_service_error(e)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to suspend environment: {str(e)}")


@router.post("/{id}/restart")
async def restart_environment(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Message:
    """
    Restart environment.
    """
    try:
        _, agent = EnvironmentService.get_environment_with_access_check(
            session, id, current_user.id, current_user.is_superuser
        )
        with env_action_context(**actor_from_ui(current_user, agent.owner_id)):
            await EnvironmentService.restart_environment(session=session, env_id=id)
        return Message(message="Environment restarted successfully")
    except AgentEnvironmentError as e:
        _handle_service_error(e)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to restart environment: {str(e)}")


@router.post("/{id}/rebuild")
async def rebuild_environment(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Message:
    """
    Rebuild environment with updated core files while preserving workspace data.

    This operation:
    - Stops the container if running
    - Updates core system files from template
    - Rebuilds Docker image
    - Restarts container if it was running before
    - Preserves workspace data (scripts, files, docs, credentials, databases)
    """
    try:
        _, agent = EnvironmentService.get_environment_with_access_check(
            session, id, current_user.id, current_user.is_superuser
        )
        with env_action_context(**actor_from_ui(current_user, agent.owner_id)):
            await EnvironmentService.rebuild_environment(session=session, env_id=id)
        return Message(message="Environment rebuilt successfully")
    except AgentEnvironmentError as e:
        _handle_service_error(e)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to rebuild environment: {str(e)}")


@router.get("/{id}/status")
async def get_environment_status(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> dict:
    """
    Get environment status.
    """
    try:
        EnvironmentService.get_environment_with_access_check(
            session, id, current_user.id, current_user.is_superuser
        )
        status_data = await EnvironmentService.get_environment_status(session=session, env_id=id)
        return status_data
    except AgentEnvironmentError as e:
        _handle_service_error(e)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get status: {str(e)}")


@router.get("/{id}/health")
async def check_environment_health(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> dict:
    """
    Check environment health.
    """
    try:
        EnvironmentService.get_environment_with_access_check(
            session, id, current_user.id, current_user.is_superuser
        )
        health = await EnvironmentService.check_environment_health(session=session, env_id=id)
        return health
    except AgentEnvironmentError as e:
        _handle_service_error(e)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to check health: {str(e)}")


@router.get("/{id}/logs")
async def get_environment_logs(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID, lines: int = 100
) -> dict:
    """
    Get environment logs.
    """
    try:
        _, agent = EnvironmentService.get_environment_with_access_check(
            session, id, current_user.id, current_user.is_superuser
        )
        logs = await EnvironmentService.get_environment_logs(session=session, env_id=id, lines=lines)
        with env_action_context(**actor_from_ui(current_user, agent.owner_id)):
            EnvAuditWriter.record_read(
                id, agent.id, ACTION_LOGS_SNAPSHOT, meta={"lines": lines}
            )
        return {"logs": logs}
    except AgentEnvironmentError as e:
        _handle_service_error(e)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get logs: {str(e)}")


@router.get(
    "/{environment_id}/action-logs", response_model=AgentEnvActionLogsPublic
)
def get_environment_action_logs(
    session: SessionDep,
    current_user: CurrentUser,
    environment_id: uuid.UUID,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    roots_only: bool = Query(
        default=False, description="Hide step rows (operations, reads and events only)"
    ),
    include_noise: bool = Query(
        default=True,
        description="Include routine rows (automatic power-state changes, reads)",
    ),
) -> Any:
    """
    The audit log of an environment, newest first (owner-gated).

    All row kinds by default (the critical-state modal reads steps);
    ``roots_only`` serves the history view. 404 for a missing env, 403 for a
    non-owner (superuser allowed).
    """
    _check_environment_access(session, current_user, environment_id)
    rows = AgentEnvActionLogService.list_for_environment(
        session,
        environment_id,
        limit=limit,
        skip=skip,
        roots_only=roots_only,
        include_noise=include_noise,
    )
    count = AgentEnvActionLogService.count_for_environment(
        session, environment_id, roots_only=roots_only, include_noise=include_noise
    )
    return AgentEnvActionLogsPublic(
        data=[AgentEnvActionLogPublic.model_validate(r, from_attributes=True) for r in rows],
        count=count,
    )


@router.get(
    "/{environment_id}/action-logs/{log_id}",
    response_model=AgentEnvActionLogDetailPublic,
)
def get_environment_action_log_detail(
    session: SessionDep,
    current_user: CurrentUser,
    environment_id: uuid.UUID,
    log_id: uuid.UUID,
) -> Any:
    """
    One audit row of an environment with its steps and captured output.

    404 for a missing env, a missing row, or a row of another environment;
    403 for a non-owner.
    """
    _check_environment_access(session, current_user, environment_id)
    detail = AgentEnvActionLogService.get_detail(session, log_id)
    if detail is None or detail.log.environment_id != environment_id:
        raise HTTPException(status_code=404, detail="Action log not found")
    return detail


def _check_environment_access(
    session: SessionDep, current_user: CurrentUser, environment_id: uuid.UUID
) -> None:
    """404 missing env / 403 non-owner (superuser allowed)."""
    try:
        EnvironmentService.get_environment_with_access_check(
            session, environment_id, current_user.id, current_user.is_superuser
        )
    except AgentEnvironmentError as e:
        _handle_service_error(e)


# ── Env-core callback endpoints ──────────────────────────────────────────────
# Called by agent environment containers over the internal Docker network.
# Auth: scoped agent-environment token via AgentEnvContextDep
#       (Authorization: Bearer {AGENT_AUTH_TOKEN} + X-Agent-Env-Id: {env_id}).
# The dep verifies the token + env-id match; each handler additionally asserts
# the path {id} equals the token's environment (the dep cannot see path params).


class WorkspaceFilesChangedRequest(BaseModel):
    """Optional body for the workspace-files-changed callback.

    ``changed_files`` is informational — currently used for logging only;
    downstream handlers refresh all caches regardless.
    """
    changed_files: list[str] | None = None


async def _emit_workspace_files_changed_callback(
    session: Session,
    env: AgentEnvironment,
    path_id: uuid.UUID,
    changed_files: list[str] | None,
) -> Message:
    """
    Shared handler for the two env→backend file-change callbacks.

    Guards against environment-id mismatch, delegates to the service layer,
    and translates ``AgentEnvironmentError`` to HTTPException. Keeps the two
    route handlers below as one-liners.
    """
    if env.id != path_id:
        raise HTTPException(status_code=403, detail="Environment ID mismatch")
    try:
        await EnvironmentService.emit_workspace_files_changed(
            session=session,
            environment=env,
            changed_files=changed_files,
        )
    except AgentEnvironmentError as e:
        _handle_service_error(e)
    return Message(message="Workspace files change event emitted")


@router.post("/{id}/workspace-files-changed")
async def workspace_files_changed(
    id: uuid.UUID,
    session: SessionDep,
    ctx: AgentEnvContextDep,
    body: WorkspaceFilesChangedRequest | None = None,
) -> Message:
    """
    Callback from an agent environment when watched workspace files stabilise
    after a change — typically after a Mutagen sync from the CLI.

    Emits ``WORKSPACE_FILES_CHANGED``; downstream handlers refresh the agent's
    prompts, CLI commands cache, and status snapshot.

    Auth: scoped agent-environment token (AgentEnvContextDep) — internal only.
    """
    return await _emit_workspace_files_changed_callback(
        session=session,
        env=ctx.environment,
        path_id=id,
        changed_files=body.changed_files if body else None,
    )


@router.post("/{id}/prompt-file-changed")
async def prompt_file_changed(
    id: uuid.UUID,
    session: SessionDep,
    ctx: AgentEnvContextDep,
) -> Message:
    """
    Legacy alias — emits ``WORKSPACE_FILES_CHANGED`` with no ``changed_files``
    list. Kept so agent environments built before the generic watcher shipped
    keep working without a rebuild.

    Auth: scoped agent-environment token (AgentEnvContextDep) — internal only.
    """
    return await _emit_workspace_files_changed_callback(
        session=session,
        env=ctx.environment,
        path_id=id,
        changed_files=None,
    )


@router.post("/{id}/agent-api-reloaded")
async def agent_api_reloaded(
    id: uuid.UUID,
    ctx: AgentEnvContextDep,
) -> Message:
    """
    Callback from an agent environment after its agent REST API child reloads
    (uvicorn ``--reload`` picked up an ``agent_api/`` change) or after a boot
    error. Triggers a fresh import-only spec + policy re-harvest so the cached
    spec on the env row stays in sync and the owner sees boot errors without
    making a request.

    This is intentionally a dedicated endpoint rather than reusing the
    workspace-files mtime watcher (plan §3.4): the watcher tracks a fixed file
    list and notifies the backend for prompt / CLI-command refreshes, whereas
    the agent_api reload is driven by uvicorn's own reloader.

    Auth: scoped agent-environment token (AgentEnvContextDep) — internal only.
    """
    env = ctx.environment
    if env.id != id:
        raise HTTPException(status_code=403, detail="Environment ID mismatch")
    from app.services.agent_api.agent_api_service import AgentApiService

    # Best-effort: re-harvest + re-cache the spec in its own session.
    await AgentApiService.refresh_spec_cache(env.id)
    return Message(message="Agent API spec re-cache triggered")


# ── Environment console WebSocket routes (web terminal + logs follow) ─────────
# Browser-facing WebSockets authenticated with the platform JWT in ``?token=``
# (browsers cannot set Authorization on a WS handshake). Thin controllers: the
# auth dep enforces ownership / developer-role and the service owns the full
# proxy lifecycle. These endpoints do not appear in the OpenAPI client.
#
# Mounted on ``console_ws_router`` (prefix ``/env-console``) so the reverse proxy
# can scope WebSocket-upgrade to a single prefix block. Full paths:
#   WS /api/v1/env-console/{id}/terminal
#   WS /api/v1/env-console/{id}/logs/stream


def _ws_source_ip(websocket: WebSocket) -> str | None:
    """Best-effort client IP for audit, honouring a reverse-proxy header."""
    forwarded = websocket.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return websocket.client.host if websocket.client else None


@console_ws_router.websocket("/{id}/terminal")
async def environment_terminal_ws(
    websocket: WebSocket,
    id: uuid.UUID,
    ctx: Annotated[
        EnvConsoleContext, Depends(get_env_console_context_ws(require_terminal=True))
    ],
) -> None:
    """
    Interactive web-terminal WebSocket (owner + agent-developer/superuser only).

    The auth dep validates the token, loads the env, and enforces the
    ownership + developer gate; this controller just hands the socket to
    ``EnvironmentConsoleService.run_terminal_tunnel``.
    """
    from app.services.environments.environment_console_service import (
        EnvironmentConsoleService,
    )

    with run_gate.user_access(ctx.agent.id, ctx.agent.owner_id, ctx.user.id):
        await EnvironmentConsoleService.run_terminal_tunnel(
            websocket=websocket,
            environment=ctx.environment,
            agent_id=ctx.agent.id,
            user=ctx.user,
            raw_token=ctx.raw_token,
            source_ip=_ws_source_ip(websocket),
        )


@console_ws_router.websocket("/{id}/logs/stream")
async def environment_logs_stream_ws(
    websocket: WebSocket,
    id: uuid.UUID,
    ctx: Annotated[
        EnvConsoleContext, Depends(get_env_console_context_ws(require_terminal=False))
    ],
    tail: int = Query(default=200, ge=1),
) -> None:
    """
    Live container-logs follow WebSocket (owner/superuser).

    Streams a tail snapshot followed by host-side ``docker logs -f`` output.
    Thin controller — delegates the lifecycle to the console service.
    """
    from app.services.environments.environment_console_service import (
        EnvironmentConsoleService,
    )

    await EnvironmentConsoleService.follow_logs(
        websocket=websocket,
        environment=ctx.environment,
        user=ctx.user,
        raw_token=ctx.raw_token,
        tail=tail,
    )
