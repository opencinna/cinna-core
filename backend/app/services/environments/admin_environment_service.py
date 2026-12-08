"""
Admin Environment Service

Provides superuser-only operations for managing all AgentEnvironment rows
across the entire platform: listing with enrichment, template summaries,
and bulk rebuild triggering.

No new data is modified here except via the existing EnvironmentService.rebuild_environment
path (which owns all lifecycle state transitions).
"""
import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Optional

from sqlalchemy import func, or_
from sqlmodel import Session, select

from app.core.config import settings
from app.core.db import create_session
from app.models import User
from app.models.agents.agent import Agent
from app.models.bundles.agent_bundle import AgentBundle
from app.models.bundles.agent_bundle_revision import AgentBundleRevision
from app.models.environments.environment import (
    AdminAgentEnvironmentPublic,
    AdminAgentEnvironmentsPublic,
    AdminBulkRebuildResponse,
    AdminBulkSkipped,
    AdminTemplateInfoPublic,
    AdminVersionFacetsPublic,
    AgentEnvironment,
)
from app.models.events.security_event import SecurityEvent
from app.models.sessions.session import Session as ChatSession
from app.services.environments.environment_service import EnvironmentService
from app.services.environments.env_audit import env_action_context
from app.services.environments.env_audit.catalog import (
    ACTOR_ADMIN,
    TRIGGER_ADMIN_BULK_REBUILD,
    TRIGGER_ADMIN_REBUILD,
)
from app.services.environments.model_health_service import evaluate_environment
from app.services.environments.template_image_service import (
    TemplateVersions,
    template_image_service,
)
from app.utils import create_task_with_error_logging

logger = logging.getLogger(__name__)

# Statuses that block a new rebuild from being triggered
_TRANSITIONAL_STATUSES = frozenset({
    "creating",
    "building",
    "initializing",
    "starting",
    "rebuilding",
    "activating",
})

# Statuses that count an environment as "in use" without further checks
_IN_USE_STATUSES = frozenset({
    "running",
    "activating",
    "starting",
    "rebuilding",
})

# Threshold for "recent session" check (session is still considered active if
# last message was sent within this window)
_RECENT_SESSION_THRESHOLD_MINUTES = 10


# Facet / filter literal standing for a NULL (never recorded) version.
UNKNOWN_VERSION = "unknown"


def _versions_current(
    image_version: str | None,
    opencode_version: str | None,
    claude_code_version: str | None,
    expected: TemplateVersions,
) -> bool:
    """True only when image, OpenCode and Claude Code versions are all known
    and equal the template's expected values. A NULL on either side (never
    recorded, or a template/LABEL/ARG missing) never counts as current."""
    pairs = (
        (image_version, expected.image_version),
        (opencode_version, expected.opencode),
        (claude_code_version, expected.claude_code_cli),
    )
    return all(actual is not None and actual == want for actual, want in pairs)


def _version_matches(actual: str | None, wanted: str) -> bool:
    """Exact match; the literal ``"unknown"`` matches a NULL version."""
    if wanted == UNKNOWN_VERSION:
        return actual is None
    return actual == wanted


def _semver_key(version: str) -> tuple:
    """Sort key for newest-first ordering of dotted versions.

    Numeric dot-parts compare as integers (``2.1.318`` > ``2.1.32``); a part
    that is not a plain integer (pre-release suffixes, odd strings) sorts
    below any numeric part at the same position, then by text.
    """
    parts: list[tuple[int, int, str]] = []
    for part in version.lstrip("vV").split("."):
        if part.isdigit():
            parts.append((1, int(part), ""))
        else:
            parts.append((0, 0, part))
    return tuple(parts)


def _sorted_facet(values: set[str | None]) -> list[str]:
    """Distinct values newest first by semver, ``"unknown"`` (NULL) last."""
    known = sorted((v for v in values if v is not None), key=_semver_key, reverse=True)
    if None in values:
        known.append(UNKNOWN_VERSION)
    return known


def _template_exists(env_name: str) -> bool:
    """Return True if the template directory with a Dockerfile is present.

    Used to detect environments whose ``env_name`` references a template that
    is no longer installed on the server — in that case we render the row with
    ``expected_image_tag=None`` so the UI can surface the "template missing"
    state.
    """
    return (Path(settings.ENV_TEMPLATES_DIR) / env_name / "Dockerfile").exists()


class AdminEnvironmentService:
    """Service providing admin-level operations over all environments."""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @staticmethod
    def list_environments(
        session: Session,
        *,
        template: Optional[str] = None,
        status: Optional[str] = None,
        is_stale: Optional[bool] = None,
        in_use: Optional[bool] = None,
        update_available: Optional[bool] = None,
        owner_id: Optional[uuid.UUID] = None,
        search: Optional[str] = None,
        image_version: Optional[str] = None,
        opencode_version: Optional[str] = None,
        claude_code_version: Optional[str] = None,
        versions_current: Optional[bool] = None,
        skip: int = 0,
        limit: int = 100,
    ) -> AdminAgentEnvironmentsPublic:
        """
        Return all environments enriched with admin-only metadata.

        Filters are applied after enrichment because is_stale, in_use, and
        update_available are computed fields (not stored directly on the row).

        Args:
            session: Database session.
            template: Filter by env_name (exact).
            status: Filter by status (exact).
            is_stale: Filter by computed is_stale flag.
            in_use: Filter by computed in_use flag.
            update_available: Filter by computed bundle update_available flag.
            owner_id: Filter by agent owner user ID.
            search: ILIKE match against agent name, instance_name, owner email/username.
            image_version: Recorded image version (exact; "unknown" matches NULL).
            opencode_version: Recorded OpenCode version (exact; "unknown" matches NULL).
            claude_code_version: Recorded Claude Code CLI version (exact; "unknown" matches NULL).
            versions_current: Filter by the computed versions_current flag.
            skip: Pagination offset.
            limit: Page size (hard-capped at 500).

        Returns:
            AdminAgentEnvironmentsPublic with enriched rows, aggregate counts,
            and per-template summary.
        """
        limit = min(limit, 500)

        # Single query: join environment → agent → user, plus an optional
        # bundle (NULL for standalone agents that were never published or
        # installed from a bundle).
        query = (
            select(AgentEnvironment, Agent, User, AgentBundle)
            .join(Agent, Agent.id == AgentEnvironment.agent_id)
            .join(User, User.id == Agent.owner_id)
            .outerjoin(AgentBundle, AgentBundle.id == Agent.bundle_uuid)
            # A stable order, so a paged list does not reshuffle between
            # requests: a rebuild rewrites the row, and without an ORDER BY
            # Postgres is free to return it somewhere else next time.
            .order_by(Agent.name, AgentEnvironment.instance_name, AgentEnvironment.id)
        )

        # Pre-query filters (push down what we can to the DB)
        if template:
            query = query.where(AgentEnvironment.env_name == template)
        if status:
            query = query.where(AgentEnvironment.status == status)
        if owner_id:
            query = query.where(Agent.owner_id == owner_id)

        # Search (ILIKE across agent name, instance_name, email, username)
        if search:
            like_pattern = f"%{search}%"
            query = query.where(
                or_(
                    Agent.name.ilike(like_pattern),
                    AgentEnvironment.instance_name.ilike(like_pattern),
                    User.email.ilike(like_pattern),
                    User.username.ilike(like_pattern),  # type: ignore[attr-defined]
                )
            )

        rows = list(session.exec(query).all())

        # Cache expected tags per env_name to avoid re-hashing template files per row.
        # get_image_tag / compute_template_hash are deterministic and never raise;
        # the "template missing" case is detected explicitly via _template_exists.
        _tag_cache: dict[str, tuple[str | None, str | None]] = {}

        def _get_expected(env_name: str) -> tuple[str | None, str | None]:
            """Returns (expected_image_tag, expected_hash12) or (None, None) if template missing."""
            if env_name not in _tag_cache:
                if _template_exists(env_name):
                    tag = template_image_service.get_image_tag(env_name)
                    hash12 = template_image_service.compute_template_hash(env_name)
                    _tag_cache[env_name] = (tag, hash12)
                else:
                    _tag_cache[env_name] = (None, None)
            return _tag_cache[env_name]

        _versions_cache: dict[str, TemplateVersions] = {}

        def _get_expected_versions(env_name: str) -> TemplateVersions:
            """Expected versions per template, parsed once per request."""
            if env_name not in _versions_cache:
                _versions_cache[env_name] = template_image_service.expected_versions(env_name)
            return _versions_cache[env_name]

        # Batch-load recent-session counts for all envs in the result set in a
        # single aggregated query, then index by environment_id. Avoids the N+1
        # that would otherwise run _count_recent_sessions per environment.
        env_ids = [env.id for env, _, _, _ in rows]
        counts_by_env: dict[uuid.UUID, int] = {}
        if env_ids:
            threshold = datetime.now(UTC) - timedelta(minutes=_RECENT_SESSION_THRESHOLD_MINUTES)
            counts_rows = session.exec(
                select(ChatSession.environment_id, func.count())
                .where(
                    ChatSession.environment_id.in_(env_ids),  # type: ignore[attr-defined]
                    ChatSession.last_message_at >= threshold,
                )
                .group_by(ChatSession.environment_id)
            ).all()
            counts_by_env = {eid: c for eid, c in counts_rows if eid is not None}

        # Batch-resolve every revision referenced by the page (installed on the
        # agent + latest on the bundle) in ONE query, indexed by id. This list
        # is fleet-wide, so a per-row session.get would be the same N+1 that
        # already bit the model-health roll-up.
        referenced_revision_ids: set[uuid.UUID] = set()
        for _, agent, _, bundle in rows:
            if agent.installed_revision_id is not None:
                referenced_revision_ids.add(agent.installed_revision_id)
            if bundle is not None and bundle.latest_revision_id is not None:
                referenced_revision_ids.add(bundle.latest_revision_id)

        revisions_by_id: dict[uuid.UUID, AgentBundleRevision] = {}
        if referenced_revision_ids:
            revision_rows = session.exec(
                select(AgentBundleRevision).where(
                    AgentBundleRevision.id.in_(referenced_revision_ids)  # type: ignore[attr-defined]
                )
            ).all()
            revisions_by_id = {rev.id: rev for rev in revision_rows}

        enriched: list[AdminAgentEnvironmentPublic] = []
        for env, agent, user, bundle in rows:
            expected_tag, expected_hash = _get_expected(env.env_name)
            expected_versions = _get_expected_versions(env.env_name)

            # Derive current hash from stored image tag (last 12 chars after the colon)
            current_hash: str | None = None
            if env.current_image_tag and ":" in env.current_image_tag:
                current_hash = env.current_image_tag.split(":", 1)[1]

            # is_stale: NULL current tag always counts as stale; a missing template
            # is also stale (admin needs to see it).
            if expected_tag is None:
                computed_is_stale = True
            else:
                computed_is_stale = env.current_image_tag != expected_tag

            # in_use and active_sessions_count (using batch-loaded counts)
            sessions_count = counts_by_env.get(env.id, 0)
            computed_in_use = AdminEnvironmentService._derive_in_use(env, sessions_count)

            # Cheap model-health roll-up (catalog + cached discovered_models).
            # The agent row is already loaded from the join, so pass it through
            # to avoid an extra Agent PK lookup per row across the whole fleet.
            model_health_warning = evaluate_environment(
                session, env, agent=agent
            ).has_warning

            # Bundle install enrichment (revisions come from the batched dict).
            latest_revision_id = bundle.latest_revision_id if bundle else None
            installed_rev = (
                revisions_by_id.get(agent.installed_revision_id)
                if agent.installed_revision_id is not None
                else None
            )
            latest_rev = (
                revisions_by_id.get(latest_revision_id)
                if latest_revision_id is not None
                else None
            )
            computed_update_available = (
                bundle is not None
                and latest_revision_id is not None
                and agent.installed_revision_id != latest_revision_id
                and not agent.is_publisher_install
            )

            row = AdminAgentEnvironmentPublic(
                id=env.id,
                agent_id=env.agent_id,
                env_name=env.env_name,
                env_version=env.env_version,
                instance_name=env.instance_name,
                type=env.type,
                status=env.status,
                status_message=env.status_message,
                is_active=env.is_active,
                created_at=env.created_at,
                updated_at=env.updated_at,
                last_health_check=env.last_health_check,
                last_activity_at=env.last_activity_at,
                agent_sdk_conversation=env.agent_sdk_conversation,
                agent_sdk_building=env.agent_sdk_building,
                model_override_conversation=env.model_override_conversation,
                model_override_building=env.model_override_building,
                use_default_ai_credentials=env.use_default_ai_credentials,
                conversation_ai_credential_id=env.conversation_ai_credential_id,
                building_ai_credential_id=env.building_ai_credential_id,
                agent_name=agent.name,
                owner_id=user.id,
                owner_email=user.email,
                owner_username=getattr(user, "username", None),
                owner_workspace_id=agent.user_workspace_id,
                current_image_tag=env.current_image_tag,
                expected_image_tag=expected_tag,
                template_hash_current=current_hash,
                template_hash_expected=expected_hash,
                is_stale=computed_is_stale,
                in_use=computed_in_use,
                active_sessions_count=sessions_count,
                last_build_at=env.last_build_at,
                sync_active=env.sync_active,
                model_health_warning=model_health_warning,
                bundle_id=agent.bundle_id if bundle is not None else None,
                is_publisher_install=agent.is_publisher_install,
                update_mode=agent.update_mode,
                installed_revision_number=(
                    installed_rev.revision_number if installed_rev else None
                ),
                installed_revision_version=(
                    installed_rev.version if installed_rev else None
                ),
                latest_revision_number=(
                    latest_rev.revision_number if latest_rev else None
                ),
                latest_revision_version=(
                    latest_rev.version if latest_rev else None
                ),
                update_available=computed_update_available,
                image_version=env.image_version,
                expected_image_version=expected_versions.image_version,
                opencode_version=env.opencode_version,
                expected_opencode_version=expected_versions.opencode,
                claude_code_version=env.claude_code_version,
                expected_claude_code_version=expected_versions.claude_code_cli,
                claude_agent_sdk_version=env.claude_agent_sdk_version,
                runtime_manifest_at=env.runtime_manifest_at,
                runtime_manifest_source=env.runtime_manifest_source,
                versions_current=_versions_current(
                    env.image_version,
                    env.opencode_version,
                    env.claude_code_version,
                    expected_versions,
                ),
            )
            enriched.append(row)

        # Post-query filters on computed fields
        if is_stale is not None:
            enriched = [r for r in enriched if r.is_stale == is_stale]
        if in_use is not None:
            enriched = [r for r in enriched if r.in_use == in_use]
        if update_available is not None:
            enriched = [
                r for r in enriched if r.update_available == update_available
            ]
        if image_version is not None:
            enriched = [r for r in enriched if _version_matches(r.image_version, image_version)]
        if opencode_version is not None:
            enriched = [
                r for r in enriched if _version_matches(r.opencode_version, opencode_version)
            ]
        if claude_code_version is not None:
            enriched = [
                r for r in enriched
                if _version_matches(r.claude_code_version, claude_code_version)
            ]
        if versions_current is not None:
            enriched = [r for r in enriched if r.versions_current == versions_current]

        total_count = len(enriched)
        stale_count = sum(1 for r in enriched if r.is_stale)
        in_use_count = sum(1 for r in enriched if r.in_use)
        outdated_count = sum(1 for r in enriched if not r.versions_current)

        # Paginate
        page = enriched[skip : skip + limit]

        # Build template summary from the full (unpaginated) enriched list
        templates = AdminEnvironmentService.list_templates(session)

        return AdminAgentEnvironmentsPublic(
            data=page,
            count=total_count,
            stale_count=stale_count,
            in_use_count=in_use_count,
            outdated_count=outdated_count,
            templates=templates,
            version_facets=AdminEnvironmentService.version_facets(session),
        )

    @staticmethod
    def version_facets(session: Session) -> AdminVersionFacetsPublic:
        """Distinct recorded versions over the whole fleet, before any filter.

        NULL is reported as ``"unknown"``; each list is newest first by semver
        with ``"unknown"`` last. Three small DISTINCT queries on indexed columns.
        """
        def _distinct(column) -> set[str | None]:
            return set(session.exec(select(column).distinct()).all())

        return AdminVersionFacetsPublic(
            image_versions=_sorted_facet(_distinct(AgentEnvironment.image_version)),
            opencode_versions=_sorted_facet(_distinct(AgentEnvironment.opencode_version)),
            claude_code_versions=_sorted_facet(_distinct(AgentEnvironment.claude_code_version)),
        )

    @staticmethod
    def list_templates(session: Session) -> list[AdminTemplateInfoPublic]:
        """
        Return a per-template summary (expected tag/hash, total envs, stale envs).

        Iterates template directories under settings.ENV_TEMPLATES_DIR, excluding
        app_core_base which is the shared core overlay directory.
        """
        templates_dir = Path(settings.ENV_TEMPLATES_DIR)
        result: list[AdminTemplateInfoPublic] = []

        if not templates_dir.exists():
            return result

        for entry in sorted(templates_dir.iterdir()):
            if not entry.is_dir():
                continue
            if entry.name == "app_core_base":
                continue
            # Only count real templates (must have a Dockerfile)
            if not (entry / "Dockerfile").exists():
                continue

            env_name = entry.name
            expected_tag = template_image_service.get_image_tag(env_name)
            expected_hash = template_image_service.compute_template_hash(env_name)
            expected_versions = template_image_service.expected_versions(env_name)

            # Count envs + stale envs for this template
            total_query = select(AgentEnvironment).where(AgentEnvironment.env_name == env_name)
            total_envs_list = list(session.exec(total_query).all())
            total = len(total_envs_list)
            stale = sum(
                1 for e in total_envs_list
                if e.current_image_tag != expected_tag or e.current_image_tag is None
            )
            outdated = sum(
                1 for e in total_envs_list
                if not _versions_current(
                    e.image_version, e.opencode_version, e.claude_code_version,
                    expected_versions,
                )
            )

            result.append(AdminTemplateInfoPublic(
                env_name=env_name,
                expected_image_tag=expected_tag,
                expected_hash=expected_hash,
                total_envs=total,
                stale_envs=stale,
                image_version=expected_versions.image_version,
                opencode_version=expected_versions.opencode,
                claude_code_version=expected_versions.claude_code_cli,
                claude_agent_sdk_version=expected_versions.claude_agent_sdk,
                outdated_envs=outdated,
            ))

        return result

    @staticmethod
    async def bulk_rebuild(
        session: Session,
        env_ids: list[uuid.UUID],
        actor: User,
    ) -> AdminBulkRebuildResponse:
        """
        Queue background rebuild tasks for the supplied environment IDs.

        Environments in transitional states are skipped (with reason). Rebuilds
        run concurrently but are throttled by a semaphore to avoid overwhelming
        the Docker daemon.

        Args:
            session: Database session (used for validation; tasks open their own sessions).
            env_ids: Ordered list of environment UUIDs to rebuild.
            actor: The superuser triggering the bulk rebuild (for audit logging).

        Returns:
            AdminBulkRebuildResponse with queued and skipped IDs.
        """
        queued: list[uuid.UUID] = []
        skipped: list[AdminBulkSkipped] = []
        audit_events: list[SecurityEvent] = []

        for env_id in env_ids:
            env = session.get(AgentEnvironment, env_id)
            if env is None:
                skipped.append(AdminBulkSkipped(environment_id=env_id, reason="not_found"))
                continue
            if env.status in _TRANSITIONAL_STATUSES:
                skipped.append(AdminBulkSkipped(environment_id=env_id, reason="status_not_allowed"))
                continue

            # Build the audit event row; we'll commit them all in one batch
            # below so a 50-env bulk rebuild doesn't issue 50 sequential commits.
            audit_events.append(
                SecurityEvent(
                    user_id=actor.id,
                    agent_id=env.agent_id,
                    environment_id=env_id,
                    event_type="admin.environment.rebuild",
                    severity="low",
                    details=json.dumps({
                        "bulk": True,
                        "initiator_user_id": str(actor.id),
                    }),
                )
            )
            queued.append(env_id)

        # Commit all audit events at once (defense-in-depth: a failure here must
        # not block the actual rebuild; we log and continue).
        if audit_events:
            try:
                session.add_all(audit_events)
                session.commit()
            except Exception as e:
                logger.warning(f"Failed to persist admin bulk-rebuild security events: {e}")
                session.rollback()

        # Schedule background tasks with concurrency semaphore. Every rebuild
        # of this request shares one audit batch_id.
        batch_id: uuid.UUID | None = None
        if queued:
            semaphore = asyncio.Semaphore(settings.ADMIN_BULK_REBUILD_CONCURRENCY)
            batch_id = uuid.uuid4()
            audit_fields = AdminEnvironmentService.admin_audit_fields(
                actor, TRIGGER_ADMIN_BULK_REBUILD, batch_id=batch_id
            )

            async def _rebuild_with_semaphore(eid: uuid.UUID) -> None:
                async with semaphore:
                    try:
                        await AdminEnvironmentService._rebuild_env_background(
                            eid, audit_fields
                        )
                    except Exception as e:
                        logger.error(f"Admin bulk rebuild failed for env {eid}: {e}")

            for env_id in queued:
                create_task_with_error_logging(
                    _rebuild_with_semaphore(env_id),
                    task_name=f"admin_bulk_rebuild_env_{env_id}",
                )

        return AdminBulkRebuildResponse(
            queued_environment_ids=queued, skipped=skipped, batch_id=batch_id
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _derive_in_use(env: AgentEnvironment, sessions_count: int) -> bool:
        """
        Derive whether an environment is currently in use given its row state
        and the pre-computed recent-session count.

        An environment is considered "in use" when any of:
        1. sync_active is True (CLI tunnel is connected)
        2. Status is one of the "in use" statuses (running, activating, etc.)
        3. There is at least one session with recent last_message_at activity
        """
        if env.sync_active:
            return True
        if env.status in _IN_USE_STATUSES:
            return True
        return sessions_count > 0

    @staticmethod
    def admin_audit_fields(
        actor: User, trigger: str = TRIGGER_ADMIN_REBUILD, batch_id: uuid.UUID | None = None
    ) -> dict:
        """Env audit context fields for an admin-console action by ``actor``."""
        return {
            "actor_type": ACTOR_ADMIN,
            "actor_user_id": actor.id,
            "actor_label": actor.email,
            "trigger": trigger,
            "batch_id": batch_id,
        }

    @staticmethod
    async def _rebuild_env_background(
        env_id: uuid.UUID, audit_fields: dict | None = None
    ) -> None:
        """
        Background coroutine to rebuild a single environment.

        Opens its own DB session so it is safe to run concurrently without
        conflicting with the request-scoped session that queued this task.
        ``audit_fields`` (``admin_audit_fields``) are set as the env audit
        context inside this coroutine.
        """
        with env_action_context(**(audit_fields or {})):
            with create_session() as bg_session:
                await EnvironmentService.rebuild_environment(
                    bg_session, env_id, on_busy="wait"
                )
