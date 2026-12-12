"""
CLI API Routes.

Provides two routers:
- setup_router: /api/cli-setup/{token} (no auth, short URL for curl oneliner)
- router: /cli prefix under /api/v1 (user auth + CLI token auth)

Live sync model (replaces tarball push/pull and local container):
- WSS /agents/{id}/sync-stream — Mutagen transport tunnel
- POST /agents/{id}/exec — remote command execution with streaming output
- POST /agents/{id}/wake — wake the environment and wait until it runs
- GET  /agents/{id}/sync-runtime — pinned Mutagen version info for CLI setup
- GET  /agents/{id}/workspace — initial clone, optionally without excluded paths
- GET  /agents/{id}/workspace/entries, GET .../workspace/archive,
  PUT .../workspace/file — single files and folders outside the sync
"""
import logging
import re
import uuid
from typing import TYPE_CHECKING, Annotated, Any, Literal, NoReturn

from fastapi import (
    APIRouter,
    BackgroundTasks,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    WebSocket,
    status,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)
from pydantic import BaseModel, Field, ValidationError
from sqlmodel import Session, select
from starlette.requests import ClientDisconnect

from app.api.deps import (
    AccountCLIContextDep,
    NoCliExchangedSession,
    CLIContext,
    CLIContextDep,
    CLIContextWSDep,
    CurrentUser,
    SessionDep,
)
from app.api.routes.artifacts import (
    artifact_errors,
    upload_source as artifact_upload_source,
    zip_download_response as artifact_zip_response,
)
from app.models import Message
from app.models.addons.capabilities import (
    CapabilitySearchPublic,
    CliCapabilitySearchRequest,
)
from app.models.artifacts.artifact import ArtifactPublished
from app.models.artifacts.artifact_link import ArtifactLinkCreate, ArtifactLinkCreated
from app.models.agent_api.agent_api_token import (
    AgentApiKeyPublic,
    ConnectAgentApiResponse,
)
from app.models.agents.agent import AgentPublic
from app.models.messages.user_message_draft import (
    UserMessageDraftCreated,
    UserMessageDraftInput,
    UserMessageDraftState,
)
from app.models.agents.agent_schedule import (
    AgentSchedulePublic,
    AgentSchedulesPublic,
    CreateScheduleRequest,
    ScheduleRequest,
    ScheduleResponse,
    UpdateScheduleRequest,
)
from app.models.agents.agent_schedule_log import AgentScheduleLogsPublic
from app.models.cli.account_agent import AccountAgentsPublic, AccountIdentity
from app.models.cli.cli_building_context import CLIBuildingContext
from app.models.cli.account_convenience import (
    AccountAgentApiAccess,
    AccountAgentApiConnectionsPublic,
    AccountAgentApiCallBody,
    AccountAgentApiCallResult,
    AccountAgentApiEnableBody,
    AccountAgentApiKeyIssueBody,
    AccountAgentApiKeyIssued,
    AccountAgentApiKeyRevokeBody,
    AccountAgentApiRefreshBody,
    AccountAgentApiScopesBody,
    AccountAgentApiScopesResult,
    AccountAgentCreateBody,
    AccountAgentInspectResult,
    AccountAgentStatusResult,
    AccountApiProxyRequest,
    AccountConnectAgentApiBody,
    AccountConnectMcpBody,
    AccountCredentialCreateBody,
    AccountCredentialDraftResult,
    AccountCredentialShareBody,
    AccountCredentialTypesPublic,
    AccountCredentialUpdateBody,
    AccountRebuildEnvResult,
    AccountRestartEnvResult,
    AccountStatusRefreshCommandBody,
    ContextPackageVersionPublic,
)
from app.models.cli.account_desktop_token import (
    AccountDesktopTokenBody,
    AccountDesktopTokenResponse,
)
from app.models.cli.cli_device_login import (
    DeviceLoginPollRequest,
    DeviceLoginPollResponse,
    DeviceLoginRequestPublic,
    DeviceLoginResolveBody,
    DeviceLoginStartRequest,
    DeviceLoginStartResponse,
)
from app.models.cli.cli_setup_token import CLISetupTokenCreate, CLISetupTokenCreated
from app.models.cli.cli_token import (
    CLIAccountTokensPublic,
    CLITokenPublic,
    CLITokensPublic,
)
from app.models.cli.workspace_files import WorkspaceEntries, WorkspaceFileWritten
from app.models.credentials.credential import (
    CredentialPublic,
    CredentialsPublic,
)
from app.models.files.file_upload import FileUploadPublic
from app.models.improvement.agent_improvement_request import (
    CAPABILITY_REQUEST_BODY_SHAPE,
    AgentApiCapabilityRequestPublic,
    AgentApiCapabilityRequestsPublic,
    ImprovementRequestDetailPublic,
    ImprovementRequestUpdate,
    ImprovementRequestsPublic,
)
from app.models.mcp.mcp_provider import (
    DiscoverableAgents,
    MCPProviderConnectionResponse,
)
from app.models.users.user_workspace import UserWorkspacesPublic
from app.services.addons.capability_search_service import CapabilitySearchService
from app.services.agents import run_gate
from app.services.cli.account_api_proxy_policy import ApiProxyDenied
from app.services.cli.account_api_proxy_service import AccountApiProxyService
from app.services.cli.account_cli_service import (
    AccountCLIService,
    CredentialDraftRefusedError,
    CredentialNotOwnerError,
    WorkspaceNotFoundError,
)
from app.services.cli.cli_service import CLIService, EnvironmentWakeTimeout
from app.services.cli.held_response import HeldStreamingResponse, end_use
from app.services.credentials.credentials_service import FileCredentialsTotalError
from app.services.credentials.oauth_app_service import OAuthAppError
from app.services.cli.context_package_service import ContextPackageService
from app.services.cli.device_login_service import (
    DeviceLoginError,
    DeviceLoginService,
)
from app.services.cli.workspace_files_service import (
    WorkspaceFilesError,
    WorkspaceFilesService,
)
from app.services.artifacts.artifact_link_service import ArtifactLinkService
from app.services.artifacts.artifact_service import ArtifactService
from app.services.artifacts.artifact_ingest import SourceFile
from app.services.messages.user_message_draft_effects import run_draft_post_commit
from app.services.messages.user_message_draft_service import UserMessageDraftService
from app.services.messages.user_message_errors import user_message_errors
from app.services.environments.use_holds import Hold, HoldKind
from app.services.files.file_service import FileService
from app.services.improvement.capability_request_body import (
    CapabilityRequestBodyError,
    capability_request_openapi_extra,
    parse_capability_request_body,
    reject_oversized_content_length,
)
from app.services.improvement.improvement_download_service import (
    archive_response as improvement_archive_response,
)
from app.services.improvement.improvement_request_service import (
    ImprovementRequestDenied,
    ImprovementRequestService,
)

if TYPE_CHECKING:
    from app.services.agent_api.agent_api_service import AgentApiError
    from app.services.agents.agent_service import CanBuildError

logger = logging.getLogger(__name__)

#: How long the routes with coded errors wait for a running environment.
WAKE_TIMEOUT_SECONDS = 120
#: Added to a command's own timeout for the lease of its hold.
EXEC_LEASE_MARGIN_SECONDS = 120


def _verify_cli_agent_scope(cli_ctx: CLIContext, agent_id: uuid.UUID) -> None:
    """Verify the CLI token is scoped to the requested agent."""
    if cli_ctx.agent.id != agent_id:
        raise HTTPException(status_code=403, detail="Token is not scoped to this agent")


def _raise_can_build_http(e: "CanBuildError") -> None:
    """Map a ``CanBuildError`` reason to the right HTTP status.

    ``not_accessible`` → 404 (no existence leak), everything else → 403.
    """
    code = (
        status.HTTP_404_NOT_FOUND
        if e.reason == "not_accessible"
        else status.HTTP_403_FORBIDDEN
    )
    raise HTTPException(status_code=code, detail=e.message)


def _activation_message(e: Exception) -> str:
    """The error's text without URLs: a failed activation can quote env-core's."""
    return re.sub(r"\b(https?|wss?)://[^\s'\"]+", "[environment]", str(e))


async def _hold_running_environment(
    cli_ctx: CLIContext, db: Session, kind: HoldKind
) -> Hold:
    """
    Thin route-layer wrapper: delegates to CLIService.hold_running_environment()
    and converts service exceptions to HTTP responses. String ``detail``: old
    CLIs print it.
    """
    try:
        hold = await CLIService.hold_running_environment(
            cli_ctx.environment, cli_ctx.agent, kind
        )
    except ValueError as e:
        # "No active environment" → 404, state conflicts → 409
        code = status.HTTP_404_NOT_FOUND if "No active" in str(e) else status.HTTP_409_CONFLICT
        raise HTTPException(status_code=code, detail=_activation_message(e))
    except RuntimeError as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail=_activation_message(e)
        )

    _refresh_held_environment(cli_ctx, db, hold)
    return hold


async def _hold_running_environment_coded(
    cli_ctx: CLIContext, db: Session, kind: HoldKind
) -> Hold:
    """
    ``_hold_running_environment`` with a limited wait and coded errors: ``409
    environment_unavailable`` (also without an environment) and ``504
    wake_timeout``.
    """
    try:
        hold = await CLIService.hold_running_environment(
            cli_ctx.environment, cli_ctx.agent, kind, timeout=WAKE_TIMEOUT_SECONDS
        )
    except EnvironmentWakeTimeout as e:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail={"code": "wake_timeout", "message": str(e)},
        )
    except Exception as e:
        # An activation can fail with anything (Docker, env-core, file system).
        if isinstance(e, ValueError | RuntimeError):
            message = _activation_message(e)
        else:
            logger.exception("CLI: environment activation failed")
            message = "The environment could not be started"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "environment_unavailable", "message": message},
        )
    _refresh_held_environment(cli_ctx, db, hold)
    return hold


def _refresh_held_environment(cli_ctx: CLIContext, db: Session, hold: Hold) -> None:
    """Let the route see the state after a wake, which rotates the auth token."""
    try:
        db.refresh(cli_ctx.environment)
    except BaseException:
        hold.release()
        raise


# ── Setup Bootstrap Router ───────────────────────────────────────────────────
# Registered directly on the FastAPI app at top level (short URL for curl oneliner)

setup_router = APIRouter(prefix="/api/cli-setup", tags=["cli"])


class ExchangeSetupTokenBody(BaseModel):
    machine_name: str = "My Machine"
    machine_info: str | None = None


@setup_router.get("/{token}", response_class=PlainTextResponse)
async def get_bootstrap_script(
    token: str,
    request: Request,
) -> str:
    """
    Serve the bootstrap script for `curl -sL <url> | python3 -`.

    The script checks if `cinna` is installed:
    - If yes: runs `cinna setup <setup_url>`
    - If no: prints install instructions and exits
    """
    return CLIService.render_bootstrap_script(token, request)


@setup_router.post("/{token}")
async def exchange_setup_token(
    token: str,
    body: ExchangeSetupTokenBody,
    request: Request,
    db: SessionDep,
) -> Any:
    """
    Exchange a CLI setup token for a long-lived CLI token + bootstrap payload.

    This endpoint is hit by the curl | python3 bootstrap script.
    No authentication required — the setup token acts as the credential.
    """
    try:
        payload = CLIService.exchange_setup_token(
            db=db,
            token_str=token,
            machine_name=body.machine_name,
            machine_info=body.machine_info,
            request=request,
        )
        return payload
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )


# ── Account Bootstrap (no auth — account setup token is the credential) ──────


@setup_router.get("/account/{token}", response_class=PlainTextResponse)
async def get_account_bootstrap_script(
    token: str,
    request: Request,
) -> str:
    """
    Serve the account bootstrap script for `curl -sL <url> | python3 -`.

    Delegates to ``cinna account setup <setup_url>`` when the CLI is installed,
    or prints install instructions otherwise.
    """
    return CLIService.render_bootstrap_script(token, request, flavor="account")


@setup_router.post("/account/{token}")
async def exchange_account_setup_token(
    token: str,
    body: ExchangeSetupTokenBody,
    request: Request,
    db: SessionDep,
) -> Any:
    """
    Exchange an account setup token for an account CLI token + bootstrap payload.

    Hit by the account `curl | python3` bootstrap script. No authentication —
    the setup token acts as the credential.
    """
    try:
        return await AccountCLIService.exchange_account_setup_token(
            db=db,
            token_str=token,
            machine_name=body.machine_name,
            machine_info=body.machine_info,
            request=request,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )


# ── Authenticated CLI API Router ─────────────────────────────────────────────
# Registered under api_router → /api/v1/cli

router = APIRouter(prefix="/cli", tags=["cli"])


# ── Setup Token Management (user-auth) ──────────────────────────────────────

@router.post(
    "/setup-tokens",
    response_model=CLISetupTokenCreated,
    dependencies=[NoCliExchangedSession],
)
def create_setup_token(
    request: Request,
    db: SessionDep,
    current_user: CurrentUser,
    body: CLISetupTokenCreate,
) -> Any:
    """
    Generate a setup token for an agent.

    Returns a curl oneliner command to run locally that bootstraps the CLI.
    The token expires in 15 minutes and can only be used once.

    Gated by building rights (developer/admin role, not a foreign install,
    accessible) rather than bare ownership.
    """
    from app.services.agents.agent_service import CanBuildError

    try:
        return CLIService.create_setup_token(
            db=db,
            agent_id=body.agent_id,
            user=current_user,
            request=request,
        )
    except CanBuildError as e:
        _raise_can_build_http(e)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )


# ── CLI Token Management (user-auth) ────────────────────────────────────────

@router.get("/tokens", response_model=CLITokensPublic)
def list_cli_tokens(
    db: SessionDep,
    current_user: CurrentUser,
    agent_id: uuid.UUID | None = None,
) -> Any:
    """
    List CLI tokens for the current user.

    Optionally filtered by agent_id to show tokens for a specific agent.
    """
    tokens = CLIService.list_tokens(db=db, user_id=current_user.id, agent_id=agent_id)
    return CLITokensPublic(
        data=[CLITokenPublic.model_validate(t) for t in tokens],
        count=len(tokens),
    )


@router.delete("/tokens/{token_id}", response_model=Message)
def revoke_cli_token(
    token_id: uuid.UUID,
    db: SessionDep,
    current_user: CurrentUser,
) -> Any:
    """
    Revoke (disconnect) a CLI token.

    The local cinna session will be disconnected on the next API call.
    Local files remain — only the session token is revoked.
    """
    try:
        CLIService.revoke_token(db=db, token_id=token_id, user_id=current_user.id)
        return Message(message="CLI token revoked successfully")
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        )


# ── Agent-scoped CLI Routes (CLI token auth) ─────────────────────────────────

@router.get("/agents/{agent_id}/building-context", response_model=CLIBuildingContext)
async def get_building_context(
    agent_id: uuid.UUID,
    db: SessionDep,
    cli_ctx: CLIContextDep,
) -> Any:
    """
    Get the assembled building mode prompt + settings.

    Proxies to the env core's prompt generator running inside Docker.
    The env core assembles the full building prompt from workspace files,
    credentials, knowledge topics, plugins, etc. The agent's ``bundle_id``
    is passed along so the Dashboards section prints the component
    reference. ``platform_skills`` lists the platform skills the
    environment carries, each with its path inside the Local Agent Kit.

    Returns minimal context (``platform_skills: []``) if the environment is
    not running.
    """
    _verify_cli_agent_scope(cli_ctx, agent_id)

    try:
        return await CLIService.get_building_context(
            db=db,
            agent=cli_ctx.agent,
            environment=cli_ctx.environment,
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to retrieve building context: {str(e)}",
        )


#: Mutagen ignore patterns; the last match wins and ``!`` re-includes.
ExcludeQuery = Annotated[list[str] | None, Query()]


def _raise_workspace_files_http(e: WorkspaceFilesError) -> NoReturn:
    raise HTTPException(status_code=e.status, detail=e.detail)


@router.get("/agents/{agent_id}/workspace", response_class=StreamingResponse)
async def get_workspace(
    agent_id: uuid.UUID,
    db: SessionDep,
    cli_ctx: CLIContextDep,
    exclude: ExcludeQuery = None,
) -> Any:
    """
    Stream the remote workspace as an archive, without the excluded paths.

    Used for initial clone during `cinna setup`. After first run, Mutagen
    takes over as the sync path. Auto-activates suspended environments.

    The response has `X-Cinna-Scope-Applied: 1` when the environment applied the
    `exclude` patterns. Without it (an older environment) the archive is complete
    and the CLI filters it. Errors have a string `detail`, except
    `400 invalid_pattern`.
    """
    _verify_cli_agent_scope(cli_ctx, agent_id)
    patterns = exclude or []
    try:
        WorkspaceFilesService.check_exclude(patterns)
    except WorkspaceFilesError as e:
        _raise_workspace_files_http(e)
    hold = await _hold_running_environment(cli_ctx, db, "transfer")

    try:
        access = WorkspaceFilesService.get_access(db, cli_ctx.environment)
        return await WorkspaceFilesService.stream_clone(access, hold, patterns)
    except BaseException as e:
        end_use(hold)
        if not isinstance(e, WorkspaceFilesError):
            raise
        if e.code == "invalid_pattern":
            _raise_workspace_files_http(e)
        # Old CLIs print the detail.
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.get("/agents/{agent_id}/workspace/entries", response_model=WorkspaceEntries)
async def list_workspace_entries(
    agent_id: uuid.UUID,
    db: SessionDep,
    cli_ctx: CLIContextDep,
    path: str = "",
    depth: Annotated[int, Query(ge=0, le=20)] = 1,
    since: str | None = None,
    exclude: ExcludeQuery = None,
) -> Any:
    """
    List files and folders below `path` with recursive sizes.

    `depth=0` gives the totals only. `since` (ISO, UTC by default) counts only
    files modified at or after it. At most 1000 entries; the totals always cover
    the whole subtree. `credentials/` and symlinks are left out. Wakes the
    environment.

    Errors: 400 invalid_path / invalid_pattern / invalid_since,
    403 path_not_allowed, 404 path_not_found, 409 environment_unavailable,
    501 environment_update_required, 502 environment_unreachable,
    504 wake_timeout.
    """
    _verify_cli_agent_scope(cli_ctx, agent_id)
    try:
        WorkspaceFilesService.check_exclude(exclude or [])
        hold = await _hold_running_environment_coded(cli_ctx, db, "transfer")
        try:
            return await WorkspaceFilesService.list_entries(
                WorkspaceFilesService.get_access(db, cli_ctx.environment),
                {"path": path, "depth": depth, "since": since, "exclude": exclude},
            )
        finally:
            end_use(hold)
    except WorkspaceFilesError as e:
        _raise_workspace_files_http(e)


@router.get(
    "/agents/{agent_id}/workspace/archive", response_class=StreamingResponse
)
async def download_workspace_archive(
    agent_id: uuid.UUID,
    db: SessionDep,
    cli_ctx: CLIContextDep,
    path: str = "",
    since: str | None = None,
    max_bytes: Annotated[int | None, Query(ge=0)] = None,
    exclude: ExcludeQuery = None,
) -> Any:
    """
    Stream a file or folder as a zip with workspace-relative names.

    Same selection and errors as `/workspace/entries`, plus 413 too_large (with
    `total_size` and `total_files`) when the uncompressed total is above
    `max_bytes`. No matching file gives an empty zip.
    """
    _verify_cli_agent_scope(cli_ctx, agent_id)
    try:
        WorkspaceFilesService.check_exclude(exclude or [])
        hold = await _hold_running_environment_coded(cli_ctx, db, "transfer")
        try:
            return await WorkspaceFilesService.stream_archive(
                WorkspaceFilesService.get_access(db, cli_ctx.environment),
                hold,
                {
                    "path": path,
                    "since": since,
                    "max_bytes": max_bytes,
                    "exclude": exclude,
                },
            )
        except BaseException:
            end_use(hold)
            raise
    except WorkspaceFilesError as e:
        _raise_workspace_files_http(e)


@router.put(
    "/agents/{agent_id}/workspace/file",
    response_model=WorkspaceFileWritten,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/octet-stream": {
                    "schema": {"type": "string", "format": "binary"}
                }
            },
        }
    },
)
async def put_workspace_file(
    agent_id: uuid.UUID,
    request: Request,
    db: SessionDep,
    cli_ctx: CLIContextDep,
    path: str,
    overwrite: bool = False,
) -> Any:
    """
    Write the raw request body (at most 100 MiB) to one workspace file, all or
    nothing. Creates missing parent folders. Wakes the environment.

    Errors: 400 invalid_path, 403 path_not_allowed, 409 file_exists (without
    `overwrite`) or environment_unavailable, 413 too_large (with `max_bytes`),
    501 environment_update_required, 502 environment_unreachable,
    504 wake_timeout. They can arrive before the whole body is sent.
    """
    _verify_cli_agent_scope(cli_ctx, agent_id)
    try:
        WorkspaceFilesService.check_upload_size(request)
        hold = await _hold_running_environment_coded(cli_ctx, db, "transfer")
        try:
            return await WorkspaceFilesService.put_file(
                WorkspaceFilesService.get_access(db, cli_ctx.environment),
                hold,
                request,
                path=path,
                overwrite=overwrite,
            )
        finally:
            end_use(hold)
    except WorkspaceFilesError as e:
        _raise_workspace_files_http(e)
    except ClientDisconnect:
        return Response(status_code=499)  # nobody is left to read it


class KnowledgeSearchBody(BaseModel):
    query: str
    topic: str | None = None


@router.post("/agents/{agent_id}/knowledge/search")
async def search_knowledge(
    agent_id: uuid.UUID,
    body: KnowledgeSearchBody,
    db: SessionDep,
    cli_ctx: CLIContextDep,
) -> Any:
    """
    Search the agent's knowledge sources.

    Used by the cinna MCP proxy to serve knowledge_query tool calls from
    local AI tools (Claude Code, Cursor, opencode).
    """
    _verify_cli_agent_scope(cli_ctx, agent_id)

    results = await CLIService.search_knowledge(
        db=db,
        agent_id=agent_id,
        user_id=cli_ctx.user.id,
        query=body.query,
        topic=body.topic,
    )
    return {"results": results}


@router.post(
    "/agents/{agent_id}/capabilities/search", response_model=CapabilitySearchPublic
)
async def search_agent_capabilities(
    agent_id: uuid.UUID,
    body: CliCapabilitySearchRequest,
    db: SessionDep,
    cli_ctx: CLIContextDep,
) -> Any:
    """
    Capabilities for the CLI token's agent: the same rows as
    `GET /capabilities/search`, with `installed_state` set for this agent.

    403 when the token is scoped to another agent. A user-driven search, so
    the agent-proposal switch does not filter it.
    """
    _verify_cli_agent_scope(cli_ctx, agent_id)
    # Knowledge rows make a synchronous embedding call.
    return await run_in_threadpool(
        CapabilitySearchService.search,
        db,
        cli_ctx.user,
        q=body.q,
        kinds=list(body.kinds) if body.kinds else None,
        agent=cli_ctx.agent,
        runs_on="cloud",
        limit=body.limit,
    )


# ── Git Versioning Discovery (CLI token auth) ────────────────────────────────


class CliGitCoordinates(BaseModel):
    """Where this agent's git remote is — for the CLI's sparse-checkout link.

    Carries NO deploy-key / private-key material: the developer authenticates to
    the remote with their OWN git/SSH client. ``repo_url`` / ``subdir`` / ``ref``
    are not secrets (the agent owner already sees them in the UI).
    """

    vcs_enabled: bool
    repo_url: str | None = None
    subdir: str | None = None
    ref: str | None = None
    sync_direction: str | None = None
    last_synced_commit: str | None = None
    # "ssh" | "https" | None — how the USER should auth locally.
    auth_hint: str | None = None


def _git_auth_hint(repo_url: str) -> str:
    """Derive how the developer should authenticate locally from the URL shape."""
    if repo_url.startswith("git@") or repo_url.startswith("ssh://"):
        return "ssh"
    if repo_url.startswith("https://") or repo_url.startswith("http://"):
        return "https"
    return "ssh"


@router.get("/git-coordinates", response_model=CliGitCoordinates)
def cli_git_coordinates(
    cli_ctx: CLIContextDep,
    db: SessionDep,
) -> Any:
    """Tell the CLI whether this agent is VCS-enabled and where the remote is.

    Auth: the per-agent CLI token (``cli_ctx.agent``) — already scoped to exactly
    one agent, so token A cannot read agent B's coordinates. No deploy key, no
    private-key material is ever returned; the developer uses their own git/SSH
    client. Returns ``vcs_enabled=False`` (all other fields ``None``) when the
    agent has no git source.
    """
    from app.models.bundles.agent_git_source import AgentGitSource

    source = db.exec(
        select(AgentGitSource).where(AgentGitSource.agent_id == cli_ctx.agent.id)
    ).first()
    if source is None:
        return CliGitCoordinates(vcs_enabled=False)
    return CliGitCoordinates(
        vcs_enabled=True,
        repo_url=source.repo_url,
        subdir=source.subdir,
        ref=source.ref,
        sync_direction=source.sync_direction,
        last_synced_commit=source.last_synced_commit,
        auth_hint=_git_auth_hint(source.repo_url),
    )


# ── Live Sync Routes (CLI token auth) ────────────────────────────────────────

@router.get("/agents/{agent_id}/sync-runtime")
async def get_sync_runtime(
    agent_id: uuid.UUID,
    db: SessionDep,
    cli_ctx: CLIContextDep,
) -> Any:
    """
    Return the pinned Mutagen version and agent binary hash.

    Called by the CLI during `cinna setup` and `cinna sync start` to verify
    that the locally installed Mutagen version matches what the platform expects.
    The CLI should fail fast with a clear install message if versions mismatch.
    """
    _verify_cli_agent_scope(cli_ctx, agent_id)
    return CLIService.get_sync_runtime_info()


class WakeResult(BaseModel):
    status: Literal["running"] = "running"


@router.post("/agents/{agent_id}/wake", response_model=WakeResult)
async def wake_environment(
    agent_id: uuid.UUID,
    db: SessionDep,
    cli_ctx: CLIContextDep,
) -> Any:
    """
    Wake the agent's environment and wait until it runs.

    A CLI that pauses its sync sessions calls this before it resumes one: its
    sync tunnel never wakes a suspended environment. Counts as activity. Never
    answers 404 for a missing environment, which the CLI would take for a server
    without this route.
    """
    _verify_cli_agent_scope(cli_ctx, agent_id)
    hold = await _hold_running_environment_coded(cli_ctx, db, "wake")
    # Its activity was recorded just now.
    hold.release()
    return WakeResult()


class ExecBody(BaseModel):
    command: str
    # Wall-clock seconds the remote command may run before the env-core
    # kills it. None → CLIService applies its default.
    timeout: int | None = Field(default=None, ge=1, le=86400)


@router.post("/agents/{agent_id}/exec")
async def exec_command(
    agent_id: uuid.UUID,
    body: ExecBody,
    db: SessionDep,
    cli_ctx: CLIContextDep,
) -> StreamingResponse:
    """
    Execute a command in the remote agent environment and stream output.

    Used by `cinna exec <command>` to run commands in the remote agent env
    instead of a local container. Streams stdout/stderr/exit-code events as
    chunked SSE from the env-core /command/stream endpoint.

    The first SSE event is always {"type": "exec_id", "exec_id": "<uuid>"} so
    the CLI can route interrupts to /command/interrupt/{exec_id}.
    """
    _verify_cli_agent_scope(cli_ctx, agent_id)
    # ``_hold_running_environment`` raises 404 if ``cli_ctx.environment`` is
    # None, so we can rely on a non-None environment below.
    hold = await _hold_running_environment(cli_ctx, db, "exec")

    try:
        from app.services.environments.env_audit import (
            EnvAuditWriter,
            env_action_context,
        )
        from app.services.environments.env_audit.catalog import (
            ACTION_CLI_EXEC,
            ACTOR_CLI,
            STATUS_IN_PROGRESS,
            TRIGGER_CLI_EXEC,
        )
        from app.services.environments.env_audit.output_capture import redact_command

        with env_action_context(
            actor_type=ACTOR_CLI,
            actor_user_id=cli_ctx.user.id,
            actor_label=cli_ctx.user.email,
            trigger=TRIGGER_CLI_EXEC,
        ):
            audit_log_id = EnvAuditWriter.record_read(
                cli_ctx.environment.id,
                cli_ctx.agent.id,
                ACTION_CLI_EXEC,
                status=STATUS_IN_PROGRESS,
                meta={"command": redact_command(body.command, cli_ctx.environment)},
            )

        timeout = body.timeout or CLIService.DEFAULT_CLI_EXEC_TIMEOUT_SECONDS
        owner_id, user_id = cli_ctx.agent.owner_id, cli_ctx.user.id
        return HeldStreamingResponse(
            run_gate.lease_stream(
                lambda: run_gate.user_access(agent_id, owner_id, user_id),
                CLIService.stream_exec(
                    environment=cli_ctx.environment,
                    command=body.command,
                    timeout=timeout,
                    audit_log_id=audit_log_id,
                ),
            ),
            hold=hold,
            run_lease_seconds=timeout + EXEC_LEASE_MARGIN_SECONDS,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    except BaseException:
        hold.release()
        raise


@router.websocket("/agents/{agent_id}/sync-stream")
async def sync_stream_ws(
    websocket: WebSocket,
    agent_id: uuid.UUID,
    db: SessionDep,
    cli_ctx: CLIContextWSDep,
) -> None:
    """
    WebSocket tunnel for Mutagen sync transport.

    Thin controller: verifies agent scope then hands the socket to
    ``CLIService.run_sync_tunnel`` which owns env-readiness, tracker
    registration, the bidirectional byte pump, heartbeat, and teardown.
    """
    if cli_ctx.agent.id != agent_id:
        await websocket.close(code=1008)
        return

    with run_gate.user_access(agent_id, cli_ctx.agent.owner_id, cli_ctx.user.id):
        await CLIService.run_sync_tunnel(websocket, cli_ctx)


# ── Account CLI Routes ───────────────────────────────────────────────────────
# Account setup/management is user-JWT + developer-gated; account-scoped routes
# authenticate via the account CLI token (AccountCLIContextDep).


@router.post(
    "/account/setup-tokens",
    response_model=CLISetupTokenCreated,
    dependencies=[NoCliExchangedSession],
)
def create_account_setup_token(
    request: Request,
    db: SessionDep,
    current_user: CurrentUser,
) -> Any:
    """
    Generate an account setup token.

    Returns a curl oneliner that bootstraps the account CLI workspace. The
    token expires in 15 minutes and can only be used once. Restricted to
    ``agent-developer`` / ``admin`` (an agent-user can't even generate the link).
    """
    from app.services.users.role_service import RoleService

    try:
        RoleService.require_developer(current_user)
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))

    return AccountCLIService.create_account_setup_token(
        db=db,
        user=current_user,
        request=request,
    )


@router.get("/account/tokens", response_model=CLIAccountTokensPublic)
def list_account_tokens(
    db: SessionDep,
    current_user: CurrentUser,
) -> Any:
    """List the current user's account CLI tokens with synced-child counts."""
    tokens = AccountCLIService.list_account_tokens(db=db, user=current_user)
    return CLIAccountTokensPublic(data=tokens, count=len(tokens))


@router.delete("/account/tokens/{token_id}", response_model=Message)
def revoke_account_token(
    token_id: uuid.UUID,
    db: SessionDep,
    current_user: CurrentUser,
) -> Any:
    """
    Revoke an account token and cascade-revoke everything it minted.

    Two cascades, one transaction: every per-agent child CLI token, and every
    Cinna Desktop session bought from this token through
    ``POST /account/desktop-token``. On the next API call each synced agent gets
    401 and Mutagen pauses; a cascaded desktop app is rejected on its next
    request too, not merely at its next refresh. Local files remain intact.

    The returned count is sessions, not rows: the account token, each child
    token, and each desktop client (once, whatever number of refresh tokens it
    held).
    """
    try:
        count = AccountCLIService.revoke_account_token(
            db=db, token_id=token_id, user=current_user
        )
        return Message(message=f"Account token revoked; {count} session(s) disconnected")
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        )


@router.get("/account/agents", response_model=AccountAgentsPublic)
def list_account_agents(
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    List the agents the account token's user can access, each flagged with
    ``can_build`` / ``is_foreign_install`` / ``has_active_environment``.

    No credentials, prompts, or env internals are exposed. ``account`` names
    the token's owner (``id`` equals the token's ``owner_id``) so the CLI can
    tell which account a workspace is logged into.
    """
    user = account_ctx.user
    items = AccountCLIService.list_accessible_agents(db=db, user=user)
    return AccountAgentsPublic(
        data=items,
        count=len(items),
        account=AccountIdentity(id=user.id, email=user.email),
    )


@router.get("/account/user-workspaces", response_model=UserWorkspacesPublic)
def list_account_user_workspaces(
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    List the account user's workspaces for ``cinna account user-workspace``.

    Supplies the catalogue the CLI prints (``user-workspace list``) and validates
    the activated id against (``user-workspace --activate=<id>``). The active
    workspace is a **client-side** setting in ``.cinna/account.json`` — there is
    no server-side "active workspace"; the chosen id is sent per-create (e.g. on
    ``cinna agent create``), and the new agent's credentials inherit it.
    """
    return AccountCLIService.list_user_workspaces(db=db, user=account_ctx.user)


@router.get("/account/context-package")
def get_account_context_package(
    account_ctx: AccountCLIContextDep,
) -> StreamingResponse:
    """
    Download the orchestrator context package as a gzip tarball.

    Static platform knowledge for driving the agent network from the account
    workspace: curated platform docs, the generated REST API reference, example
    API-script patterns, and a ``context/README.md`` index the orchestrator
    ``CLAUDE.md`` points at. Contains no user-specific secrets.

    Consumed by ``cinna account setup``, which extracts it into the account
    workspace's ``context/`` tree.
    """
    return ContextPackageService.get_context_package()


@router.get(
    "/account/context-package/version", response_model=ContextPackageVersionPublic
)
def get_account_context_package_version(
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Content version of the current context package.

    The staleness signal for an account workspace: an existing ``context/`` tree
    carries the version it was extracted at in ``context/VERSION``, and a
    workspace set up before a guide (or a whole verb) existed has no other way
    to know it is missing it. Cheap enough to call on every command — the
    package is built once per process and cached.
    """
    return ContextPackageVersionPublic(
        version=ContextPackageService.get_content_version()
    )


@router.post("/account/knowledge/search")
async def account_search_knowledge(
    body: KnowledgeSearchBody,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """Account-level analogue of POST /agents/{id}/knowledge/search.

    Used by the account workspace's MCP proxy to serve knowledge_query tool
    calls from the local orchestrator agent. Scoped to the account user's
    accessible knowledge sources (public, superuser, or shared with the user);
    no agent.
    """
    results = await AccountCLIService.search_knowledge(
        db=db, user=account_ctx.user, query=body.query, topic=body.topic,
    )
    return {"results": results}


@router.post("/account/files/upload", response_model=FileUploadPublic)
async def account_upload_file(
    *,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
    file: UploadFile = File(...),
) -> Any:
    """Upload a file for the account user and return its File record.

    The account-CLI analogue of ``POST /files/upload``. The generic
    ``/account/api-proxy`` escape hatch is JSON-only (it cannot carry a
    multipart/binary body), so ``cinna chat --file`` needs a dedicated
    multipart route to materialize a platform ``File`` it can then reference by
    id in a session message's ``file_ids``.

    The created file is attributed to the account token's owning user and is
    subject to the same size / mime-type / quota validation as the normal
    upload route. New uploads start as ``status="temporary"`` and are
    referenced (made durable) when attached to a message.
    """
    db_file = await FileService.create_file_upload(
        session=db,
        user_id=account_ctx.user.id,
        file=file,
    )
    return FileUploadPublic(
        id=db_file.id,
        filename=db_file.filename,
        file_size=db_file.file_size,
        mime_type=db_file.mime_type,
        status=db_file.status,
        uploaded_at=db_file.uploaded_at,
    )


# ── Account CLI: artifacts (D12) ─────────────────────────────────────────────
# The api-proxy is JSON-only with a 1 MiB body cap, so the multipart publish
# routes and the binary download get dedicated account routes. They call the
# same service as /artifacts; JSON verbs (list, detail, share, links) go through
# the proxy.


@router.post("/account/artifacts", response_model=ArtifactPublished)
def account_create_artifact(
    *,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
    title: str = Form(..., min_length=1, max_length=200),
    description: str | None = Form(None, max_length=2000),
    entry_path: str | None = Form(None, max_length=1024),
    source_kind: Literal["desktop", "cli"] = Form("cli"),
    source_label: str | None = Form(None, max_length=200),
    user_workspace_id: uuid.UUID | None = Form(None),
    archive: UploadFile | None = File(None),
    files: list[UploadFile] | None = File(None),
) -> Any:
    """Account-CLI analogue of ``POST /artifacts`` (publish, revision 1)."""
    if not title.strip():
        raise HTTPException(status_code=422, detail="Title must not be blank")
    source, declared = artifact_upload_source(archive, files)
    with artifact_errors():
        return ArtifactService.create_from_upload(
            db,
            account_ctx.user,
            source=source,
            declared_bytes=declared,
            title=title,
            description=description,
            entry_path=entry_path,
            source_kind=source_kind,
            source_label=source_label,
            user_workspace_id=user_workspace_id,
        )


@router.post("/account/artifacts/{artifact_id}/revisions", response_model=ArtifactPublished)
def account_republish_artifact(
    *,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
    artifact_id: uuid.UUID,
    note: str | None = Form(None, max_length=2000),
    entry_path: str | None = Form(None, max_length=1024),
    title: str | None = Form(None, max_length=200),
    description: str | None = Form(None, max_length=2000),
    archive: UploadFile | None = File(None),
    files: list[UploadFile] | None = File(None),
) -> Any:
    """Account-CLI analogue of ``POST /artifacts/{id}/revisions`` (owner only)."""
    source, declared = artifact_upload_source(archive, files)
    with artifact_errors():
        return ArtifactService.republish(
            db,
            account_ctx.user,
            artifact_id,
            source=source,
            declared_bytes=declared,
            entry_path=entry_path,
            note=note,
            title=title,
            description=description,
        )


@router.get("/account/artifacts/{artifact_id}/download")
def account_download_artifact(
    *,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
    artifact_id: uuid.UUID,
    rev: int | None = None,
) -> FileResponse:
    """Account-CLI analogue of ``GET /artifacts/{id}/download`` (zip)."""
    with artifact_errors():
        download = ArtifactService.download(db, account_ctx.user, artifact_id, rev)
    return artifact_zip_response(download)


@router.post("/account/artifacts/{artifact_id}/links", response_model=ArtifactLinkCreated)
def account_create_artifact_link(
    *,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
    artifact_id: uuid.UUID,
    body: ArtifactLinkCreate,
) -> Any:
    """Account-CLI analogue of ``POST /artifacts/{id}/links`` (owner only).

    The api-proxy refuses link creation (the response carries the token and
    code, C18); the CLI reaches it only here, from its interactive
    ``link create`` verb. The token is in this response only.
    """
    with artifact_errors():
        return ArtifactLinkService.create(db, account_ctx.user, artifact_id, body)


class MintChildTokenBody(BaseModel):
    machine_name: str = "My Machine"
    machine_info: str | None = None


@router.post("/account/agents/{agent_id}/mint")
async def mint_child_token(
    agent_id: uuid.UUID,
    body: MintChildTokenBody,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Mint a normal per-agent CLI token for the target agent (provenance-stamped).

    ``can_build``-gated: 403 if not buildable, 404 if inaccessible. Returns the
    child JWT (shown once) plus the workspace-bootstrap fields the CLI needs to
    write a standard per-agent workspace.
    """
    from app.services.agents.agent_service import CanBuildError

    try:
        return await AccountCLIService.mint_child_token(
            db=db,
            user=account_ctx.user,
            account_token=account_ctx.cli_token,
            agent_id=agent_id,
            machine_name=body.machine_name,
            machine_info=body.machine_info,
            request=request,
        )
    except CanBuildError as e:
        _raise_can_build_http(e)


@router.delete("/account/tokens/children/{child_token_id}", response_model=Message)
async def revoke_account_child_token(
    child_token_id: uuid.UUID,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Revoke a child token minted by the calling account token (``cinna agent
    unsync``).

    Authenticated by the account CLI token itself (not a user JWT). The target
    must be a ``token_type="cli"`` child stamped with this account token's id;
    any other token (other users', children of other account tokens, account
    tokens, nonexistent ids) returns 404 — existence-leak discipline. The child
    gets 401 on its next API call.
    """
    try:
        await AccountCLIService.revoke_child_token(
            db=db,
            account_token=account_ctx.cli_token,
            child_token_id=child_token_id,
            request=request,
        )
        return Message(message="CLI token revoked successfully")
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        )


# ── Account CLI Phase 3: convenience verbs + generic API escape hatch ────────
# All authenticated via the account CLI token (AccountCLIContextDep). The
# convenience verbs delegate to already-shipped services and reuse their 403/404
# mapping verbatim; the escape hatch re-dispatches into the rest of the API
# behind a single exclusion chokepoint. Phase 1's structural guard is untouched.


def _require_developer_account(account_ctx: AccountCLIContextDep) -> None:
    """Account-route developer gate (mirrors create_account_setup_token).

    The account workspace is a developer tool; the practical caller is always a
    developer, but we enforce explicitly so a demoted user is 403'd on the next
    state-changing call.
    """
    from app.services.users.role_service import RoleService

    try:
        RoleService.require_developer(account_ctx.user)
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))


@router.post("/account/agents", response_model=AgentPublic)
async def account_create_agent(
    body: AccountAgentCreateBody,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Create an agent from the account workspace (thin client).

    Delegates to the normal ``AgentService.create_agent`` path — the backend
    applies ALL defaults (default AI credentials, default env template,
    environment creation) exactly as ``POST /api/v1/agents/`` does. Returns the
    full ``AgentPublic`` record. ``require_developer``-gated (mirrors the UI
    create route). ``env_name`` is accepted-but-noop in v1 (O1).

    ``engine`` (optional) is a local agent manifest's ``runtime.engine``
    preference; the environment is created on the SDK it maps to (unsupported
    engines → OpenCode). If the user has no AI credential for that SDK the call
    fails with 400 before any agent row is written.
    """
    from app.services.environments.environment_service import AgentEnvironmentError

    _require_developer_account(account_ctx)
    try:
        return await AccountCLIService.create_agent(
            db=db, user=account_ctx.user, body=body, request=request
        )
    except WorkspaceNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except AgentEnvironmentError as e:
        # Missing/incompatible AI credential for the environment's SDK (400).
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except ValueError as e:
        # Agent-creation limit (and other domain rule failures) raised by
        # AgentService.create_agent through the account-CLI path.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))


@router.post("/account/connect/agent-api", response_model=ConnectAgentApiResponse)
async def account_connect_agent_api(
    body: AccountConnectAgentApiBody,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Wire a consumer agent to a producer agent's REST API (one-click connect).

    Delegates to ``AgentApiTokenService.connect_agent_api``, which enforces
    producer ownership (404 no-leak) and consumer ownership (403). 400 if the
    producer's REST API is disabled. ``require_developer``-gated at the route.
    """
    from app.services.agent_api.agent_api_token_service import AgentApiTokenError

    _require_developer_account(account_ctx)
    try:
        return await AccountCLIService.connect_agent_api(
            db=db, user=account_ctx.user, body=body, request=request
        )
    except AgentApiTokenError as e:
        raise HTTPException(status_code=e.status_code, detail=e.http_detail)


# ── Account CLI agent-api producer management ────────────────────────────────
# Reach the producer-side enable / refresh / spec actions through the account
# token. These mirror the UI's Integrations → Agent REST API card (enable toggle,
# Refresh button, View Spec) so a local coding agent can build a producer API and
# verify the harvested spec without opening the browser. Ownership is enforced by
# the underlying ``AgentApiService`` (404 no-leak); ``enable`` is
# ``require_developer``-gated (a state change), ``refresh`` / ``spec`` are
# diagnostic reads open to any account-token holder.


@router.post("/account/agent-api/enable")
async def account_agent_api_enable(
    body: AccountAgentApiEnableBody,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Toggle a producer agent's REST API on/off (``cinna agent-api enable``).

    Mirrors the UI ``PUT /agents/{id}`` ``agent_api_enabled`` toggle. Ownership
    is checked up front (404 no-leak); returns the resulting agent-api status so
    the verb doubles as a verify. ``require_developer``-gated at the route.
    """
    from app.services.agent_api.agent_api_service import AgentApiError

    _require_developer_account(account_ctx)
    try:
        return await AccountCLIService.set_agent_api_enabled(
            db=db,
            user=account_ctx.user,
            agent_id=body.agent_id,
            enabled=body.enabled,
            request=request,
        )
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.post("/account/agent-api/refresh")
async def account_agent_api_refresh(
    body: AccountAgentApiRefreshBody,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Force an on-demand spec + policy re-harvest (``cinna agent-api refresh``).

    Mirrors the producer ``POST /_refresh`` action; returns the resulting status
    (``last_error`` reflects a harvest failure — never raises on one). Ownership
    is checked up front (404 no-leak).
    """
    from app.services.agent_api.agent_api_service import AgentApiError

    try:
        return await AccountCLIService.refresh_agent_api(
            db=db,
            user=account_ctx.user,
            agent_id=body.agent_id,
            request=request,
        )
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.get("/account/agent-api/spec")
async def account_agent_api_spec(
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
    agent_id: uuid.UUID,
) -> Any:
    """
    Return a producer agent's harvested OpenAPI spec (``cinna agent-api spec``).

    Mirrors the owner ``GET /openapi.json`` preview. 404 if the agent is
    inaccessible (no-leak), 400 if the API is disabled, 503 if the env is not
    running and the spec cache is cold.
    """
    from app.services.agent_api.agent_api_service import AgentApiError

    try:
        return await AccountCLIService.get_agent_api_spec(
            db=db, user=account_ctx.user, agent_id=agent_id
        )
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.post("/account/agent-api/call", response_model=AccountAgentApiCallResult)
async def account_agent_api_call(
    body: AccountAgentApiCallBody,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Owner-side smoke test of a producer endpoint (``cinna agent-api call``).

    Invokes one endpoint on the producer's own REST API via the owner-preview
    proxy (no consumer token, no policy edge — query params ARE forwarded), so a
    builder can verify an endpoint directly instead of hand-rolling a consumer
    probe. Returns the buffered response (status + headers + body). Ownership is
    checked up front (404 no-leak), 400 if the API is disabled, 503 if the env
    is not running.
    """
    from app.services.agent_api.agent_api_service import AgentApiError

    try:
        return await AccountCLIService.call_agent_api(
            db=db,
            user=account_ctx.user,
            agent_id=body.agent_id,
            method=body.method,
            path=body.path,
            query=body.query,
            json_body=body.json_body,
        )
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


# ── Issued API keys (``cinna agent-api access``) ───────────────────────────
# Coded refusals: ``{"detail": {"code", "message"}}`` (the CLI's CodedRefusal
# shape). No response here ever carries a key value; rotate and reveal stay
# web-only.

_AGENT_API_FALLBACK_CODES: dict[int, str] = {
    400: "invalid_request",
    404: "not_found",
    409: "conflict",
}


def _raise_agent_api_coded(e: "AgentApiError") -> NoReturn:
    """Re-raise a service ``AgentApiError`` as a coded HTTP refusal."""
    code = e.code or _AGENT_API_FALLBACK_CODES.get(e.status_code, "invalid_request")
    raise HTTPException(
        status_code=e.status_code, detail={"code": code, "message": e.message}
    )


@router.get("/account/agent-api/access", response_model=AccountAgentApiAccess)
def account_agent_api_access(
    agent_id: uuid.UUID,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Everyone with access to a producer the caller owns: grants and issued keys
    per person (terminal keys included), the scope catalog and the web page
    that manages access. Never a key value. 404 ``agent_not_found`` (no leak).
    """
    from app.services.agent_api.agent_api_service import AgentApiError

    try:
        return AccountCLIService.list_agent_api_access(
            db=db, user=account_ctx.user, agent_id=agent_id
        )
    except AgentApiError as e:
        _raise_agent_api_coded(e)


@router.post("/account/agent-api/keys", response_model=AccountAgentApiKeyIssued)
async def account_agent_api_issue_key(
    body: AccountAgentApiKeyIssueBody,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Issue a key on a producer to a person named by email (null = the caller).
    The response never carries the value: a self-issue answers
    ``credential_url``, the page where the caller reveals it. Developer-gated.
    """
    from app.services.agent_api.agent_api_service import AgentApiError

    _require_developer_account(account_ctx)
    try:
        return await AccountCLIService.issue_agent_api_key(
            db=db, user=account_ctx.user, body=body
        )
    except AgentApiError as e:
        _raise_agent_api_coded(e)


@router.post("/account/agent-api/keys/revoke", response_model=AgentApiKeyPublic)
async def account_agent_api_revoke_key(
    body: AccountAgentApiKeyRevokeBody,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Revoke an issued key now. Idempotent (an already revoked key answers 200);
    the person's grant is left alone. Developer-gated.
    """
    from app.services.agent_api.agent_api_service import AgentApiError

    _require_developer_account(account_ctx)
    try:
        return await AccountCLIService.revoke_agent_api_key(
            db=db, user=account_ctx.user, agent_id=body.agent_id, key_id=body.key_id
        )
    except AgentApiError as e:
        _raise_agent_api_coded(e)


@router.put(
    "/account/agent-api/access/scopes", response_model=AccountAgentApiScopesResult
)
async def account_agent_api_set_scopes(
    body: AccountAgentApiScopesBody,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Set a person's scopes on a producer to exactly the given list, or remove
    their grant (``scopes: null``, idempotent). Keys are untouched.
    Developer-gated.
    """
    from app.services.agent_api.agent_api_service import AgentApiError

    _require_developer_account(account_ctx)
    try:
        return await AccountCLIService.set_agent_api_scopes(
            db=db, user=account_ctx.user, body=body
        )
    except AgentApiError as e:
        _raise_agent_api_coded(e)


# ── Agent-API connections of a consumer agent (``cinna agent-api connections``,
# ``cinna agent-api request``) ─────────────────────────────────────────────
# What the consumer agent's env sees, from the account workspace: the linked
# ``agent_api`` credentials (never a token), the producer's spec, and filing /
# listing capability requests with the linked connection (server-side, same
# service, limits and attribution as the env's ``_cinna`` route). Strictly the
# caller's own consumer agents; every 404 is ``not_found`` ("Agent not found"
# for a missing or foreign agent alike, or "No agent API connection <id> is
# linked to this agent"); 409 ``connection_unusable`` when the connection would
# not work in the env (listing capability requests only needs the producer).


@router.get(
    "/account/agents/{agent_id}/agent-api-connections",
    response_model=AccountAgentApiConnectionsPublic,
)
def account_list_agent_api_connections(
    agent_id: uuid.UUID,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    The ``agent_api`` credentials linked to a consumer agent, as its env sees
    them: URLs on the env's origin, ``improvement_requests_url`` (null when not
    usable), status, the caller's live scopes and ``sdk_lookup``. Never a token.
    """
    from app.services.agent_api.agent_api_consumer_connection_service import (
        AgentApiConsumerConnectionService,
    )
    from app.services.agent_api.agent_api_service import AgentApiError

    try:
        return AgentApiConsumerConnectionService.list_connections(
            db, account_ctx.user, agent_id
        )
    except AgentApiError as e:
        _raise_agent_api_coded(e)


@router.get("/account/agents/{agent_id}/agent-api-connections/{credential_id}/spec")
async def account_agent_api_connection_spec(
    agent_id: uuid.UUID,
    credential_id: uuid.UUID,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    The producer's OpenAPI spec through the linked connection (raw JSON, as
    ``spec_url`` serves it to the env). Refusals: 404 ``not_found``, 409
    ``connection_unusable``, 403 ``spec_not_exposed``, 400 ``api_disabled``,
    502 ``producer_error``, 503 ``env_unavailable``.
    """
    from app.services.agent_api.agent_api_consumer_connection_service import (
        AgentApiConsumerConnectionService,
    )
    from app.services.agent_api.agent_api_service import AgentApiError

    try:
        spec = await AgentApiConsumerConnectionService.get_spec(
            db, account_ctx.user, agent_id, credential_id
        )
    except AgentApiError as e:
        _raise_agent_api_coded(e)
    return JSONResponse(content=spec)


def _raise_capability_body_coded(e: CapabilityRequestBodyError) -> NoReturn:
    """The shared body parser's refusal as a coded detail (422 keeps the
    public route's ``message`` / ``errors`` / ``expected``)."""
    if e.status_code == 422:
        detail: dict[str, Any] = {
            "code": "invalid_capability_request",
            "message": e.message,
            "errors": e.errors,
            "expected": CAPABILITY_REQUEST_BODY_SHAPE,
        }
    elif e.status_code == 413:
        detail = {"code": "too_large", "message": e.message}
    else:
        detail = {"code": "invalid_request", "message": e.message}
    raise HTTPException(status_code=e.status_code, detail=detail)


@router.post(
    "/account/agents/{agent_id}/agent-api-connections/{credential_id}/capability-requests",
    response_model=AgentApiCapabilityRequestPublic,
    status_code=201,
    openapi_extra=capability_request_openapi_extra(),
)
async def account_file_capability_request(
    agent_id: uuid.UUID,
    credential_id: uuid.UUID,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    File a capability request on the connection's producer, as the consumer
    agent's env would (``AgentApiCapabilityRequestCreate``, read raw after
    auth). Developer-gated. Shares the env's per-requester rate limit (429
    ``rate_limited`` with ``Retry-After``). Refusals: 404 ``not_found``, 409
    ``connection_unusable``, 413 ``too_large``, 422
    ``invalid_capability_request``.
    """
    from app.services.agent_api.agent_api_consumer_connection_service import (
        AgentApiConsumerConnectionService,
    )
    from app.services.agent_api.agent_api_service import AgentApiError

    _require_developer_account(account_ctx)
    try:
        resolved = AgentApiConsumerConnectionService.resolve_connection(
            db, account_ctx.user, agent_id, credential_id
        )
    except AgentApiError as e:
        _raise_agent_api_coded(e)

    try:
        reject_oversized_content_length(request.headers.get("content-length"))
        body = parse_capability_request_body(await request.body())
    except CapabilityRequestBodyError as e:
        _raise_capability_body_coded(e)

    try:
        return await AgentApiConsumerConnectionService.file_capability_request(
            db, account_ctx.user, resolved, body
        )
    except ImprovementRequestDenied as e:
        headers = (
            {"Retry-After": str(e.retry_after)} if e.retry_after is not None else None
        )
        raise HTTPException(
            status_code=e.status_code,
            detail={"code": e.reason, "message": e.message},
            headers=headers,
        )


@router.get(
    "/account/agents/{agent_id}/agent-api-connections/{credential_id}/capability-requests",
    response_model=AgentApiCapabilityRequestsPublic,
)
def account_list_capability_requests(
    agent_id: uuid.UUID,
    credential_id: uuid.UUID,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    The caller's own capability requests on the connection's producer, newest
    first (≤ 50). Works on an unusable connection so earlier requests stay
    visible. Refusals: 404 ``not_found``, 409 ``connection_unusable`` only when
    the producer agent no longer exists.
    """
    from app.services.agent_api.agent_api_consumer_connection_service import (
        AgentApiConsumerConnectionService,
    )
    from app.services.agent_api.agent_api_service import AgentApiError

    try:
        return AgentApiConsumerConnectionService.list_capability_requests(
            db, account_ctx.user, agent_id, credential_id
        )
    except AgentApiError as e:
        _raise_agent_api_coded(e)


@router.post(
    "/account/agents/{agent_id}/restart-env",
    response_model=AccountRestartEnvResult,
)
async def account_restart_env(
    agent_id: uuid.UUID,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Restart an agent's active environment (``cinna agent restart-env``).

    Wraps the same restart path as the UI button so a builder can recover a
    stuck env / poisoned serving child without the raw
    ``environments/{id}/restart`` escape hatch. Build-rights gated
    (``assert_can_build`` → 404 no-leak / 403); 400 if there is no active
    environment. Blocks until the container is back, then returns its status.
    """
    from app.services.agent_api.agent_api_service import AgentApiError
    from app.services.agents.agent_service import CanBuildError
    from app.services.environments.environment_service import AgentEnvironmentError

    try:
        return await AccountCLIService.restart_agent_env(
            db=db, user=account_ctx.user, agent_id=agent_id, request=request
        )
    except CanBuildError as e:
        _raise_can_build_http(e)
    except AgentApiError as e:  # resolve_agent_only → 404 no-leak
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except AgentEnvironmentError as e:  # dangling env / lifecycle restart failure
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post(
    "/account/agents/{agent_id}/rebuild-env",
    response_model=AccountRebuildEnvResult,
)
async def account_rebuild_env(
    agent_id: uuid.UUID,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Rebuild an agent's active environment (``cinna agent rebuild-env``).

    The sibling of ``restart-env``, and not a synonym for it: a restart re-runs
    the same image, a rebuild replaces ``/app/core`` from the template. That
    distinction is the whole reason this route exists — a container built before
    a feature can only gain that feature's routes here, and until this existed
    the only way to do it from the CLI was the raw
    ``environments/{id}/rebuild`` escape hatch with a UUID the user had to go
    and find. Build-rights gated (``assert_can_build`` → 404 no-leak / 403);
    400 if there is no active environment. Blocks for the whole rebuild.
    """
    from app.services.agent_api.agent_api_service import AgentApiError
    from app.services.agents.agent_service import CanBuildError
    from app.services.environments.environment_service import AgentEnvironmentError

    try:
        return await AccountCLIService.rebuild_agent_env(
            db=db, user=account_ctx.user, agent_id=agent_id, request=request
        )
    except CanBuildError as e:
        _raise_can_build_http(e)
    except AgentApiError as e:  # resolve_agent_only → 404 no-leak
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except AgentEnvironmentError as e:  # dangling env / lifecycle rebuild failure
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/account/agents/{agent_id}/inspect", response_model=AccountAgentInspectResult)
async def account_inspect_agent(
    agent_id: uuid.UUID,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Show an agent's effective prompts / features / connected credentials
    (``cinna agent show``).

    Aggregates the agent's prompts (the DB fields synced verbatim into the
    runtime's prompt docs), enabled features, and connected credential metadata
    (name + type only — never a secret), plus live agent-api status when the
    REST API is enabled. Ownership-checked (404 no-leak). Diagnostic read.
    """
    from app.services.agent_api.agent_api_service import AgentApiError

    try:
        return await AccountCLIService.inspect_agent(
            db=db, user=account_ctx.user, agent_id=agent_id
        )
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.get("/account/connect/mcp/discoverable", response_model=DiscoverableAgents)
def account_list_discoverable_mcp(
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
    consumer_agent_id: uuid.UUID | None = None,
) -> Any:
    """
    Account-token passthrough to the MCP discoverable-agents picker (O2).

    Returns platform agents exposing an agent2agent connector the account user
    may consume, each with ``connector_id`` so the CLI can map
    ``--producer <agent>`` → ``connector_id`` before calling connect.
    """
    return AccountCLIService.list_discoverable_mcp_agents(
        db=db, user=account_ctx.user, consumer_agent_id=consumer_agent_id
    )


@router.post("/account/connect/mcp", response_model=MCPProviderConnectionResponse)
async def account_connect_mcp(
    body: AccountConnectMcpBody,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Wire a consumer agent to a producer agent's MCP (agent2agent) connector.

    Delegates to ``MCPProviderService.connect_to_agent``, which enforces producer
    connector ACL membership (403; missing/non-a2a connector → 404 no-leak) and
    consumer ownership (403). ``require_developer``-gated at the route.
    """
    from app.services.mcp_providers.mcp_provider_service import MCPProviderError

    _require_developer_account(account_ctx)
    try:
        return await AccountCLIService.connect_mcp(
            db=db, user=account_ctx.user, body=body, request=request
        )
    except MCPProviderError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


# ── Account CLI schedule management (full CRUD) ──────────────────────────────
# Reach the agent Config → Schedules card through the account token so a local
# coding agent can manage an agent's automatic-execution rules without the
# browser. Ownership is enforced 404-no-leak (``resolve_agent_only`` →
# ``AgentApiError``); the underlying CRUD delegates to ``AgentSchedulerService``
# (the same service the UI route uses), preserving the foreign-install read-only
# contract (consumers may toggle / run / view logs, not create / edit / delete).
# Writes are ``require_developer``-gated; list / generate-preview / logs are open
# diagnostic reads.

# Map the manual-run action → user-facing message (copy lives in the route, not
# the service — mirrors ``agents.py::_RUN_NOW_MESSAGES``).
_ACCOUNT_SCHEDULE_RUN_MESSAGES = {
    "executed": "Schedule triggered successfully",
    "env_starting": (
        "Environment is starting; the schedule will run automatically "
        "once it's ready."
    ),
}


@router.get(
    "/account/agents/{agent_id}/schedules", response_model=AgentSchedulesPublic
)
def account_list_schedules(
    agent_id: uuid.UUID,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """List an agent's schedules (``cinna agent schedule list``)."""
    from app.services.agent_api.agent_api_service import AgentApiError

    try:
        return AccountCLIService.list_schedules(
            db=db, user=account_ctx.user, agent_id=agent_id
        )
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.post(
    "/account/agents/{agent_id}/schedules/generate", response_model=ScheduleResponse
)
def account_generate_schedule(
    agent_id: uuid.UUID,
    body: ScheduleRequest,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """Natural-language → CRON preview (``cinna agent schedule generate``).

    Stateless: turns "every weekday at 7am" into a cron string + next-execution
    preview before ``create``. Ownership-checked (404 no-leak), not audited.
    """
    from app.services.agent_api.agent_api_service import AgentApiError

    try:
        return AccountCLIService.generate_schedule(
            db=db, user=account_ctx.user, agent_id=agent_id, body=body
        )
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.post(
    "/account/agents/{agent_id}/schedules", response_model=AgentSchedulePublic
)
async def account_create_schedule(
    agent_id: uuid.UUID,
    body: CreateScheduleRequest,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """Create a schedule (``cinna agent schedule create``).

    ``require_developer``-gated; foreign installs are publisher-managed (403).
    """
    from app.services.agent_api.agent_api_service import AgentApiError
    from app.services.agents.agent_scheduler_service import ScheduleError

    _require_developer_account(account_ctx)
    try:
        return await AccountCLIService.create_schedule(
            db=db, user=account_ctx.user, agent_id=agent_id, body=body, request=request
        )
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except ScheduleError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.put(
    "/account/agents/{agent_id}/schedules/{schedule_id}",
    response_model=AgentSchedulePublic,
)
async def account_update_schedule(
    agent_id: uuid.UUID,
    schedule_id: uuid.UUID,
    body: UpdateScheduleRequest,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """Update / toggle a schedule (``cinna agent schedule update``).

    ``require_developer``-gated. On a foreign install only ``enabled`` may
    change (403 for any other field) — the definition is publisher-authored.
    """
    from app.services.agent_api.agent_api_service import AgentApiError
    from app.services.agents.agent_scheduler_service import ScheduleError

    _require_developer_account(account_ctx)
    try:
        return await AccountCLIService.update_schedule(
            db=db,
            user=account_ctx.user,
            agent_id=agent_id,
            schedule_id=schedule_id,
            body=body,
            request=request,
        )
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except ScheduleError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.delete(
    "/account/agents/{agent_id}/schedules/{schedule_id}", response_model=Message
)
async def account_delete_schedule(
    agent_id: uuid.UUID,
    schedule_id: uuid.UUID,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """Delete a schedule (``cinna agent schedule delete``).

    ``require_developer``-gated; foreign installs are publisher-managed (403).
    """
    from app.services.agent_api.agent_api_service import AgentApiError
    from app.services.agents.agent_scheduler_service import ScheduleError

    _require_developer_account(account_ctx)
    try:
        await AccountCLIService.delete_schedule(
            db=db,
            user=account_ctx.user,
            agent_id=agent_id,
            schedule_id=schedule_id,
            request=request,
        )
        return Message(message="Schedule deleted successfully")
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except ScheduleError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.post(
    "/account/agents/{agent_id}/schedules/{schedule_id}/run", response_model=Message
)
async def account_run_schedule(
    agent_id: uuid.UUID,
    schedule_id: uuid.UUID,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """Trigger a schedule immediately (``cinna agent schedule run``).

    ``require_developer``-gated; allowed on foreign installs (Run now is a
    consumer-permitted action). The message reflects whether the env was
    already running or is being activated in the background.
    """
    from app.services.agent_api.agent_api_service import AgentApiError
    from app.services.agents.agent_scheduler_service import ScheduleError

    _require_developer_account(account_ctx)
    try:
        result = await AccountCLIService.run_schedule(
            db=db,
            user=account_ctx.user,
            agent_id=agent_id,
            schedule_id=schedule_id,
            request=request,
        )
        return Message(message=_ACCOUNT_SCHEDULE_RUN_MESSAGES[result.action])
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except ScheduleError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.get(
    "/account/agents/{agent_id}/schedules/{schedule_id}/logs",
    response_model=AgentScheduleLogsPublic,
)
def account_schedule_logs(
    agent_id: uuid.UUID,
    schedule_id: uuid.UUID,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """List a schedule's execution logs (``cinna agent schedule logs``)."""
    from app.services.agent_api.agent_api_service import AgentApiError
    from app.services.agents.agent_scheduler_service import ScheduleError

    try:
        return AccountCLIService.get_schedule_logs(
            db=db, user=account_ctx.user, agent_id=agent_id, schedule_id=schedule_id
        )
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except ScheduleError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


# ── Account CLI agent status management (access / refresh / set command) ──────
# Reach the agent Integrations → Agent status card through the account token.
# The status read + force-refresh are diagnostic (not audited); setting the
# status-refresh pre-command is a config state change (audited,
# ``require_developer``-gated). Ownership is enforced 404-no-leak.


@router.get(
    "/account/agents/{agent_id}/status", response_model=AccountAgentStatusResult
)
async def account_agent_status(
    agent_id: uuid.UUID,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
    force_refresh: bool = False,
) -> Any:
    """Agent status snapshot + configured pre-command (``cinna agent status``).

    ``force_refresh=true`` runs the full force flow (wake suspended env →
    pre-command → live STATUS.md read → cache fallback). Read — not audited.
    """
    from app.services.agent_api.agent_api_service import AgentApiError

    try:
        return await AccountCLIService.get_agent_status(
            db=db,
            user=account_ctx.user,
            agent_id=agent_id,
            force_refresh=force_refresh,
        )
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.post(
    "/account/agents/{agent_id}/status/refresh-command",
    response_model=AccountAgentStatusResult,
)
async def account_set_status_refresh_command(
    agent_id: uuid.UUID,
    body: AccountStatusRefreshCommandBody,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """Set the status-refresh pre-command (``cinna agent status set-command``).

    ``require_developer``-gated. Mirrors the Integrations → Agent status card's
    command input; returns the (cached) status plus the new command value.
    """
    from app.services.agent_api.agent_api_service import AgentApiError

    _require_developer_account(account_ctx)
    try:
        return await AccountCLIService.set_status_refresh_command(
            db=db,
            user=account_ctx.user,
            agent_id=agent_id,
            command=body.command,
            request=request,
        )
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


# ── Account CLI credential drafting verbs ────────────────────────────────────
# The account CLI scaffolds credentials as *drafts* (no secret values — the user
# fills them in the UI) and wires them to agents. SECURITY: none of these routes
# ever reads or writes a credential's secret value (Decision 6). Listing/updating
# return metadata-only `CredentialPublic` (never `with-data`); create/update
# accept no `credential_data`. Reads are open to the account token; writes are
# `require_developer`-gated like the other convenience verbs.


def _raise_credential_value_error(e: ValueError) -> None:
    """Map a credentials-service ValueError → 404 (not found) or 400."""
    status_code = (
        status.HTTP_404_NOT_FOUND
        if "not found" in str(e).lower()
        else status.HTTP_400_BAD_REQUEST
    )
    raise HTTPException(status_code=status_code, detail=str(e))


@router.get("/account/credentials/types", response_model=AccountCredentialTypesPublic)
def account_list_credential_types(
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Catalogue of credential types + the fields the user must fill per type.

    Lets the orchestrator pick a type and tell the user exactly which secret /
    config fields they'll need to supply after the draft is created.
    """
    return AccountCLIService.list_credential_types()


def _raise_not_owner(e: CredentialNotOwnerError) -> NoReturn:
    """403 for a write on a credential someone shared with the caller."""
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "not_owner",
            "message": (
                f"This credential is shared with you by {e.owner_email}; "
                "only the owner can change it."
            ),
        },
    )


@router.get("/account/credentials", response_model=CredentialsPublic)
def account_list_credentials(
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
    user_workspace_id: str | None = None,
) -> Any:
    """
    List the account user's credentials (metadata only — no secret values):
    the ones they own, then the ones shared with them (direct or through a
    group), each block sorted by name.

    ``user_workspace_id`` follows the standard filter semantics (omitted = all,
    ``""`` = Default workspace, a UUID = that workspace) and filters owned rows
    only; shared rows are always listed. A shared row has ``is_shared=true``,
    ``owner_email``, ``access_level``, ``share_source`` (null for a group-only
    share), ``via_groups`` and ``user_workspace_id=null``; it is read-only
    (PUT / DELETE answer 403 ``not_owner``). Each row carries a ``status``
    (``complete`` / ``incomplete``) so the orchestrator can see which drafts
    still need the user to fill them.
    """
    try:
        return AccountCLIService.list_credentials(
            db=db, user=account_ctx.user, user_workspace_id=user_workspace_id
        )
    except WorkspaceNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/account/credentials", response_model=AccountCredentialDraftResult)
async def account_create_credential(
    body: AccountCredentialCreateBody,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Create a *draft* credential (no secret value) in the active workspace.

    The credential is created empty (``status="incomplete"``); the response
    carries ``required_fields`` the user must fill plus a ``setup_url`` deep-link
    to the Credentials page. ``require_developer``-gated. 404 if
    ``user_workspace_id`` is not owned by the caller.
    """
    _require_developer_account(account_ctx)
    try:
        return await AccountCLIService.create_credential_draft(
            db=db, user=account_ctx.user, body=body, request=request
        )
    except CredentialDraftRefusedError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except OAuthAppError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    except WorkspaceNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


@router.put("/account/credentials/{credential_id}", response_model=CredentialPublic)
async def account_update_credential(
    credential_id: uuid.UUID,
    body: AccountCredentialUpdateBody,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Update a credential's metadata only (never its secret value).

    ``require_developer``-gated. 404 if the credential doesn't exist or isn't
    owned by the caller; 403 ``not_owner`` if it is shared with the caller.
    """
    _require_developer_account(account_ctx)
    try:
        return await AccountCLIService.update_credential_metadata(
            db=db,
            user=account_ctx.user,
            credential_id=credential_id,
            body=body,
            request=request,
        )
    except CredentialNotOwnerError as e:
        _raise_not_owner(e)
    except ValueError as e:
        _raise_credential_value_error(e)


@router.delete("/account/credentials/{credential_id}", response_model=Message)
async def account_delete_credential(
    credential_id: uuid.UUID,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
    force: bool = False,
) -> Any:
    """
    Delete a credential (blast-radius tier-gated).

    ``require_developer``-gated. 409 (with the structured deletion impact) when
    the credential is publisher-provided in a published bundle with active
    foreign installs, unless ``?force=true``. 404 if missing / not owned;
    403 ``not_owner`` if it is shared with the caller.
    """
    from app.services.credentials.credentials_service import CredentialInUseError

    _require_developer_account(account_ctx)
    try:
        await AccountCLIService.delete_credential(
            db=db,
            user=account_ctx.user,
            credential_id=credential_id,
            force=force,
            request=request,
        )
        return Message(message="Credential deleted successfully")
    except CredentialNotOwnerError as e:
        _raise_not_owner(e)
    except CredentialInUseError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=e.impact.model_dump(mode="json"),
        )
    except ValueError as e:
        _raise_credential_value_error(e)


@router.post(
    "/account/credentials/{credential_id}/share-with-agent",
    response_model=Message,
)
async def account_share_credential_with_agent(
    credential_id: uuid.UUID,
    body: AccountCredentialShareBody,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Attach a credential to an agent the account user owns (``share-with-agent``).

    Once the user fills the credential's secret value, its whitelisted fields
    sync to the agent's environment. ``require_developer``-gated. 404 if the
    credential or agent is missing / not owned.
    """
    _require_developer_account(account_ctx)
    try:
        await AccountCLIService.share_credential_with_agent(
            db=db,
            user=account_ctx.user,
            credential_id=credential_id,
            agent_id=body.agent_id,
            request=request,
        )
        return Message(message="Credential attached to agent successfully")
    except FileCredentialsTotalError as e:
        raise HTTPException(
            status_code=400, detail={"code": e.code, "message": e.message}
        )
    except ValueError as e:
        _raise_credential_value_error(e)


# ── Account CLI: Improvement Requests ────────────────────────────────────────
# Backing surface for ``cinna improve list|show|download|status``. Every route
# delegates to the same ``ImprovementRequestService`` the web routes use, so the
# ownership rules (recipient-or-requester read, recipient-only mutate, 404 for
# anyone else) cannot drift between the two transports.
#
# The ``improvement-requests`` prefix is deliberately NOT on the api-proxy
# denylist — ``cinna api`` can reach the JSON endpoints too. These exist for
# ergonomics and, in the archive's case, out of necessity: the proxy is
# JSON-only and cannot carry a binary body (the same reason
# ``/account/files/upload`` is a dedicated route).


def _raise_improvement_denied(e: ImprovementRequestDenied) -> None:
    """Map the service's typed refusal onto HTTP, preserving its status code.

    Mirrors ``improvement_requests._denied`` so the CLI transport reports the
    same status for the same refusal — 404 for an id the account user is not
    party to, 403 for a requester trying to mutate, 400 for a bad status value.
    """
    raise HTTPException(status_code=e.status_code, detail=e.message)


@router.get("/account/improvement-requests", response_model=ImprovementRequestsPublic)
def list_account_improvement_requests(
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
    status_filter: str | None = Query(default=None, alias="status"),
    agent_id: uuid.UUID | None = None,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, le=200),
) -> Any:
    """
    Cross-agent list of the improvement requests the account user *receives*.

    Spans every agent they own, unhandled first then newest — the CLI's entry point
    (``cinna improve list --status new``). Requests the account user submitted
    on somebody else's agent are not listed here; those are the web
    ``/improvement-requests/mine`` surface.
    """
    data, count = ImprovementRequestService.list_for_owner(
        db,
        account_ctx.user,
        status=status_filter,
        agent_id=agent_id,
        skip=skip,
        limit=limit,
    )
    return ImprovementRequestsPublic(data=data, count=count)


@router.get(
    "/account/improvement-requests/{request_id}",
    response_model=ImprovementRequestDetailPublic,
)
def get_account_improvement_request(
    request_id: uuid.UUID,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    One improvement request with its frozen runtime-context block
    (``cinna improve show <id>``). 404 for any id the account user is not party
    to — existence-leak-safe, like ``assert_can_build``.
    """
    try:
        improvement_request, _role = ImprovementRequestService.get_authorized(
            db, request_id, account_ctx.user
        )
    except ImprovementRequestDenied as e:
        _raise_improvement_denied(e)
    return ImprovementRequestService.to_detail_public(db, improvement_request)


@router.get("/account/improvement-requests/{request_id}/archive")
async def download_account_improvement_archive(
    request_id: uuid.UUID,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Response:
    """
    Download the improvement archive as a ZIP (``cinna improve download <id>``),
    which the CLI extracts into ``improvements/<short-id>/`` for a local coding
    agent to read.

    A dedicated route rather than an ``/account/api-proxy`` call: the proxy is
    JSON-only and cannot carry a binary body. Writes the same
    ``IMPROVEMENT_ARCHIVE_DOWNLOADED`` security event as the web route whenever
    the request crosses a user boundary.
    """
    try:
        improvement_request, _role = ImprovementRequestService.get_authorized(
            db, request_id, account_ctx.user
        )
    except ImprovementRequestDenied as e:
        _raise_improvement_denied(e)

    return await improvement_archive_response(
        db, improvement_request, account_ctx.user, http_request=request
    )


@router.patch(
    "/account/improvement-requests/{request_id}",
    response_model=ImprovementRequestDetailPublic,
)
async def update_account_improvement_request(
    request_id: uuid.UUID,
    body: ImprovementRequestUpdate,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """
    Close the loop: set status and/or resolution note
    (``cinna improve status <id> completed --note "…"``).

    Recipient only — a requester who is party to the row gets 403, a stranger
    404. The note is shown to the person who submitted the request.
    """
    try:
        improvement_request, _role = ImprovementRequestService.get_authorized(
            db, request_id, account_ctx.user
        )
        improvement_request = await ImprovementRequestService.update_status(
            db,
            improvement_request,
            account_ctx.user,
            status=body.status,
            note=body.resolution_note,
        )
    except ImprovementRequestDenied as e:
        _raise_improvement_denied(e)
    return ImprovementRequestService.to_detail_public(db, improvement_request)


@router.post("/account/api-proxy")
async def account_api_proxy(
    body: AccountApiProxyRequest,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Response:
    """
    Generic authenticated escape hatch into (most of) the platform API.

    Re-dispatches ``{method, path, query, json_body}`` internally as the account
    token's owning user (request-scoped backend-only JWT) and returns the inner
    response status/body verbatim. A single exclusion chokepoint
    (``assert_api_proxy_allowed``) runs BEFORE dispatch: credential/user-mgmt/
    admin/CLI/MFA/auth/streaming surfaces are denied (403 ``excluded_path`` /
    ``excluded_method``; 400 ``malformed_path``). Per-account-token rate-limited
    (429); request/response size-capped (413/502). The response is a raw
    passthrough (no ``response_model``) — only the CLI consumes it.
    """
    try:
        return await AccountApiProxyService.proxy(
            db=db,
            account_token=account_ctx.cli_token,
            user=account_ctx.user,
            req=body,
            request=request,
        )
    except ApiProxyDenied as e:
        # malformed_path → 400; excluded_path / excluded_method → 403. (The
        # request model's ``Literal`` method type means a bad method is rejected
        # 422 by Pydantic before policy runs, so ``excluded_method`` is in
        # practice only reachable for streaming-route targets.)
        code = (
            status.HTTP_400_BAD_REQUEST
            if e.reason == "malformed_path"
            else status.HTTP_403_FORBIDDEN
        )
        raise HTTPException(status_code=code, detail=e.message)


# ── Account Device-Login Flow (``cinna login``, RFC 8628) ────────────────────
# Five endpoints under ``/api/v1/cli/account/login/*``:
#   - start / poll / request are UNAUTHENTICATED (the caller's account token may
#     be dead — the user authenticates in the browser instead). They take only
#     ``SessionDep`` + ``Request`` (no auth dep), mirroring desktop_auth's public
#     ``/authorize`` / ``/token``.
#   - approve / reject require a signed-in platform user (``CurrentUser``), ANY
#     role — the requirements only ask that the approver be an authenticated
#     platform user, so there is intentionally NO developer-role gate here.
# ``poll`` ALWAYS returns HTTP 200; the flow state lives in ``status``.


def _map_device_login_error(e: DeviceLoginError) -> None:
    """Map a ``DeviceLoginError`` reason → HTTP status (existence-leak-safe)."""
    code = (
        status.HTTP_409_CONFLICT
        if e.reason == "already_resolved"
        else status.HTTP_404_NOT_FOUND  # not_found / expired
    )
    raise HTTPException(status_code=code, detail=e.message)


@router.post("/account/login/start", response_model=DeviceLoginStartResponse)
def device_login_start(
    body: DeviceLoginStartRequest,
    request: Request,
    db: SessionDep,
) -> Any:
    """Begin a device-login request (``cinna login``). Unauthenticated.

    Returns the ``device_code`` (raw, single-use), a human ``user_code``, the
    verification URLs, and the poll ``interval`` / ``expires_in``. Per-IP rate
    limited (429).
    """
    return DeviceLoginService.start(
        db=db,
        machine_name=body.machine_name,
        machine_info=body.machine_info,
        request=request,
    )


@router.post(
    "/account/login/poll",
    response_model=DeviceLoginPollResponse,
    response_model_exclude_none=True,
)
async def device_login_poll(
    body: DeviceLoginPollRequest,
    request: Request,
    db: SessionDep,
) -> Any:
    """Poll for the device-login result. Unauthenticated; ALWAYS HTTP 200.

    The flow state is in ``status`` (``authorization_pending`` / ``slow_down`` /
    ``authorized`` / ``access_denied`` / ``expired_token``). Only ``authorized``
    carries ``account_token`` + the URL/machine extras (single-use — a second
    poll returns ``expired_token``).
    """
    return await DeviceLoginService.poll(
        db=db, device_code=body.device_code, request=request
    )


@router.get("/account/login/request", response_model=DeviceLoginRequestPublic)
def device_login_request_metadata(
    user_code: str,
    db: SessionDep,
) -> Any:
    """Browser display metadata for a ``user_code``. Unauthenticated (display only).

    Returns ``user_code`` / ``machine_name`` / ``machine_info`` / ``status`` — no
    ``device_code``, token, IP, or approver. Unknown / consumed → 404.
    """
    public = DeviceLoginService.get_request_for_display(db=db, user_code=user_code)
    if public is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Login request not found"
        )
    return public


@router.post(
    "/account/login/approve",
    response_model=Message,
    dependencies=[NoCliExchangedSession],
)
async def device_login_approve(
    body: DeviceLoginResolveBody,
    request: Request,
    db: SessionDep,
    current_user: CurrentUser,
) -> Any:
    """Approve a pending device-login request (signed-in platform user, any role).

    Mints a fresh account CLI token bound to the approver and flips the poll to
    ``authorized``. 404 (unknown/expired) / 409 (already resolved).
    """
    try:
        await DeviceLoginService.approve(
            db=db, user=current_user, user_code=body.user_code, request=request
        )
    except DeviceLoginError as e:
        _map_device_login_error(e)
    return Message(message="Device login approved")


@router.post("/account/login/reject", response_model=Message)
async def device_login_reject(
    body: DeviceLoginResolveBody,
    request: Request,
    db: SessionDep,
    current_user: CurrentUser,
) -> Any:
    """Reject a pending device-login request (signed-in platform user, any role).

    Flips the poll to ``access_denied``; no token is minted. 404 / 409 as above.
    """
    try:
        await DeviceLoginService.reject(
            db=db, user=current_user, user_code=body.user_code, request=request
        )
    except DeviceLoginError as e:
        _map_device_login_error(e)
    return Message(message="Device login rejected")


# ── Account CLI → desktop token exchange ─────────────────────────────────────


@router.post("/account/desktop-token", response_model=AccountDesktopTokenResponse)
async def exchange_account_token_for_desktop_token(
    body: AccountDesktopTokenBody,
    request: Request,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
) -> Any:
    """Exchange this account CLI token for a Cinna Desktop access + refresh pair.

    Lets Cinna Desktop link a workshop tree that already contains an
    ``account.json`` without sending the user through a browser consent. The
    tokens are bound to the supplied desktop ``client_id``; a desktop that has
    none yet omits it and is lazily registered from ``device_name`` /
    ``platform`` / ``app_version``, exactly as the consent flow registers it.
    The response adds the account email so the desktop can name the profile.

    The CLI token is used, not spent: this neither consumes nor revokes it.

    **This converts a scope-restricted credential into a full user session.** The
    reasoning, what is deliberately *not* claimed about it, and the reasons a
    future editor must not "fix" it by minting a narrowed token all live in
    ``AccountCLIService.exchange_for_desktop_token`` — read it before changing
    anything here.

    403 if ``client_id`` names a client that is revoked, unknown, or another
    user's (raised by the desktop-auth service and passed through unchanged, so
    the three cases stay indistinguishable to the caller). 429 past the
    per-account-token exchange ceiling.

    The issued session is revoked by disconnecting it in Settings → App Sessions
    **or** by revoking the account CLI token that bought it — the latter
    cascades, so rotating a leaked ``account.json`` does not leave a live
    desktop app behind.
    """
    return await AccountCLIService.exchange_for_desktop_token(
        db=db,
        user=account_ctx.user,
        cli_token=account_ctx.cli_token,
        body=body,
        request=request,
    )


# ── CLI: message drafts ──────────────────────────────────────────────────────
# The CLI prepares a message; the user approves it on the web or desktop.
# Nothing is sent here, and the CLI reads back only the outcome. Multipart like
# ``POST /messages``: ``payload`` is JSON ``{to, title, summary, body}``, each
# file's name is its relative path.


def _parse_draft_payload(payload: str) -> UserMessageDraftInput:
    try:
        return UserMessageDraftInput.model_validate_json(payload)
    except ValidationError as exc:
        # Never echo the input: it is the message.
        raise HTTPException(
            status_code=422,
            detail=exc.errors(include_url=False, include_context=False, include_input=False),
        ) from exc


def _draft_sources(files: list[UploadFile] | None) -> list[SourceFile]:
    uploads = files or []
    if any(not upload.filename for upload in uploads):
        raise HTTPException(status_code=422, detail="Every uploaded file needs a filename")
    return [SourceFile(upload.filename or "", upload.file) for upload in uploads]


@router.post(
    "/account/messages/drafts", response_model=UserMessageDraftCreated, status_code=201
)
def account_create_message_draft(
    *,
    db: SessionDep,
    account_ctx: AccountCLIContextDep,
    background_tasks: BackgroundTasks,
    payload: str = Form(...),
    files: list[UploadFile] | None = File(None),
) -> Any:
    """Prepare a message from the account user for them to approve."""
    data = _parse_draft_payload(payload)
    with user_message_errors():
        created, effects = UserMessageDraftService.create_from_cli(
            db, owner=account_ctx.user, agent=None, data=data, files=_draft_sources(files)
        )
    background_tasks.add_task(run_draft_post_commit, effects)
    return created


@router.get("/account/messages/drafts/{draft_id}", response_model=UserMessageDraftState)
def account_get_message_draft_status(
    db: SessionDep, account_ctx: AccountCLIContextDep, draft_id: uuid.UUID
) -> Any:
    """The outcome of a draft this account token's CLI prepared."""
    with user_message_errors():
        return UserMessageDraftService.cli_status(db, account_ctx.user.id, draft_id, None)


@router.post(
    "/agents/{agent_id}/messages/drafts",
    response_model=UserMessageDraftCreated,
    status_code=201,
)
def agent_cli_create_message_draft(
    *,
    agent_id: uuid.UUID,
    db: SessionDep,
    cli_ctx: CLIContextDep,
    background_tasks: BackgroundTasks,
    payload: str = Form(...),
    files: list[UploadFile] | None = File(None),
) -> Any:
    """Prepare a message from the agent's owner, on behalf of this agent's CLI."""
    _verify_cli_agent_scope(cli_ctx, agent_id)
    data = _parse_draft_payload(payload)
    with user_message_errors():
        created, effects = UserMessageDraftService.create_from_cli(
            db, owner=cli_ctx.user, agent=cli_ctx.agent, data=data, files=_draft_sources(files)
        )
    background_tasks.add_task(run_draft_post_commit, effects)
    return created


@router.get(
    "/agents/{agent_id}/messages/drafts/{draft_id}", response_model=UserMessageDraftState
)
def agent_cli_get_message_draft_status(
    agent_id: uuid.UUID, draft_id: uuid.UUID, db: SessionDep, cli_ctx: CLIContextDep
) -> Any:
    """The outcome of a draft this agent's CLI prepared."""
    _verify_cli_agent_scope(cli_ctx, agent_id)
    with user_message_errors():
        return UserMessageDraftService.cli_status(db, cli_ctx.user.id, draft_id, agent_id)
