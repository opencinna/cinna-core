"""
Admin Agent Environments API

Superuser-only endpoints for managing all AgentEnvironment records
across the platform. Provides listing and bulk/individual rebuild
operations.

All routes require an authenticated superuser (403 for anyone else).
"""
import uuid
import logging
from datetime import datetime
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.deps import SessionDep, get_current_active_superuser
from app.core.config import settings
from app.models import (
    AgentEnvActionLogDetailPublic,
    AgentEnvActionLogPublic,
    AgentEnvActionLogsPublic,
    AgentEnvAuditCatalogPublic,
    Message,
    User,
)
from app.models.environments.environment import (
    AdminAgentEnvironmentsPublic,
    AdminBulkRebuildRequest,
    AdminBulkRebuildResponse,
)
from app.services.environments.admin_environment_service import AdminEnvironmentService
from app.utils import create_task_with_error_logging
from app.services.environments.agent_env_action_log_service import (
    AgentEnvActionLogService,
    EnvAuditFilters,
)
from app.services.environments.environment_service import (
    EnvironmentService,
    EnvironmentNotFoundError,
    AgentNotFoundError,
)
from app.services.events.security_event_service import SecurityEventService
from app.models.events.security_event import SecurityEventCreate

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/agent-environments", tags=["admin-environments"])

SuperUser = Annotated[User, Depends(get_current_active_superuser)]


@router.get("/", response_model=AdminAgentEnvironmentsPublic)
def list_admin_environments(
    session: SessionDep,
    current_user: SuperUser,
    template: Optional[str] = Query(None, description="Filter by template name (env_name)"),
    status: Optional[str] = Query(None, description="Filter by environment status"),
    is_stale: Optional[bool] = Query(None, description="Filter by staleness (current_image_tag != expected)"),
    in_use: Optional[bool] = Query(None, description="Filter by in-use flag"),
    update_available: Optional[bool] = Query(
        None,
        description=(
            "Filter by bundle update availability (consumer install running "
            "an older revision than the bundle's latest)"
        ),
    ),
    owner_id: Optional[uuid.UUID] = Query(None, description="Filter by agent owner user ID"),
    search: Optional[str] = Query(None, description="Search agent name, instance name, owner email/username"),
    image_version: Optional[str] = Query(
        None, description='Filter by recorded image version (exact; "unknown" matches never recorded)'
    ),
    opencode_version: Optional[str] = Query(
        None, description='Filter by recorded OpenCode version (exact; "unknown" matches never recorded)'
    ),
    claude_code_version: Optional[str] = Query(
        None, description='Filter by recorded Claude Code CLI version (exact; "unknown" matches never recorded)'
    ),
    versions_current: Optional[bool] = Query(
        None,
        description=(
            "Filter by versions_current (image, OpenCode and Claude Code "
            "versions all recorded and equal to the template's expected values)"
        ),
    ),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> Any:
    """
    List all agent environments across the platform (admin view).

    Returns enriched rows with owner info, template staleness, in-use flags,
    bundle install state and engine/runtime versions. Filters for is_stale,
    in_use, update_available, the version filters and versions_current are
    applied after enrichment.
    """
    return AdminEnvironmentService.list_environments(
        session=session,
        template=template,
        status=status,
        is_stale=is_stale,
        in_use=in_use,
        update_available=update_available,
        owner_id=owner_id,
        search=search,
        image_version=image_version,
        opencode_version=opencode_version,
        claude_code_version=claude_code_version,
        versions_current=versions_current,
        skip=skip,
        limit=limit,
    )


@router.get("/action-logs", response_model=AgentEnvActionLogsPublic)
def list_admin_action_logs(
    session: SessionDep,
    current_user: SuperUser,
    action: Optional[list[str]] = Query(None, description="Match any of these actions"),
    status: Optional[list[str]] = Query(None, description="Match any of these statuses"),
    actor_type: Optional[list[str]] = Query(None, description="Match any of these actor types"),
    trigger: Optional[list[str]] = Query(None, description="Match any of these triggers"),
    kind: Optional[list[str]] = Query(None, description="Match any of these row kinds"),
    environment_id: Optional[uuid.UUID] = Query(None),
    agent_id: Optional[uuid.UUID] = Query(None),
    owner_id: Optional[uuid.UUID] = Query(None),
    batch_id: Optional[uuid.UUID] = Query(None),
    actor_user_id: Optional[uuid.UUID] = Query(None),
    date_from: Optional[datetime] = Query(None, description="executed_at >= date_from"),
    date_to: Optional[datetime] = Query(None, description="executed_at <= date_to"),
    include_noise: bool = Query(
        False, description="Include routine rows (automatic power-state changes, reads)"
    ),
    include_steps: bool = Query(False, description="Include step rows"),
    search: Optional[str] = Query(
        None, description="Search agent name, instance name, owner email, actor label"
    ),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
) -> Any:
    """
    Fleet-wide env audit log, newest first (admin view).

    Routine rows are hidden unless ``include_noise`` is set, for every filter
    combination; errors are never routine. Steps are hidden unless
    ``include_steps`` is set (they are read through the detail endpoint).
    """
    filters = EnvAuditFilters(
        action=action,
        status=status,
        actor_type=actor_type,
        trigger=trigger,
        kind=kind,
        environment_id=environment_id,
        agent_id=agent_id,
        owner_id=owner_id,
        batch_id=batch_id,
        actor_user_id=actor_user_id,
        date_from=date_from,
        date_to=date_to,
        include_noise=include_noise,
        include_steps=include_steps,
        search=search or None,
    )
    rows = AgentEnvActionLogService.admin_list(session, filters, skip=skip, limit=limit)
    count = AgentEnvActionLogService.admin_count(session, filters)
    return AgentEnvActionLogsPublic(
        data=[AgentEnvActionLogPublic.model_validate(r, from_attributes=True) for r in rows],
        count=count,
    )


@router.get("/action-logs/catalog", response_model=AgentEnvAuditCatalogPublic)
def get_admin_action_log_catalog(current_user: SuperUser) -> Any:
    """The audit log's filter vocabulary: actions, triggers, actor types, kinds, statuses."""
    return AgentEnvActionLogService.catalog()


@router.get("/action-logs/{log_id}", response_model=AgentEnvActionLogDetailPublic)
def get_admin_action_log_detail(
    log_id: uuid.UUID,
    session: SessionDep,
    current_user: SuperUser,
) -> Any:
    """One audit row with its operation's steps (ascending) and captured output."""
    detail = AgentEnvActionLogService.get_detail(session, log_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Action log not found")
    return detail


@router.post("/bulk-rebuild", response_model=AdminBulkRebuildResponse)
async def bulk_rebuild_environments(
    session: SessionDep,
    current_user: SuperUser,
    body: AdminBulkRebuildRequest,
) -> Any:
    """
    Queue a rebuild for each environment in the request.

    Environments in transitional states are skipped (returned in skipped list).
    Rebuilds run in parallel, throttled by ADMIN_BULK_REBUILD_CONCURRENCY.
    Returns immediately; status updates arrive via ENVIRONMENT_STATUS_CHANGED events.
    """
    if len(body.environment_ids) > settings.ADMIN_ENV_MAX_BULK_SIZE:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Too many environments in a single bulk request. "
                f"Maximum is {settings.ADMIN_ENV_MAX_BULK_SIZE}. "
                f"Split your selection and retry."
            ),
        )

    return await AdminEnvironmentService.bulk_rebuild(
        session=session,
        env_ids=body.environment_ids,
        actor=current_user,
    )


@router.post("/{env_id}/rebuild", response_model=Message)
async def rebuild_single_environment(
    env_id: uuid.UUID,
    session: SessionDep,
    current_user: SuperUser,
) -> Any:
    """
    Trigger a rebuild for a single environment (admin path).

    Thin wrapper around the existing rebuild path; uses the superuser access
    bypass so the admin can rebuild any user's environment.
    """
    try:
        environment, _agent = EnvironmentService.get_environment_with_access_check(
            session=session,
            env_id=env_id,
            user_id=current_user.id,
            is_superuser=True,
        )
    except EnvironmentNotFoundError:
        raise HTTPException(status_code=404, detail="Environment not found")
    except AgentNotFoundError:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Emit audit event
    try:
        await SecurityEventService.create_event(
            session=session,
            user_id=current_user.id,
            data=SecurityEventCreate(
                environment_id=env_id,
                agent_id=environment.agent_id,
                event_type="admin.environment.rebuild",
                severity="low",
                details={
                    "bulk": False,
                    "initiator_user_id": str(current_user.id),
                },
            ),
        )
    except Exception as e:
        logger.warning(f"Failed to emit security event for single rebuild {env_id}: {e}")

    # Run rebuild in background (same pattern as user-triggered rebuild)
    create_task_with_error_logging(
        AdminEnvironmentService._rebuild_env_background(
            env_id, AdminEnvironmentService.admin_audit_fields(current_user)
        ),
        task_name=f"admin_rebuild_env_{env_id}",
    )

    return Message(message="Rebuild queued")
