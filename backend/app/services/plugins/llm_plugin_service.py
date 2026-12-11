"""
LLM Plugin marketplace and agent plugin management service.

This service handles:
- Plugin marketplace CRUD operations
- Marketplace synchronization (parsing git repos for plugins)
- Plugin discovery for users
- Agent plugin installation/uninstallation
- Plugin sync to agent environments
"""

import json
import logging
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from collections.abc import Callable
from typing import TYPE_CHECKING

from fastapi import HTTPException
from sqlalchemy import false as sa_false, func, update as sa_update
from sqlmodel import Session, select

from app.core.config import settings
from app.models.agents.agent import Agent
from app.models.users.user import User
from app.models.plugins.llm_plugin import (
    LLMPluginEntryAccess,
    LLMPluginMarketplace,
    LLMPluginMarketplaceCreate,
    LLMPluginMarketplaceUpdate,
    LLMPluginMarketplacePublic,
    LLMPluginMarketplacePlugin,
    LLMPluginMarketplacePluginPublic,
    LLMPluginMarketplaceEntriesPublic,
    PluginComponents,
    PluginEntryCounts,
    AgentPluginLink,
    AgentPluginLinkCreate,
    AgentPluginLinkUpdate,
    AgentPluginLinkPublic,
    AgentPluginLinkWithUpdateInfo,
    MarketplaceStatus,
    PluginSkillSummary,
    PluginSource,
    PluginSourceType,
    EnvironmentSyncStatus,
    PluginInstallPreview,
    PluginInstallResult,
    PluginSyncResponse,
)
from app.models.credentials.oauth_app import OAuthAppRef
from app.models.skills.schemas import SkillCredentialProvisionPublic
from app.models.environments.environment import AgentEnvironment
from app.services.knowledge.git_operations import (
    clone_repository,
    get_current_commit_hash,
    create_ssh_key_file,
    GitOperationError,
)
from app.services.addons.directory_version import AddonsDirectoryVersion
from app.services.plugins.plugin_access_service import PluginAccessService
from app.services.plugins.plugin_credential_slots import (
    OAUTH2_APP_TYPE,
    credential_slots,
    merged_credential_slots,
    slots_to_specs,
)
from app.services.agents.skill_manifest import parse_skill_dir
from app.services.plugins.marketplace_skill_snapshots import (
    MarketplaceSkillSnapshots,
    StagedArchive,
    TooLarge,
)
from app.services.plugins.plugin_needs import clean_needs, confirmed_bindings
from app.services.plugins import plugin_mcp_service
from app.services.plugins.plugin_repositories import declares_repositories
from app.services.plugins.reserved_mcp_names import reserved_mcp_servers_of
from app.services.users.ssh_key_service import SSHKeyService

logger = logging.getLogger(__name__)

#: ``unsupported_reason`` code → the sentence a refused install answers with.
#: The row badge's copy belongs to the client (it renders the code); this map
#: exists because a 409 has to say something, and "unsupported" alone does not
#: tell the caller which of the five different problems they hit.
UNSUPPORTED_REASON_SENTENCES: dict[str, str] = {
    "npm_source": (
        "This entry is published to npm, which agent environments cannot "
        "install from."
    ),
    "app_connector_only": (
        "This entry only declares app connectors, which this platform does "
        "not run."
    ),
    "no_skill_md": (
        "This entry has no valid SKILL.md, so there is nothing to install."
    ),
    "unknown_source": (
        "This entry declares a source this platform cannot fetch from."
    ),
    "unsafe_path": (
        "This entry points outside its repository, so it cannot be fetched "
        "safely."
    ),
}

_UNSUPPORTED_FALLBACK = (
    "This marketplace entry cannot be installed by this platform."
)


#: A ``syncing`` marketplace whose sync started longer ago than this is a
#: killed run (see :meth:`LLMPluginService.repair_stale_status`).
MARKETPLACE_SYNC_STALE_AFTER = timedelta(minutes=15)
#: A never-synced ``pending`` marketplace older than this was never scheduled.
MARKETPLACE_NEVER_SYNCED_AFTER = timedelta(minutes=2)


def _as_utc(value: datetime | None) -> datetime | None:
    """Columns come back naive (UTC by convention); compare them aware."""
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


def run_marketplace_sync(marketplace_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """Background job: sync one marketplace in its own session.

    Scheduled by the create route. Never raises: a failed sync has already
    written ``status=error`` and its message onto the row.
    """
    from app.core import db as core_db  # module attribute: patchable in tests

    try:
        with core_db.create_session() as session:
            LLMPluginService.sync_marketplace(
                session=session, marketplace_id=marketplace_id, user_id=user_id
            )
    except Exception as e:
        logger.warning(f"Background sync of marketplace {marketplace_id} failed: {e}")


class MarketplaceFormatError(ValueError):
    """The repository cannot be read as the format the marketplace declares.

    A ``ValueError`` subclass so that :meth:`LLMPluginService.sync_marketplace`
    keeps recording it on the row exactly like any other parse failure, and a
    named one so the sync route can answer "this repository is unusable" (422)
    rather than the "no such marketplace" (404) its plain-``ValueError`` branch
    means.

    Raising is the whole point: a sync that cannot read the repository must
    leave the plugin rows alone. Answering with an empty catalog instead would
    send ``_upsert_plugins`` down its "remove plugins no longer in marketplace"
    pass and delete every row — and since a link now *survives* its plugin row
    (``ON DELETE SET NULL``), that turns one bad sync into a permanent orphan
    on every install of it.
    """

    #: Stable code the sync route answers with, so a client can branch without
    #: matching prose.
    code = "unsupported_marketplace_type"


class MarketplaceCatalogError(MarketplaceFormatError):
    """The format is known, but the repository's catalog cannot be read.

    A missing ``marketplace.json``, an unreadable one, a ``skills`` repository
    with no skill folders anywhere: the file (or the directory layout that
    stands in for it) is *expected* to be there, so its absence is corrupt
    state, not an empty catalog. An upstream rename, a branch where the file is
    briefly absent, a permissions accident — each is transient, and each would
    otherwise be recorded as a successful sync of zero plugins.
    """

    code = "marketplace_catalog_unreadable"


if TYPE_CHECKING:
    from app.services.credentials.credential_provisioner import ProvisionReport
    from app.services.skills.skill_credential_requirements import (
        ParsedCredentialSpec,
    )


@dataclass(frozen=True)
class AgentPluginInstall:
    """Outcome of :meth:`LLMPluginService.install_plugin_for_agent`."""

    link: AgentPluginLink
    #: What provisioning did for each credential slot the plugin declares.
    provisioning: "ProvisionReport"


@dataclass(frozen=True)
class AgentPluginUpgrade:
    """Outcome of :meth:`LLMPluginService.upgrade_agent_plugin`."""

    link: AgentPluginLink
    #: Credential shares, links or placeholders changed: environments need a
    #: credential sync before the plugin sync.
    credentials_changed: bool = False


@dataclass(frozen=True)
class PluginUninstallResult:
    """Outcome of :meth:`LLMPluginService.uninstall_plugin_link`."""

    deleted: bool
    #: A catalog skill's or marketplace plugin's credential slots were
    #: released (links removed, orphan placeholders deleted): environments
    #: need a credential sync.
    credentials_changed: bool = False


class LLMPluginService:
    """
    Service for managing LLM plugin marketplaces and agent plugins.

    Responsibilities:
    - Marketplace CRUD operations
    - Marketplace sync (parsing git repos)
    - Plugin discovery
    - Agent plugin management
    - Plugin sync to environments
    """

    # ==========================================================================
    # Marketplace Management
    # ==========================================================================

    @staticmethod
    def _generate_name_from_url(url: str) -> str:
        """Generate a temporary marketplace name from the git URL."""
        # Extract repo name from URL
        # Handle formats like:
        # - https://github.com/user/repo.git
        # - git@github.com:user/repo.git
        # - https://github.com/user/repo
        name = url.rstrip("/").rstrip(".git")
        if "/" in name:
            name = name.rsplit("/", 1)[-1]
        if ":" in name:
            name = name.rsplit(":", 1)[-1]
        return name or "marketplace"

    @staticmethod
    def create_marketplace(
        session: Session,
        data: LLMPluginMarketplaceCreate,
        user_id: uuid.UUID
    ) -> LLMPluginMarketplace:
        """
        Create a new plugin marketplace.

        Only the URL is required. Name, description, and owner info will be
        extracted from the repository's marketplace.json during sync.

        Args:
            session: Database session
            data: Marketplace creation data
            user_id: ID of the user creating the marketplace

        Returns:
            Created marketplace
        """
        # Generate temporary name from URL (will be updated during sync)
        temp_name = LLMPluginService._generate_name_from_url(data.url)

        marketplace = LLMPluginMarketplace(
            name=temp_name,
            description=None,
            owner_name=None,
            owner_email=None,
            url=data.url,
            git_branch=data.git_branch,
            ssh_key_id=data.ssh_key_id,
            public_discovery=data.public_discovery,
            type=data.type,
            access_mode=data.access_mode,
            user_id=user_id,
            # The route schedules the first sync (``run_marketplace_sync``)
            # right after this commit.
            status=MarketplaceStatus.syncing,
            status_message="Syncing repository...",
            sync_started_at=datetime.now(UTC),
        )
        session.add(marketplace)
        AddonsDirectoryVersion.bump(session)
        session.commit()
        session.refresh(marketplace)

        logger.info(f"Created marketplace '{marketplace.name}' (id={marketplace.id})")
        return marketplace

    @staticmethod
    def update_marketplace(
        session: Session,
        marketplace_id: uuid.UUID,
        data: LLMPluginMarketplaceUpdate,
        user_id: uuid.UUID
    ) -> LLMPluginMarketplace | None:
        """
        Update an existing marketplace.

        Args:
            session: Database session
            marketplace_id: ID of marketplace to update
            data: Update data
            user_id: ID of the user (for ownership verification)

        Returns:
            Updated marketplace or None if not found
        """
        marketplace = LLMPluginService.get_marketplace(session, marketplace_id, user_id)
        if not marketplace:
            return None

        update_data = data.model_dump(exclude_unset=True)
        for field, value in update_data.items():
            setattr(marketplace, field, value)

        marketplace.updated_at = datetime.now(UTC)
        session.add(marketplace)
        AddonsDirectoryVersion.bump(session)
        session.commit()
        session.refresh(marketplace)

        logger.info(f"Updated marketplace '{marketplace.name}' (id={marketplace.id})")
        return marketplace

    @staticmethod
    def delete_marketplace(
        session: Session,
        marketplace_id: uuid.UUID,
        user_id: uuid.UUID
    ) -> bool:
        """
        Delete a marketplace and all its plugins.

        Agents that installed one of those plugins keep their install rows:
        ``agent_plugin_link.plugin_id`` is ``ON DELETE SET NULL``, so the link
        is orphaned rather than deleted. An administrator removing a catalog
        must not silently uninstall a plugin from somebody else's agent — the
        owner sees the row flagged ``source_unavailable`` and decides.

        Args:
            session: Database session
            marketplace_id: ID of marketplace to delete
            user_id: ID of the user (for ownership verification)

        Returns:
            True if deleted, False if not found
        """
        marketplace = LLMPluginService.get_marketplace(session, marketplace_id, user_id)
        if not marketplace:
            return False

        session.delete(marketplace)
        AddonsDirectoryVersion.bump(session)
        session.commit()

        # The sync clone is throwaway, but skills-format entries keep
        # content-addressed archive snapshots under SKILL_STORAGE_DIR. One
        # rmtree after the commit also catches dirs left by crashed syncs.
        MarketplaceSkillSnapshots.remove_marketplace(marketplace_id)

        logger.info(f"Deleted marketplace '{marketplace.name}' (id={marketplace_id})")
        return True

    @staticmethod
    def get_marketplace(
        session: Session,
        marketplace_id: uuid.UUID,
        user_id: uuid.UUID | None = None
    ) -> LLMPluginMarketplace | None:
        """
        Get a marketplace by ID.

        Args:
            session: Database session
            marketplace_id: ID of marketplace
            user_id: If provided, verify ownership

        Returns:
            Marketplace or None if not found
        """
        statement = select(LLMPluginMarketplace).where(
            LLMPluginMarketplace.id == marketplace_id
        )
        if user_id:
            statement = statement.where(LLMPluginMarketplace.user_id == user_id)

        return session.exec(statement).first()

    @staticmethod
    def get_marketplace_with_access_check(
        session: Session,
        marketplace_id: uuid.UUID,
        user: User,
        *,
        require_write: bool = False,
    ) -> LLMPluginMarketplace:
        """Get a marketplace, enforcing access, or raise the right HTTPException.

        Two access levels:
          - read (``require_write=False``): owner OR public OR superuser.
          - write (``require_write=True``): owner OR superuser only (NOT public).

        Raises:
            HTTPException(404): marketplace not found.
            HTTPException(403): caller lacks the required access.
        """
        marketplace = session.get(LLMPluginMarketplace, marketplace_id)
        if not marketplace:
            raise HTTPException(status_code=404, detail="Marketplace not found")

        is_owner = marketplace.user_id == user.id
        if is_owner or user.is_superuser:
            return marketplace
        if not require_write and marketplace.public_discovery:
            return marketplace
        raise HTTPException(status_code=403, detail="Not enough permissions")

    @staticmethod
    def verify_agent_access(
        session: Session,
        agent_id: uuid.UUID,
        user: User,
    ) -> Agent:
        """Verify an agent exists and the caller may access it, or raise.

        Owner OR superuser. A caller who is neither gets the same 404 as a
        caller naming an id that does not exist: agent ids are guessable and
        every verb behind this helper is a write, so a 403 here would confirm
        that somebody else's agent exists. This is
        :meth:`AgentService.assert_can_build`'s no-existence-leak rule, which
        these routes reach only after this check, applied at the check itself.

        Raises:
            HTTPException(404): agent not found, or not the caller's.
        """
        agent = session.get(Agent, agent_id)
        if not agent or (agent.owner_id != user.id and not user.is_superuser):
            raise HTTPException(status_code=404, detail="Agent not found")
        return agent

    @staticmethod
    def list_marketplaces(
        session: Session,
        user_id: uuid.UUID,
        include_public: bool = True
    ) -> list[LLMPluginMarketplace]:
        """
        List marketplaces accessible to a user.

        Args:
            session: Database session
            user_id: User ID
            include_public: Include public marketplaces from other users

        Returns:
            List of marketplaces
        """
        if include_public:
            statement = select(LLMPluginMarketplace).where(
                LLMPluginService._discoverable_clause(user_id)
            )
        else:
            statement = select(LLMPluginMarketplace).where(
                LLMPluginMarketplace.user_id == user_id
            )

        return list(session.exec(statement).all())

    @staticmethod
    def get_marketplace_public(
        session: Session,
        marketplace: LLMPluginMarketplace,
        *,
        is_superuser: bool = False,
    ) -> LLMPluginMarketplacePublic:
        """
        Convert marketplace to public schema with plugin count.

        ``plugin_count`` is every entry for a superuser, and only the entries
        users can see under the access mode for anyone else, so an allowlist
        marketplace never reveals how many entries wait for approval.
        """
        if is_superuser:
            plugin_count = session.exec(
                select(func.count())
                .select_from(LLMPluginMarketplacePlugin)
                .where(LLMPluginMarketplacePlugin.marketplace_id == marketplace.id)
            ).one()
        else:
            plugin_count = PluginAccessService.visible_count(
                session, marketplace, marketplace.access_mode
            )

        return LLMPluginMarketplacePublic(
            id=marketplace.id,
            name=marketplace.name,
            description=marketplace.description,
            owner_name=marketplace.owner_name,
            owner_email=marketplace.owner_email,
            url=marketplace.url,
            git_branch=marketplace.git_branch,
            ssh_key_id=marketplace.ssh_key_id,
            public_discovery=marketplace.public_discovery,
            type=marketplace.type,
            status=marketplace.status,
            status_message=marketplace.status_message,
            last_sync_at=marketplace.last_sync_at,
            sync_commit_hash=marketplace.sync_commit_hash,
            sync_started_at=marketplace.sync_started_at,
            user_id=marketplace.user_id,
            access_mode=marketplace.access_mode,
            created_at=marketplace.created_at,
            updated_at=marketplace.updated_at,
            plugin_count=plugin_count,
        )

    # ==========================================================================
    # Marketplace Parsing/Sync
    # ==========================================================================

    @staticmethod
    def sync_marketplace(
        session: Session,
        marketplace_id: uuid.UUID,
        user_id: uuid.UUID
    ) -> LLMPluginMarketplace:
        """
        Sync a marketplace by cloning/pulling and parsing its plugins.

        Args:
            session: Database session
            marketplace_id: ID of marketplace to sync
            user_id: User ID (for SSH key access)

        Returns:
            Updated marketplace

        Raises:
            ValueError: If marketplace not found
            GitOperationError: If git operations fail
        """
        marketplace = LLMPluginService.get_marketplace(session, marketplace_id, user_id)
        if not marketplace:
            raise ValueError(f"Marketplace {marketplace_id} not found")

        logger.info(f"Starting sync for marketplace '{marketplace.name}'")

        # Allowed from every status. ``sync_started_at`` lets
        # ``repair_stale_status`` tell a killed run from a running one.
        marketplace.status = MarketplaceStatus.syncing
        marketplace.status_message = "Syncing repository..."
        marketplace.sync_started_at = datetime.now(UTC)
        session.add(marketplace)
        session.commit()

        try:
            # Get SSH key if configured
            ssh_key_path = None
            ssh_key_context = None

            if marketplace.ssh_key_id:
                key_data = SSHKeyService.get_decrypted_private_key(
                    session, marketplace.ssh_key_id, user_id
                )
                if not key_data:
                    raise GitOperationError(
                        "The SSH key set on this marketplace no longer exists "
                        "or belongs to another user. Pick another key."
                    )
                private_key, passphrase = key_data
                ssh_key_context = create_ssh_key_file(private_key, passphrase)
                ssh_key_path = ssh_key_context.__enter__()

            # Clone to a throwaway temp dir, parse, then discard — no persistent
            # marketplace cache. Git coordinates land in Postgres; the container
            # re-fetches plugin files at install time from those coordinates.
            temp_dir = tempfile.mkdtemp(prefix="cinna_marketplace_")
            staging_dir: Path | None = None
            try:
                # Clone repository (fresh each sync)
                repo = LLMPluginService._clone_marketplace(
                    marketplace, temp_dir, ssh_key_path
                )

                # Get current commit hash
                commit_hash = get_current_commit_hash(repo)

                # Parse marketplace based on type
                parser = LLMPluginService._get_parser_for_type(marketplace.type)
                parse_result = parser(temp_dir)

                # Extract metadata and plugins from parse result
                metadata = parse_result.get("metadata", {})
                plugins_data = parse_result.get("plugins", [])

                # Update marketplace metadata from repository if available
                previous_name = marketplace.name
                if metadata.get("name"):
                    marketplace.name = metadata["name"]
                if metadata.get("description"):
                    marketplace.description = metadata["description"]
                if metadata.get("owner_name"):
                    marketplace.owner_name = metadata["owner_name"]
                if metadata.get("owner_email"):
                    marketplace.owner_email = metadata["owner_email"]

                # Skills-format entries are archived while the clone still
                # exists; the archives are promoted to their final paths just
                # before the upsert commits (see ``before_commit``).
                staged: dict[str, StagedArchive] = {}
                if marketplace.type == "skills":
                    staging_dir = MarketplaceSkillSnapshots.new_staging_dir(
                        marketplace.id
                    )
                    staged = LLMPluginService._stage_skill_snapshots(
                        temp_dir, plugins_data, staging_dir
                    )

                # Plugin formats: local entries are snapshotted now, from the
                # clone; external ones are queued for the snapshot worker.
                plugin_format = marketplace.type in ("claude", "codex")
                old_digests: dict[str, str | None] = {}
                if plugin_format:
                    from app.services.plugins.plugin_snapshot_worker import (
                        PluginSnapshotPlanner,
                    )

                    existing_rows = {
                        row.name: row
                        for row in session.exec(
                            select(LLMPluginMarketplacePlugin).where(
                                LLMPluginMarketplacePlugin.marketplace_id
                                == marketplace.id
                            )
                        ).all()
                    }
                    old_digests = {
                        name: row.archive_sha256
                        for name, row in existing_rows.items()
                    }
                    staging_dir = MarketplaceSkillSnapshots.new_staging_dir(
                        marketplace.id
                    )
                    staged = PluginSnapshotPlanner.plan(
                        clone_dir=temp_dir,
                        fmt=marketplace.type,
                        plugins_data=plugins_data,
                        existing_rows=existing_rows,
                        staging_dir=staging_dir,
                        commit_hash=commit_hash,
                    )

                kept_rows: dict[str, LLMPluginMarketplacePlugin] = {}

                def _promote_staged(
                    rows_by_name: dict[str, LLMPluginMarketplacePlugin],
                ) -> None:
                    kept_rows.update(rows_by_name)
                    for name, archive in staged.items():
                        MarketplaceSkillSnapshots.promote(
                            archive, marketplace.id, rows_by_name[name].id
                        )

                # Upsert plugins
                deleted_plugin_ids = LLMPluginService._upsert_plugins(
                    session=session,
                    marketplace=marketplace,
                    plugins_data=plugins_data,
                    commit_hash=commit_hash,
                    before_commit=_promote_staged
                    if (staged or plugin_format)
                    else None,
                )

                # Plugin entries keep the digests the row holds or an
                # install pins: drop the files the
                # committed rows no longer name. Under the row lock, against
                # the digest the row holds *now* (a worker may have moved it
                # since). Best effort, never raises.
                if plugin_format:
                    from contextlib import nullcontext

                    from app.services.plugins.plugin_snapshot_worker import (
                        prune_to_current,
                    )

                    for entry in plugins_data:
                        if "archive_sha256" not in entry:
                            continue
                        name = entry["name"]
                        old = old_digests.get(name)
                        row = kept_rows.get(name)
                        if row is not None and old and old != entry["archive_sha256"]:
                            prune_to_current(lambda: nullcontext(session), row.id)

                # A removed entry's row is gone for good (a returning entry
                # gets a new id), so nobody can reach its snapshots again.
                # Best effort: never fails a sync whose rows are committed.
                for deleted_id in deleted_plugin_ids:
                    try:
                        MarketplaceSkillSnapshots.remove_entry(
                            marketplace.id, deleted_id
                        )
                    except Exception as e:
                        logger.exception(
                            f"Could not remove snapshots of deleted plugin "
                            f"{deleted_id}: {e}"
                        )

                # The marketplace name is half of every install's directory
                # identity, so a rename upstream moves the directory — and the
                # frozen copy on each install has to move with it. Guarded like
                # the re-attach: a bookkeeping repair never fails a sync whose
                # plugin rows are already committed.
                try:
                    LLMPluginService._rename_link_snapshots(
                        session, marketplace, previous_name
                    )
                except Exception as e:
                    session.rollback()
                    logger.exception(
                        f"Could not move install snapshots from "
                        f"'{previous_name}' to '{marketplace.name}': {e}"
                    )

                # Update marketplace status
                marketplace.status = MarketplaceStatus.connected
                marketplace.status_message = f"Synced {len(plugins_data)} plugins"
                marketplace.last_sync_at = datetime.now(UTC)
                marketplace.sync_commit_hash = commit_hash
                session.add(marketplace)
                AddonsDirectoryVersion.bump(session)
                session.commit()

                logger.info(f"Successfully synced marketplace '{marketplace.name}' - {len(plugins_data)} plugins")

                if plugin_format:
                    # External entries are fetched off this request (inline
                    # under TESTING). Never fails a committed sync.
                    try:
                        from app.services.plugins.plugin_snapshot_worker import (
                            PluginSnapshotWorker,
                        )

                        PluginSnapshotWorker.kick(session)
                    except Exception as e:
                        logger.exception(f"Could not start plugin snapshots: {e}")

            finally:
                # Discard the throwaway clone, and any staged archive that was
                # not promoted (a failed sync, or an entry the upsert dropped).
                shutil.rmtree(temp_dir, ignore_errors=True)
                if staging_dir is not None:
                    shutil.rmtree(staging_dir, ignore_errors=True)
                    # Leave ``<mid>/`` holding plugin dirs only. Fails (and is
                    # ignored) while a concurrent sync is still staging.
                    try:
                        staging_dir.parent.rmdir()
                    except OSError:
                        pass
                # Clean up SSH key file
                if ssh_key_context:
                    ssh_key_context.__exit__(None, None, None)

        except GitOperationError as e:
            logger.error(f"Git error syncing marketplace '{marketplace.name}': {e}")
            marketplace.status = MarketplaceStatus.error
            marketplace.status_message = str(e)
            session.add(marketplace)
            session.commit()
            raise

        except Exception as e:
            logger.error(f"Error syncing marketplace '{marketplace.name}': {e}")
            marketplace.status = MarketplaceStatus.error
            marketplace.status_message = f"Sync failed: {str(e)}"
            session.add(marketplace)
            session.commit()
            raise

        session.refresh(marketplace)
        return marketplace

    @staticmethod
    def _clone_marketplace(
        marketplace: LLMPluginMarketplace,
        temp_dir: str,
        ssh_key_path: str | None,
    ):
        """Clone the marketplace's branch; a missing branch is named in the error."""
        try:
            return clone_repository(
                marketplace.url,
                temp_dir,
                marketplace.git_branch,
                ssh_key_path,
            )
        except GitOperationError as e:
            detail = str(e)
            if "Remote branch" in detail or "not found in upstream" in detail:
                raise GitOperationError(
                    f"Branch '{marketplace.git_branch}' does not exist in "
                    f"{marketplace.url}. Use Check connection to pick the "
                    f"right branch."
                ) from e
            raise

    @staticmethod
    def repair_stale_status(
        session: Session, marketplace: LLMPluginMarketplace
    ) -> bool:
        """Turn a status no live sync will ever finish into ``error``.

        * ``syncing`` that started more than :data:`MARKETPLACE_SYNC_STALE_AFTER`
          ago: the run was killed (server restart, crashed worker).
        * ``pending`` that never synced and is older than
          :data:`MARKETPLACE_NEVER_SYNCED_AFTER`: nobody ever started a sync
          (rows created before create-time sync existed).

        Commits only when it changed the row. Returns whether it did.
        """
        now = datetime.now(UTC)
        status = marketplace.status
        message: str | None = None
        started = _as_utc(marketplace.sync_started_at)
        cutoff = now - MARKETPLACE_SYNC_STALE_AFTER
        condition = None
        if status == MarketplaceStatus.syncing:
            if started is None or now - started > MARKETPLACE_SYNC_STALE_AFTER:
                since = started.isoformat() if started else "an unknown time"
                message = (
                    f"The last sync started at {since} did not finish (the "
                    f"server may have restarted). Sync again."
                )
                condition = (
                    LLMPluginMarketplace.sync_started_at.is_(None)
                    | (LLMPluginMarketplace.sync_started_at < cutoff)
                )
        elif (
            status == MarketplaceStatus.pending
            and marketplace.last_sync_at is None
            and started is None
            and now - _as_utc(marketplace.created_at) > MARKETPLACE_NEVER_SYNCED_AFTER
        ):
            message = "This marketplace was never synced. Press Sync."
            condition = (
                LLMPluginMarketplace.last_sync_at.is_(None)
                & LLMPluginMarketplace.sync_started_at.is_(None)
            )
        if message is None or condition is None:
            return False

        # Conditional write: a sync that started (or finished) in another
        # session since this row was read must not be clobbered.
        result = session.execute(
            sa_update(LLMPluginMarketplace)
            .where(
                LLMPluginMarketplace.id == marketplace.id,
                LLMPluginMarketplace.status == status,
                condition,
            )
            .values(status=MarketplaceStatus.error, status_message=message)
            .execution_options(synchronize_session=False)
        )
        session.commit()
        session.refresh(marketplace)
        if result.rowcount != 1:
            return False
        logger.info(
            f"Marked marketplace '{marketplace.name}' (id={marketplace.id}) "
            f"as error: was {status}"
        )
        return True

    @staticmethod
    def _stage_skill_snapshots(
        clone_dir: str, plugins_data: list[dict], staging_dir: Path
    ) -> dict[str, StagedArchive]:
        """Archive every supported skill entry into ``staging_dir``.

        Sets ``skill_archive_sha256`` / ``skill_archive_size`` on each entry
        dict (None for unsupported ones) and returns the staged archives by
        entry name. A tree over the 16 MB cap turns the entry unsupported with
        ``too_large``; its ``config.skill`` block stays so the admin sees it.
        """
        clone_root = Path(clone_dir).resolve()
        staged: dict[str, StagedArchive] = {}
        for plugin in plugins_data:
            plugin["skill_archive_sha256"] = None
            plugin["skill_archive_size"] = None
            if not plugin.get("supported", True):
                LLMPluginService._set_skill_snapshot_fields(plugin)
                continue
            skill_dir = Path(clone_dir) / plugin["source_path"]
            # Defence in depth: the parser already skips symlinked children
            # and a symlinked ``skills/``.
            if (
                skill_dir.is_symlink()
                or not skill_dir.is_dir()
                or not skill_dir.resolve().is_relative_to(clone_root)
            ):
                LLMPluginService._mark_unsupported(plugin, "unsafe_path")
                LLMPluginService._set_skill_snapshot_fields(plugin)
                continue
            result = MarketplaceSkillSnapshots.stage(
                staging_dir, skill_dir, plugin["name"]
            )
            if isinstance(result, TooLarge):
                LLMPluginService._mark_unsupported(plugin, "too_large")
                LLMPluginService._set_skill_snapshot_fields(plugin)
                continue
            plugin["skill_archive_sha256"] = result.sha256
            plugin["skill_archive_size"] = result.size
            LLMPluginService._set_skill_snapshot_fields(plugin)
            staged[plugin["name"]] = result
        return staged

    @staticmethod
    def _set_skill_snapshot_fields(plugin: dict) -> None:
        """The format-independent snapshot columns of a skills-format entry.

        Mirrors ``skill_archive_*`` (whose history and route stay as they
        are): ``ready`` with the archive, else ``failed`` with the entry's
        ``unsupported_reason``; components are the one skill.
        """
        sha = plugin.get("skill_archive_sha256")
        skill = (plugin.get("config") or {}).get("skill") or {}
        has_scripts = bool(skill.get("has_scripts"))
        skill_name = skill.get("name") or plugin["name"]
        plugin.update(
            archive_sha256=sha,
            archive_size=plugin.get("skill_archive_size"),
            snapshot_status="ready" if sha else "failed",
            snapshot_reason=None if sha else plugin.get("unsupported_reason"),
            snapshot_source_key=f"local:{plugin.get('source_path') or ''}",
            snapshot_at=datetime.now(UTC).replace(tzinfo=None),
            components={
                "skills": [
                    {
                        "name": skill_name,
                        "has_scripts": has_scripts,
                        "has_dashboards": bool(skill.get("has_dashboards")),
                    }
                ],
                "commands": [],
                "agents": [],
                "hooks": None,
                "mcp_servers": [],
                "lsp_servers": [],
                "credentials": credential_slots(
                    skill.get("credentials") or [], f"skill:{skill_name}"
                ),
                "repositories": [],
                "mcp": [],
                "has_cinna_manifest": False,
                "warnings": [],
            },
            runs_code=has_scripts,
        )

    @staticmethod
    def _get_parser_for_type(marketplace_type: str):
        """The parser for ``marketplace_type``, or raise.

        No fall-back. A marketplace whose ``type`` this platform does not know
        is a repository nobody has read: parsing it as Claude would either
        report zero plugins (looking like an empty catalog) or, worse, parse a
        file that happens to be there and present entries the container cannot
        install. ``sync_marketplace`` turns the raise into
        ``status=error`` with this message, which is the honest answer.

        Create and update validate ``type`` against
        :data:`~app.models.plugins.llm_plugin.MarketplaceType`, so the only way
        to reach this is a row written before that validation existed.
        """
        parsers = {
            "claude": LLMPluginService._parse_claude_marketplace,
            "codex": LLMPluginService._parse_codex_marketplace,
            "skills": LLMPluginService._parse_skills_marketplace,
        }
        parser = parsers.get(marketplace_type)
        if parser is None:
            raise MarketplaceFormatError(
                f"unsupported marketplace type: {marketplace_type!r}"
            )
        return parser

    @staticmethod
    def _safe_entry_path(raw: str, *, entry_name: str) -> str | None:
        """Normalise a repo-relative path from a marketplace entry.

        Returns the normalised path, or ``None`` when it escapes the
        repository — an absolute path, or one containing ``..``. This mirrors
        the container's own ``Unsafe plugin subdir`` guard one layer earlier,
        so a bad entry is caught while an administrator is looking at the sync
        rather than at every install of it, on somebody else's agent, with no
        way to fix it.

        The refusal is per **entry**, not per marketplace: an unsafe path is
        listed like any other entry this platform cannot install
        (``unsafe_path``), because an upstream author must not be able to take
        an admin's other twenty entries down with one bad line.
        """
        candidate = (raw or "").strip()
        if not candidate:
            return ""
        if candidate.startswith("/") or ".." in Path(candidate).parts:
            logger.warning(
                f"Unsafe plugin path in marketplace entry {entry_name!r}: "
                f"{candidate!r}"
            )
            return None
        # Only the leading "./" is dropped — never a leading dot, which is a
        # legitimate first character of a directory name.
        return candidate[2:] if candidate.startswith("./") else candidate

    @staticmethod
    def _read_catalog_file(path: str, label: str) -> dict:
        """The catalog JSON at ``path``, or raise :class:`MarketplaceCatalogError`.

        Absent, unreadable, malformed and "not an object" are one answer: this
        repository has no catalog we can read *right now*. None of them is an
        empty catalog, and the difference is not cosmetic — an empty catalog is
        a valid parse result that deletes every plugin row of the marketplace,
        which orphans every install of them permanently. A repository whose
        entry list is genuinely empty says so with ``"plugins": []``, and that
        still parses.
        """
        if not os.path.exists(path):
            logger.error(f"No {label} found at {path}")
            raise MarketplaceCatalogError(
                f"{label} is missing from this repository — nothing was read, "
                f"so no plugin was changed."
            )
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            # UnicodeDecodeError is a ValueError but *not* a JSONDecodeError,
            # so letting it past here would reach the sync route's plain
            # ``except ValueError`` branch and answer 404 "no such
            # marketplace" for a repository that is plainly there.
            logger.error(f"Invalid JSON in {label}: {e}")
            raise MarketplaceCatalogError(f"Invalid {label}: {e}")
        except OSError as e:
            logger.error(f"Unreadable {label} at {path}: {e}")
            raise MarketplaceCatalogError(f"Could not read {label}: {e}")
        if not isinstance(data, dict):
            raise MarketplaceCatalogError(
                f"{label} does not hold a JSON object."
            )
        return data

    @staticmethod
    def _mark_unsupported(plugin: dict, reason: str) -> dict:
        """Flag a parsed entry as one this platform cannot install."""
        plugin["supported"] = False
        plugin["unsupported_reason"] = reason
        return plugin

    @staticmethod
    def _parse_claude_marketplace(repo_path: str) -> dict:
        """
        Parse a Claude-format marketplace repository.

        Expected structure:
        .claude-plugin/marketplace.json at repo root

        Supports two source types:
        1. Local sources: "source": "./plugins/plugin-name" (relative path in marketplace repo)
        2. URL sources: "source": {"source": "url", "url": "https://github.com/..."} (external repo)

        Returns:
            Dictionary containing:
            - metadata: marketplace name, description, owner info
            - plugins: list of plugin data dictionaries
        """
        marketplace_file = os.path.join(repo_path, ".claude-plugin", "marketplace.json")
        marketplace_data = LLMPluginService._read_catalog_file(
            marketplace_file, ".claude-plugin/marketplace.json"
        )

        # Extract marketplace metadata. The Claude Code marketplace schema
        # names the maintainer under ``owner`` (the official marketplace does);
        # ``author`` is the older spelling this parser grew up on, and a bare
        # string under either is a name.
        owner = marketplace_data.get("owner")
        if not isinstance(owner, (dict, str)) or not owner:
            owner = marketplace_data.get("author")
        if isinstance(owner, dict):
            owner_name, owner_email = owner.get("name"), owner.get("email")
        elif isinstance(owner, str):
            owner_name, owner_email = owner, None
        else:
            owner_name, owner_email = None, None
        metadata = {
            "name": marketplace_data.get("name"),
            "description": marketplace_data.get("description"),
            "owner_name": owner_name,
            "owner_email": owner_email,
        }

        # Parse plugins
        plugins = marketplace_data.get("plugins", [])
        parsed_plugins = []

        for plugin in plugins:
            # Handle source field - can be a string (local path) or an object (URL-based)
            source = plugin.get("source", "")
            source_type = PluginSourceType.local
            source_path = ""
            source_url = None
            source_branch = "main"

            if isinstance(source, dict):
                # URL-based source: {"source": "url", "url": "https://github.com/..."}
                if source.get("source") == "url" and source.get("url"):
                    source_type = PluginSourceType.url
                    source_url = source.get("url")
                    source_branch = source.get("branch", "main")
                    # For URL sources, source_path is empty (files come from external repo)
                    source_path = ""
                else:
                    # Local source as object: {"path": "./plugins/..."}
                    source_path = source.get("path", "")
            else:
                # Local source as string: "./plugins/plugin-name"
                source_path = source

            # Extract author info - handle both string and object formats
            author = plugin.get("author", {})
            if isinstance(author, dict):
                author_name = author.get("name", "")
                author_email = author.get("email", "")
            else:
                author_name = str(author) if author else ""
                author_email = ""

            name = plugin.get("name", "")
            parsed_plugin = {
                "name": name,
                "description": plugin.get("description", ""),
                "version": plugin.get("version", ""),
                "author_name": author_name,
                "author_email": author_email,
                "category": plugin.get("category", ""),
                "homepage": plugin.get("homepage", ""),
                "source_path": source_path,
                "source_type": source_type,
                "source_url": source_url,
                "source_branch": source_branch,
                "config": plugin,  # Store full config for reference
            }
            # The declared path becomes the container's clone subdir, so it is
            # checked here like every other format's. An entry that escapes the
            # repository is listed with its reason and refused at install,
            # rather than being handed to the container to fail on at every
            # sync of every agent that has it.
            safe_path = LLMPluginService._safe_entry_path(
                source_path, entry_name=name
            )
            if safe_path is None:
                LLMPluginService._mark_unsupported(parsed_plugin, "unsafe_path")
                parsed_plugin["source_path"] = ""
            elif source_type == PluginSourceType.local and not safe_path:
                # A local entry that names no path would resolve to the whole
                # marketplace repository. Saying so here is what keeps the row
                # honest: the manifest skips an entry it cannot fetch, and a
                # skip nobody was told about is an install that quietly stops
                # working. (An entry whose root really is the plugin writes
                # ``"."``, which survives the check above.)
                LLMPluginService._mark_unsupported(parsed_plugin, "unknown_source")
            else:
                parsed_plugin["source_path"] = safe_path
            if parsed_plugin["name"]:
                parsed_plugins.append(parsed_plugin)

        return {"metadata": metadata, "plugins": parsed_plugins}

    # -- Codex format ------------------------------------------------------

    @staticmethod
    def _parse_codex_marketplace(repo_path: str) -> dict:
        """Parse a Codex-format marketplace repository.

        Expected structure::

            .agents/plugins/marketplace.json     # the catalog
            <plugin>/.codex-plugin/plugin.json   # per-plugin manifest (local)
            <plugin>/skills/<name>/SKILL.md      # the skills it ships

        Four source kinds appear in the wild; three of them map onto the two
        source types this platform already fetches:

        * ``local`` — a subdirectory of the marketplace repo;
        * ``url`` — an external repo whose root *is* the plugin;
        * ``git-subdir`` — an external repo with the plugin in a subdirectory,
          which is the same ``url`` source type carrying a ``source_path``
          (:meth:`_resolve_plugin_git_coords` turns that into the clone's
          ``subdir``);
        * ``npm`` — recorded as an entry, marked unsupported: the container
          installs from git and archives, never from a package registry.

        Anything else is listed too, as ``unknown_source``. An entry the
        platform cannot install is never dropped: an administrator whose
        repository is half-usable needs to see which half and why, and a
        silently shorter list says neither.

        Nothing here executes repository content — two JSON files are read and
        a directory is listed. ``policy`` is stored verbatim and never
        evaluated.
        """
        marketplace_file = os.path.join(
            repo_path, ".agents", "plugins", "marketplace.json"
        )
        marketplace_data = LLMPluginService._read_catalog_file(
            marketplace_file, ".agents/plugins/marketplace.json"
        )

        interface = marketplace_data.get("interface")
        interface = interface if isinstance(interface, dict) else {}
        author = marketplace_data.get("author")
        author = author if isinstance(author, dict) else {}
        metadata = {
            "name": marketplace_data.get("name") or interface.get("displayName"),
            "description": (
                marketplace_data.get("description") or interface.get("description")
            ),
            "owner_name": author.get("name"),
            "owner_email": author.get("email"),
        }

        parsed_plugins: list[dict] = []
        for entry in marketplace_data.get("plugins", []) or []:
            if not isinstance(entry, dict):
                continue
            name = (entry.get("name") or "").strip()
            if not name:
                continue
            parsed_plugins.append(
                LLMPluginService._parse_codex_entry(repo_path, entry, name)
            )

        return {"metadata": metadata, "plugins": parsed_plugins}

    @staticmethod
    def _parse_codex_entry(repo_path: str, entry: dict, name: str) -> dict:
        """One ``.agents/plugins/marketplace.json`` entry as plugin data."""
        source = entry.get("source")
        source = source if isinstance(source, dict) else {}
        kind = (source.get("source") or "").strip()

        plugin: dict = {
            "name": name,
            "description": entry.get("description") or "",
            "version": entry.get("version") or "",
            "author_name": "",
            "author_email": "",
            "category": entry.get("category") or "",
            "homepage": entry.get("homepage") or "",
            "source_path": "",
            "source_type": PluginSourceType.local,
            "source_url": None,
            "source_branch": "main",
            "source_commit_hash": None,
            # The entry verbatim — ``policy`` and everything else the catalog
            # author wrote. Stored, never evaluated.
            "config": dict(entry),
            "supported": True,
            "unsupported_reason": None,
        }

        if kind == "local":
            path = LLMPluginService._safe_entry_path(
                source.get("path") or "", entry_name=name
            )
            if path is None:
                return LLMPluginService._mark_unsupported(plugin, "unsafe_path")
            if not path:
                # No path at all: the entry would resolve to the marketplace
                # repository itself. Installing a whole catalog as one plugin
                # is never what the author meant.
                return LLMPluginService._mark_unsupported(plugin, "unknown_source")
            plugin["source_path"] = path
            LLMPluginService._apply_codex_plugin_manifest(repo_path, plugin)
        elif kind in ("url", "git-subdir"):
            url = source.get("url")
            if not url:
                return LLMPluginService._mark_unsupported(plugin, "unknown_source")
            plugin["source_type"] = PluginSourceType.url
            plugin["source_url"] = url
            plugin["source_branch"] = source.get("ref") or "main"
            plugin["source_commit_hash"] = source.get("sha")
            if kind == "git-subdir":
                # The plugin lives in a subdirectory of the external repo; the
                # coordinate builder passes it to the container as the clone's
                # ``subdir``.
                path = LLMPluginService._safe_entry_path(
                    source.get("path") or "", entry_name=name
                )
                if path is None:
                    return LLMPluginService._mark_unsupported(
                        plugin, "unsafe_path"
                    )
                plugin["source_path"] = path
        elif kind == "npm":
            return LLMPluginService._mark_unsupported(plugin, "npm_source")
        else:
            return LLMPluginService._mark_unsupported(plugin, "unknown_source")

        return plugin

    @staticmethod
    def _apply_codex_plugin_manifest(repo_path: str, plugin: dict) -> None:
        """Fill a local Codex entry from its ``.codex-plugin/plugin.json``.

        The catalog entry names the plugin; the plugin's own manifest describes
        it. Mutates ``plugin`` in place, and is a no-op when the manifest is
        absent or unreadable — a plugin without one is still installable, it is
        just thinner in the list.

        Two verdicts come from the manifest:

        * a manifest declaring only ``apps`` is an app connector, not an agent
          plugin — this platform does not register those, so the entry is
          listed as ``app_connector_only`` rather than offered and then failing
          in the container;
        * the skill folders the plugin ships are listed into ``config["skills"]``
          at sync time, because the repository is a throwaway clone and nobody
          can look again later. That key is *derived*, and it replaces whatever
          the catalog author wrote under the same name. It is written only for
          ``local`` entries — a ``url`` / ``git-subdir`` plugin lives in a repo
          this sync never clones, so its absence means "not known", never
          "ships no skills".
        """
        repo_root = Path(repo_path).resolve()
        plugin_dir = repo_root / plugin["source_path"]
        # The declared path is already free of ``..``; a *symlink* inside the
        # clone could still point out of it, and the two files read below would
        # then surface content from outside the repository in the admin's list.
        try:
            if not plugin_dir.resolve().is_relative_to(repo_root):
                logger.warning(
                    f"Plugin directory for '{plugin['name']}' escapes the "
                    f"marketplace clone; not reading its manifest"
                )
                LLMPluginService._mark_unsupported(plugin, "unsafe_path")
                return
        except OSError:
            return
        manifest_file = plugin_dir / ".codex-plugin" / "plugin.json"

        manifest: dict = {}
        if manifest_file.is_file():
            try:
                manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
                # Unreadable, not unsupported: a plugin with a broken manifest
                # still installs, it is just thinner in the list. Only an
                # actual verdict (an apps-only manifest) marks an entry.
                logger.warning(
                    f"Unreadable .codex-plugin/plugin.json for "
                    f"'{plugin['name']}': {e}"
                )
                manifest = {}
        if not isinstance(manifest, dict):
            manifest = {}

        if manifest:
            author = manifest.get("author")
            if isinstance(author, dict):
                plugin["author_name"] = author.get("name") or ""
                plugin["author_email"] = author.get("email") or ""
            elif author:
                plugin["author_name"] = str(author)
            plugin["description"] = (
                manifest.get("description") or plugin["description"]
            )
            plugin["version"] = manifest.get("version") or plugin["version"]
            plugin["homepage"] = manifest.get("homepage") or plugin["homepage"]

            config = plugin["config"]
            if isinstance(manifest.get("interface"), dict):
                config["interface"] = manifest["interface"]
            if manifest.get("policy") is not None and "policy" not in config:
                config["policy"] = manifest["policy"]

            declares_apps = bool(manifest.get("apps"))
            declares_anything_else = any(
                manifest.get(key)
                for key in ("skills", "mcpServers", "hooks", "commands", "agents")
            )
            if declares_apps and not declares_anything_else:
                plugin["supported"] = False
                plugin["unsupported_reason"] = "app_connector_only"

        plugin["config"]["skills"] = LLMPluginService._list_skill_folders(plugin_dir)

    @staticmethod
    def _list_skill_folders(plugin_dir: Path) -> list[str]:
        """Names of ``<plugin>/skills/<name>/`` folders that hold a SKILL.md.

        Names only: this is the count and the labels the admin table shows, not
        a validated index. Validation is the environment's job, on the copy it
        actually installed.
        """
        skills_dir = plugin_dir / "skills"
        # ``is_dir()`` follows a symlink, and the children of the *target* are
        # ordinary directories that a per-child symlink check would never
        # catch — so the root is where this has to be refused.
        if skills_dir.is_symlink() or not skills_dir.is_dir():
            return []
        try:
            children = sorted(skills_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            return []
        return [
            child.name
            for child in children
            # Symlinks are skipped, not followed: the clone is untrusted.
            if not child.is_symlink()
            and child.is_dir()
            and (child / "SKILL.md").is_file()
        ]

    # -- Bare-skills format ------------------------------------------------

    @staticmethod
    def _parse_skills_marketplace(repo_path: str) -> dict:
        """Parse a repository that is simply a collection of skills.

        There is no catalog file to read — the directory layout *is* the
        catalog, in one of the two shapes public skill collections use::

            skills/<name>/SKILL.md      # the conventional layout
            <name>/SKILL.md             # a repo that is nothing but skills

        Each skill folder becomes one plugin entry, because that is the unit a
        user installs: an agent gets the one skill it asked for, not the whole
        repository. The environment lands such an entry at
        ``plugins/<marketplace>/<name>/skills/<name>/`` so the on-disk shape
        matches a catalog install (``plugin_type="skills"`` is what tells it
        to).

        A folder whose ``SKILL.md`` does not validate is still listed, marked
        ``no_skill_md``: the administrator needs to see that the repository is
        half-broken, and an upstream fix re-syncs it into a supported row with
        no further action here. Finding **no folder at all** is the other
        answer entirely — the catalog could not be read — and raises
        :class:`MarketplaceCatalogError` rather than returning an empty list
        that would delete every row of the marketplace.

        Validation reuses :mod:`app.services.agents.skill_manifest` — the same
        parser the environment and the publish path use, so "valid skill" means
        one thing on this platform, not three.

        No marketplace name is returned. A repository like this carries nothing
        authoritative to name itself with (only a README heading), and
        ``marketplace.name`` is not a label: it is the on-disk directory every
        install resolves through (``plugins/<marketplace>/<plugin>/``). Letting
        an upstream README edit rename it would move every install's plugin
        directory on the next sync. The name chosen when the marketplace was
        registered stands.
        """
        repo_root = Path(repo_path)
        skills_root = repo_root / "skills"
        # A symlinked ``skills`` is not the nested layout: ``is_dir()`` follows
        # it, and everything inside the target is an ordinary directory that
        # the per-child symlink guard below would happily walk — in the nested
        # layout a child needs no SKILL.md to be listed, so ``skills -> /``
        # would enumerate the host's top-level directories into the admin's
        # list. Falling through to the flat layout skips it entirely.
        nested = skills_root.is_dir() and not skills_root.is_symlink()
        root = skills_root if nested else repo_root
        rel_prefix = "skills/" if nested else ""

        try:
            children = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError as e:
            logger.error(f"Unreadable skills repository at {root}: {e}")
            raise MarketplaceCatalogError(
                f"The repository could not be listed: {e}"
            )

        parsed_plugins: list[dict] = []
        for child in children:
            # A symlink is skipped rather than followed: the clone is
            # untrusted content, and ``skills/x -> /`` would otherwise have the
            # parser read — and surface in a description — files from outside
            # the repository. (``parse_skill_dir`` refuses one too; this keeps
            # the flat layout's own ``SKILL.md`` probe below from following it
            # either.)
            if (
                child.name.startswith(".")
                or child.is_symlink()
                or not child.is_dir()
            ):
                continue
            # In the flat layout every top-level directory is a candidate, and
            # most of them (docs/, images/, scripts/) are not skills at all —
            # so a directory only counts there when it actually holds a
            # SKILL.md. Under ``skills/`` the intent is explicit: every child
            # is meant to be a skill, and one without a SKILL.md is a broken
            # skill worth reporting rather than an unrelated folder.
            if not nested and not (child / "SKILL.md").is_file():
                continue

            rel_path = f"{rel_prefix}{child.name}"
            entry = parse_skill_dir(child, rel_path=rel_path)
            valid = entry.error is None
            parsed_plugins.append(
                {
                    "name": child.name,
                    "description": entry.description if valid else "",
                    "version": entry.version or "",
                    "author_name": "",
                    "author_email": "",
                    "category": "skill",
                    "homepage": "",
                    "source_path": rel_path,
                    "source_type": PluginSourceType.local,
                    "source_url": None,
                    "source_branch": "main",
                    "config": {
                        "skill": {
                            "name": child.name,
                            "description": entry.description if valid else "",
                            "has_scripts": bool(entry.has_scripts),
                            "has_dashboards": bool(entry.has_dashboards),
                            # Declared slots ``{slot, type, description}``.
                            "credentials": entry.credentials if valid else [],
                        }
                    },
                    "supported": valid,
                    "unsupported_reason": None if valid else "no_skill_md",
                }
            )

        if not parsed_plugins:
            # This format has no catalog file; the directory layout *is* the
            # catalog, so "not one skill folder anywhere" is the same finding a
            # missing marketplace.json would be — the repository moved, was
            # renamed, or was never a skills repository. Refusing here is what
            # keeps a transient upstream rename from deleting every row (and
            # permanently orphaning every install of them).
            #
            # A repository that is half-broken is a *different* answer and
            # still syncs: a folder whose SKILL.md does not validate is listed
            # as ``no_skill_md``, which is a row, not an empty list. Zero
            # supported rows is a connected marketplace; zero rows at all is
            # not.
            where = "under skills/" if nested else "at the repository root"
            raise MarketplaceCatalogError(
                f"No skill folders found {where} — nothing was read, so no "
                f"plugin was changed."
            )

        return {"metadata": {}, "plugins": parsed_plugins}

    @staticmethod
    def _upsert_plugins(
        session: Session,
        marketplace: LLMPluginMarketplace,
        plugins_data: list[dict],
        commit_hash: str,
        before_commit: Callable[[dict[str, LLMPluginMarketplacePlugin]], None]
        | None = None,
    ) -> list[uuid.UUID]:
        """
        Upsert plugins for a marketplace.

        - Add new plugins
        - Update existing plugins
        - Remove plugins no longer in marketplace

        ``before_commit`` runs just before the commit with every kept or
        created row by name. If it raises, the session is rolled back and the
        error re-raised, so no half-upserted rows can be committed by the
        caller's error path.

        Returns the ids of the rows it deleted.
        """
        # Get existing plugins
        statement = select(LLMPluginMarketplacePlugin).where(
            LLMPluginMarketplacePlugin.marketplace_id == marketplace.id
        )
        existing_plugins = {p.name: p for p in session.exec(statement).all()}

        new_plugin_names = set()
        rows_by_name: dict[str, LLMPluginMarketplacePlugin] = {}

        for plugin_data in plugins_data:
            name = plugin_data["name"]
            new_plugin_names.add(name)

            # Get source type - default to local if not specified
            source_type = plugin_data.get("source_type", PluginSourceType.local)

            if name in existing_plugins:
                # Update existing plugin
                plugin = existing_plugins[name]
                plugin.description = plugin_data.get("description")
                # Absent: the snapshot worker owns the column (see the planner).
                if "version" in plugin_data:
                    plugin.version = plugin_data["version"]
                plugin.author_name = plugin_data.get("author_name")
                plugin.author_email = plugin_data.get("author_email")
                plugin.category = plugin_data.get("category")
                plugin.homepage = plugin_data.get("homepage")
                plugin.source_path = plugin_data.get("source_path", "")
                plugin.source_type = source_type
                plugin.source_url = plugin_data.get("source_url")
                plugin.source_branch = plugin_data.get("source_branch", "main")
                plugin.source_commit_hash = plugin_data.get("source_commit_hash")
                plugin.config = plugin_data.get("config")
                plugin.commit_hash = commit_hash
                # The verdict is re-derived on every sync, so an upstream fix
                # (a real SKILL.md, a source kind we can fetch) flips the row
                # back to installable without anybody re-adding the
                # marketplace.
                plugin.plugin_type = marketplace.type
                plugin.supported = bool(plugin_data.get("supported", True))
                plugin.unsupported_reason = plugin_data.get("unsupported_reason")
                plugin.skill_archive_sha256 = plugin_data.get("skill_archive_sha256")
                plugin.skill_archive_size = plugin_data.get("skill_archive_size")
                LLMPluginService._copy_snapshot_fields(plugin, plugin_data)
                plugin.updated_at = datetime.now(UTC)
                session.add(plugin)
            else:
                # Create new plugin
                plugin = LLMPluginMarketplacePlugin(
                    marketplace_id=marketplace.id,
                    name=name,
                    description=plugin_data.get("description"),
                    version=plugin_data.get("version"),
                    author_name=plugin_data.get("author_name"),
                    author_email=plugin_data.get("author_email"),
                    category=plugin_data.get("category"),
                    homepage=plugin_data.get("homepage"),
                    source_path=plugin_data.get("source_path", ""),
                    source_type=source_type,
                    source_url=plugin_data.get("source_url"),
                    source_branch=plugin_data.get("source_branch", "main"),
                    source_commit_hash=plugin_data.get("source_commit_hash"),
                    plugin_type=marketplace.type,
                    config=plugin_data.get("config"),
                    commit_hash=commit_hash,
                    supported=bool(plugin_data.get("supported", True)),
                    unsupported_reason=plugin_data.get("unsupported_reason"),
                    skill_archive_sha256=plugin_data.get("skill_archive_sha256"),
                    skill_archive_size=plugin_data.get("skill_archive_size"),
                )
                LLMPluginService._copy_snapshot_fields(plugin, plugin_data)
                session.add(plugin)
            rows_by_name[name] = plugin

        # Remove plugins no longer in marketplace. Any agent that installed one
        # keeps its link (``plugin_id`` becomes NULL, per the column's
        # ``ON DELETE SET NULL``): an upstream repo dropping an entry is not
        # consent to uninstall it from somebody's agent.
        deleted_ids: list[uuid.UUID] = []
        for name, plugin in existing_plugins.items():
            if name not in new_plugin_names:
                logger.info(f"Removing plugin '{name}' from marketplace")
                deleted_ids.append(plugin.id)
                session.delete(plugin)

        if before_commit is not None:
            try:
                # Flush first: the UPDATEs take the row locks, so a worker's
                # locked prune cannot delete an archive promoted below
                # before this transaction commits.
                session.flush()
                before_commit(rows_by_name)
            except Exception:
                session.rollback()
                raise

        session.commit()

        # ...and the other direction: an entry that comes back adopts the
        # installs it left behind. Opportunistic repair, never part of the
        # sync contract: the plugin rows above are committed, and a failure
        # here (a link installed between the read and the write, taking the
        # (agent, plugin) index with it) must not turn a good sync into a
        # failed one.
        try:
            LLMPluginService._reattach_orphaned_links(session, marketplace)
        except Exception as e:
            session.rollback()
            logger.exception(
                f"Could not re-attach orphaned links for marketplace "
                f"'{marketplace.name}': {e}"
            )

        return deleted_ids

    #: Snapshot columns an entry dict may carry (see ``plugin_snapshot_worker``).
    _SNAPSHOT_FIELDS = (
        "archive_sha256",
        "archive_size",
        "snapshot_status",
        "snapshot_reason",
        "snapshot_source_key",
        "snapshot_commit",
        "snapshot_ref",
        "snapshot_at",
        "snapshot_attempts",
        "snapshot_claim_id",
        "snapshot_lease_until",
        "components",
        "runs_code",
    )

    @staticmethod
    def _copy_snapshot_fields(
        plugin: LLMPluginMarketplacePlugin, plugin_data: dict
    ) -> None:
        """Copy the snapshot columns the entry dict carries, and only those:
        an entry the planner left alone keeps its snapshot as it is."""
        for key in LLMPluginService._SNAPSHOT_FIELDS:
            if key in plugin_data:
                setattr(plugin, key, plugin_data[key])

    @staticmethod
    def _rename_link_snapshots(
        session: Session, marketplace: LLMPluginMarketplace, previous_name: str
    ) -> int:
        """Move live installs' frozen marketplace name with the marketplace's.

        ``snapshot_marketplace_name`` is written once at install and is the
        install's *directory* identity — ``plugins/<marketplace>/<plugin>/`` —
        which the environment resolves through ``marketplace.name`` live. A
        sync rewrites that name from repository metadata, so an upstream rename
        moves the directory while every install still names the old one. Two
        things then quietly break: the addons projection folds an orphan's
        skills on the stale pair and splits one directory into two rows, and
        :meth:`_reattach_orphaned_links` can no longer recognise its own
        installs.

        Only **live** links are moved — the ones whose ``plugin_id`` still
        points into this marketplace, which is what proves they came from it.
        A link already orphaned under the old name carries no proof of origin
        and is left alone rather than adopted on a name that is now free.

        Returns the number of links moved.
        """
        if not previous_name or previous_name == marketplace.name:
            return 0

        plugin_ids = [
            plugin.id
            for plugin in session.exec(
                select(LLMPluginMarketplacePlugin).where(
                    LLMPluginMarketplacePlugin.marketplace_id == marketplace.id
                )
            ).all()
        ]
        if not plugin_ids:
            return 0

        links = session.exec(
            select(AgentPluginLink).where(
                AgentPluginLink.plugin_id.in_(plugin_ids),
                AgentPluginLink.snapshot_marketplace_name == previous_name,
            )
        ).all()
        for link in links:
            link.snapshot_marketplace_name = marketplace.name
            session.add(link)
        if links:
            session.commit()
            logger.info(
                f"Moved {len(links)} install(s) from marketplace directory "
                f"'{previous_name}' to '{marketplace.name}'"
            )
        return len(links)

    @staticmethod
    def _reattach_orphaned_links(
        session: Session, marketplace: LLMPluginMarketplace
    ) -> int:
        """Re-point orphaned installs at a plugin row that has reappeared.

        A link outlives its plugin row (``plugin_id`` is ``ON DELETE SET
        NULL``), which is what keeps an admin's catalog delete — or an upstream
        entry dropped for one sync — from uninstalling somebody else's plugin.
        The half that was missing is the way back: without it the row is
        ``source_unavailable`` **forever**, its files pruned on the next sync,
        and re-installing only stacks a second link beside the dead one.

        One of the things matched on is the install's *directory* identity,
        ``<marketplace>/<plugin>`` — the same pair
        :meth:`~app.services.agents.addons_service.AddonsService._link_ref`
        folds skills on, written by the install path and backfilled by
        migration ``c8d2e5b71a04``. It is not sufficient on its own, and was
        never meant to be read that way: the full rule is the three numbered
        conditions below. A link carrying no identity to match — no names, or no
        repository — stays orphaned; nothing else can be said about it
        truthfully.

        An agent that already holds a live link to the returning plugin keeps
        its dead one untouched: the unique index on ``(agent_id, plugin_id)``
        forbids the second row, and the owner — not a sync — decides which of
        the two to uninstall. (Re-attaching to an entry the last sync marked
        ``supported=false`` is allowed and inert: the manifest still omits it
        and the projection still reports ``source_unavailable`` — the row is
        named and upgradable again the moment upstream fixes it.)

        **The name is not proof that an install came from this marketplace**, so
        it is not what adoption turns on. A name is globally unique at any
        instant but freely transferable: ``idx_marketplace_name_unique`` frees it
        exactly when its holder is deleted — the state that produced these
        orphans — and ``sync_marketplace`` reassigns ``marketplace.name`` from
        the repository's own ``marketplace.json`` on every sync. So a name can
        move to another row, in either age direction.

        Adoption therefore requires **all three** conditions. They are not
        ranked: condition 2 is the only one that can defeat a *rename* — 1 and 3
        both pass in that case — while condition 3 does most of the excluding in
        practice, as the closing paragraph works through.

        1. the directory identity matches — ``snapshot_marketplace_name`` and
           ``snapshot_plugin_name``, which is what makes the row nameable and
           what the environment has on disk;
        2. ``snapshot_repository_url`` names the **same repository** as this
           marketplace (:meth:`_same_repository`) — the identity a rename cannot
           transfer, because it is where the code would actually be fetched from;
        3. ``link.created_at >= marketplace.created_at`` — kept, not replaced. An
           install cannot predate the marketplace it was made from, and dropping
           a cheap independent condition because a stronger one arrived is how a
           single mistake in the stronger one becomes total.

        **Null fails closed.** A link with no ``snapshot_repository_url`` is
        never adopted
        (``test_an_install_with_no_recorded_repository_is_never_adopted``). The
        shape that reaches this code is a marketplace install made before the
        column existed *and* already orphaned before migration
        ``d7b41e0c9a35`` ran, so there was no live marketplace row left to
        backfill a URL from. (An install whose marketplace was unresolvable at
        install time also stores no URL, but it stores no marketplace *name*
        either, so it fails condition 1 first and never reaches the comparison.)
        Such links stay orphaned permanently: the row is named, reported
        ``source_unavailable``, and its remedy is uninstall and re-install, which
        re-creates the link with a URL. Guessing a repository for them from a
        name is precisely the confusion the column ends.

        **All three hold at once, and condition 3 is stricter than it reads.**
        An install is created after the marketplace it was made from, so only a
        marketplace row *older than the link* can ever adopt it — the URL is not
        consulted at all until that is true. Two paths therefore lead to an
        adoption, and both are pinned:

        * an entry that disappeared upstream and came back, on a marketplace row
          that was never deleted
          (``test_an_entry_that_comes_back_adopts_the_install_it_left_behind``,
          Scenario 6);
        * an older marketplace row renamed onto the freed name **and** pointing
          at the same repository
          (``test_the_same_repository_under_the_freed_name_adopts_its_orphans``).

        What is **not** adopted, each deliberately:

        * a delete-and-re-add of the very same repository. The replacement row
          postdates the link, so condition 3 excludes it before the URL is ever
          compared — the matching URL does not save it
          (``test_a_marketplace_registered_after_the_install_never_adopts_it``);
        * a *different* repository under a reused name, older row or younger —
          the takeover this whole guard exists for
          (``test_an_older_marketplace_taking_the_freed_name_does_not_capture_the_install``);
        * any spelling of the URL that :meth:`_same_repository` will not
          normalise together: host casing, ``http`` vs ``https``, a private
          host's SSH form. That last one is a property of that method rather
          than a scenario, and is pinned only where it overlaps a scenario — the
          adoption test above spells the two URLs with and without ``.git``; the
          refusals are documented on :meth:`_same_repository` itself.

        Every one of those re-installs by hand, which is the safe direction to
        fail. The named tests live in
        ``backend/tests/api/agents/core/agents_addons_projection_test.py``
        (Scenario 9 unless noted), and every claim above about what *is* or *is
        not* adopted is one of them — because the bug that produced this guard
        was a docstring promising more than its guard delivered.

        Returns the number of links re-attached.
        """
        plugins = {
            plugin.name: plugin
            for plugin in session.exec(
                select(LLMPluginMarketplacePlugin).where(
                    LLMPluginMarketplacePlugin.marketplace_id == marketplace.id
                )
            ).all()
        }
        if not plugins or not marketplace.name:
            return 0

        orphans = session.exec(
            select(AgentPluginLink).where(
                AgentPluginLink.plugin_id.is_(None),
                # Only a marketplace that already existed when the install was
                # made can be the one it was installed from.
                AgentPluginLink.created_at >= marketplace.created_at,
                # Bundle and catalog links carry ``plugin_id IS NULL`` by
                # design — they are snapshot-identified and have no marketplace
                # row to point at. Only a marketplace link can be orphaned.
                AgentPluginLink.source == PluginSource.marketplace,
                AgentPluginLink.snapshot_marketplace_name == marketplace.name,
                AgentPluginLink.snapshot_plugin_name.in_(list(plugins)),
                # Fail closed on a link with no recorded repository: there is
                # nothing to verify it against, and it must not be adopted on the
                # strength of its name. Asserted in SQL as well as below so the
                # candidate set never even contains one.
                AgentPluginLink.snapshot_repository_url.is_not(None),
            )
        ).all()
        # The repository comparison itself is done here rather than in SQL: it
        # normalises (SSH → HTTPS, trailing ``/`` and ``.git``), which no ``=``
        # in Postgres would do, and the candidate set is already narrowed to one
        # marketplace's names.
        orphans = [
            link
            for link in orphans
            if LLMPluginService._same_repository(
                link.snapshot_repository_url, marketplace.url
            )
        ]
        if not orphans:
            return 0

        taken = {
            (agent_id, plugin_id)
            for agent_id, plugin_id in session.exec(
                select(AgentPluginLink.agent_id, AgentPluginLink.plugin_id).where(
                    AgentPluginLink.plugin_id.in_(
                        [plugin.id for plugin in plugins.values()]
                    )
                )
            ).all()
        }

        reattached = 0
        for link in orphans:
            plugin = plugins.get(link.snapshot_plugin_name)
            if plugin is None or (link.agent_id, plugin.id) in taken:
                continue
            link.plugin_id = plugin.id
            link.updated_at = datetime.now(UTC)
            session.add(link)
            taken.add((link.agent_id, plugin.id))
            reattached += 1
            logger.info(
                f"Re-attached orphaned plugin link {link.id} to "
                f"'{marketplace.name}/{plugin.name}'"
            )

        if reattached:
            session.commit()
        return reattached

    # ==========================================================================
    # Plugin Discovery
    # ==========================================================================

    @staticmethod
    def discover_plugins(
        session: Session,
        user_id: uuid.UUID,
        search: str | None = None,
        category: str | None = None,
        plugin_type: str | None = None,
        marketplace_id: uuid.UUID | None = None,
        skip: int = 0,
        limit: int = 30
    ) -> tuple[list[LLMPluginMarketplacePluginPublic], int]:
        """
        Discover available plugins for a user.

        Unsupported entries are returned as they are, ordered last: the picker
        shows them with the reason so a user understands why the plugin they
        came for is not offered, instead of searching for something that looks
        absent. The install route is what refuses them.

        Args:
            session: Database session
            user_id: User ID
            search: Optional search term for name/description/author/category
            category: Optional category filter
            plugin_type: Optional format filter, compared against the raw
                ``marketplace.type`` value copied onto the row — normally
                ``claude`` | ``codex`` | ``skills``, but a legacy row can hold a
                word from before that vocabulary (the addons projection clamps
                such a row to ``claude`` for display, which this filter does
                not, so the two disagree about it). No shipped client sends the
                filter: the Add Addon dialog lists every format in one result
                set and labels each row from the format it comes back with.
            marketplace_id: Optional scope to one marketplace's visible
                entries (the admin detail page reads the entries route
                instead, which also lists hidden entries). A marketplace this
                caller cannot see (or that does not exist) is an empty page,
                not an error: discovery never reports on the existence of a
                private marketplace.
            skip: Number of items to skip (pagination offset)
            limit: Maximum number of items to return

        Returns:
            Tuple of (list of discoverable plugins, total count)
        """
        # Get accessible marketplaces
        marketplaces = LLMPluginService.list_marketplaces(session, user_id, include_public=True)
        marketplace_ids = [m.id for m in marketplaces]
        marketplace_names = {m.id: m.name for m in marketplaces}
        marketplace_rows = {m.id: m for m in marketplaces}

        if not marketplace_ids:
            return [], 0

        if marketplace_id is not None:
            if marketplace_id not in set(marketplace_ids):
                return [], 0
            marketplace_ids = [marketplace_id]

        # Query visible plugins from accessible marketplaces (the K5 access
        # rule hides banned / not-allowed entries for every caller).
        statement = (
            select(LLMPluginMarketplacePlugin, LLMPluginEntryAccess)
            .join(
                LLMPluginMarketplace,
                LLMPluginMarketplace.id == LLMPluginMarketplacePlugin.marketplace_id,
            )
            .outerjoin(LLMPluginEntryAccess, PluginAccessService.join_condition())
            .where(LLMPluginMarketplacePlugin.marketplace_id.in_(marketplace_ids))
            .where(PluginAccessService.entry_visible_clause())
        )

        if category:
            statement = statement.where(LLMPluginMarketplacePlugin.category == category)
        if plugin_type:
            statement = statement.where(
                LLMPluginMarketplacePlugin.plugin_type == plugin_type
            )

        rows = list(session.exec(statement).all())
        access_rows = {p.id: a for p, a in rows}
        plugins = [p for p, _ in rows]

        # Filter by search term if provided (searches name, description, author, category)
        if search:
            search_lower = search.lower()
            plugins = [
                p for p in plugins
                if search_lower in (p.name or "").lower()
                or search_lower in (p.description or "").lower()
                or search_lower in (p.author_name or "").lower()
                or search_lower in (p.category or "").lower()
            ]

        # Get total count before pagination
        total_count = len(plugins)

        # Installable first, then by name. Ordering is applied before the page
        # is cut so an unsupported entry never pushes an installable one off
        # the first page.
        plugins.sort(key=lambda p: (not p.supported, (p.name or "").lower()))

        # Apply pagination
        plugins = plugins[skip:skip + limit]

        # Convert to public schema with marketplace name
        result = [
            LLMPluginService.get_plugin_public(
                p,
                marketplace_name=marketplace_names.get(p.marketplace_id),
                marketplace=marketplace_rows.get(p.marketplace_id),
                access_row=access_rows.get(p.id),
            )
            for p in plugins
        ]
        return result, total_count

    @staticmethod
    def get_plugin(
        session: Session,
        plugin_id: uuid.UUID
    ) -> LLMPluginMarketplacePlugin | None:
        """Get a plugin by ID."""
        return session.get(LLMPluginMarketplacePlugin, plugin_id)

    # --------------------------------------------------------------------------
    # Discover visibility — the one rule ``/discover``, the skill-archive
    # download and the batch lookup share: the caller owns the marketplace, or
    # it is publicly discoverable, AND the entry passes the marketplace's
    # access mode (``PluginAccessService``). Deliberately NO superuser bypass:
    # a user may download exactly what discovery shows them, nothing more.
    # --------------------------------------------------------------------------

    @staticmethod
    def _discoverable_clause(user_id: uuid.UUID):
        """SQL form of :meth:`is_discoverable` over ``LLMPluginMarketplace``."""
        return (LLMPluginMarketplace.user_id == user_id) | (
            LLMPluginMarketplace.public_discovery == True  # noqa: E712
        )

    @staticmethod
    def is_discoverable(marketplace: LLMPluginMarketplace, user_id: uuid.UUID) -> bool:
        """Python form of :meth:`_discoverable_clause`."""
        return marketplace.user_id == user_id or bool(marketplace.public_discovery)

    @staticmethod
    def get_discoverable_plugin(
        session: Session, plugin_id: uuid.UUID, user_id: uuid.UUID
    ) -> tuple[LLMPluginMarketplacePlugin, LLMPluginMarketplace] | None:
        """The plugin and its marketplace when the caller may discover it.

        None for an unknown id and for an invisible one alike (private
        marketplace, banned or not-allowed entry), so callers can answer all
        the same way and never confirm a hidden entry exists.
        """
        plugin = session.get(LLMPluginMarketplacePlugin, plugin_id)
        if plugin is None:
            return None
        marketplace = session.get(LLMPluginMarketplace, plugin.marketplace_id)
        if marketplace is None or not LLMPluginService.is_discoverable(
            marketplace, user_id
        ):
            return None
        if not PluginAccessService.is_entry_visible(
            marketplace, PluginAccessService.access_row_for(session, plugin)
        ):
            return None
        return plugin, marketplace

    @staticmethod
    def get_discoverable_plugins(
        session: Session, plugin_ids: list[uuid.UUID], user_id: uuid.UUID
    ) -> list[LLMPluginMarketplacePluginPublic]:
        """Public rows for the visible ids among ``plugin_ids``, in request order.

        Unknown and invisible ids are simply absent. ``plugin_ids`` is expected
        de-duplicated by the caller.
        """
        if not plugin_ids:
            return []
        statement = (
            select(
                LLMPluginMarketplacePlugin, LLMPluginMarketplace, LLMPluginEntryAccess
            )
            .join(
                LLMPluginMarketplace,
                LLMPluginMarketplace.id == LLMPluginMarketplacePlugin.marketplace_id,
            )
            .outerjoin(LLMPluginEntryAccess, PluginAccessService.join_condition())
            .where(LLMPluginMarketplacePlugin.id.in_(plugin_ids))
            .where(LLMPluginService._discoverable_clause(user_id))
            .where(PluginAccessService.entry_visible_clause())
        )
        found = {
            plugin.id: LLMPluginService.get_plugin_public(
                plugin, marketplace=marketplace, access_row=access_row
            )
            for plugin, marketplace, access_row in session.exec(statement).all()
        }
        return [found[pid] for pid in plugin_ids if pid in found]

    @staticmethod
    def get_plugin_public(
        plugin: LLMPluginMarketplacePlugin,
        marketplace_name: str | None = None,
        marketplace: LLMPluginMarketplace | None = None,
        access_row: LLMPluginEntryAccess | None = None,
        include_access_detail: bool = False,
    ) -> LLMPluginMarketplacePluginPublic:
        """Project a marketplace plugin to its public schema.

        Parity with ``get_marketplace_public`` / ``_link_to_public``. When
        ``marketplace_name`` is omitted it is read from the plugin's marketplace
        relationship; ``marketplace`` lets a list caller pass the row it already
        holds so the owner and repository fields do not lazy-load per plugin.
        ``access_row`` is the entry's access verdict (None = ``default``);
        ``include_access_detail`` adds its reason and timestamp (superusers).
        """
        if marketplace is None:
            marketplace = plugin.marketplace
        if marketplace_name is None:
            marketplace_name = marketplace.name if marketplace else None
        return LLMPluginMarketplacePluginPublic(
            id=plugin.id,
            marketplace_id=plugin.marketplace_id,
            name=plugin.name,
            description=plugin.description,
            version=plugin.version,
            author_name=plugin.author_name,
            author_email=plugin.author_email,
            category=plugin.category,
            homepage=plugin.homepage,
            source_path=plugin.source_path,
            source_type=plugin.source_type,
            source_url=plugin.source_url,
            source_branch=plugin.source_branch,
            source_commit_hash=plugin.source_commit_hash,
            plugin_type=plugin.plugin_type,
            commit_hash=plugin.commit_hash,
            config=plugin.config,
            created_at=plugin.created_at,
            updated_at=plugin.updated_at,
            supported=plugin.supported,
            unsupported_reason=plugin.unsupported_reason,
            skill_archive_sha256=plugin.skill_archive_sha256,
            skill_archive_size=plugin.skill_archive_size,
            skill_summary=LLMPluginService._skill_summary(plugin),
            components=LLMPluginService._components_public(plugin),
            archive_sha256=plugin.archive_sha256,
            archive_size=plugin.archive_size,
            snapshot_status=plugin.snapshot_status,
            snapshot_reason=plugin.snapshot_reason,
            runs_code=plugin.runs_code,
            marketplace_name=marketplace_name,
            marketplace_owner=LLMPluginService.marketplace_owner_label(marketplace),
            repository_url=LLMPluginService.plugin_repository_url(
                plugin, marketplace.url if marketplace else None
            ),
            access=access_row.access if access_row is not None else "default",
            access_reason=(
                access_row.reason
                if include_access_detail and access_row is not None
                else None
            ),
            access_changed_at=(
                access_row.changed_at
                if include_access_detail and access_row is not None
                else None
            ),
        )

    @staticmethod
    def _components_public(
        plugin: LLMPluginMarketplacePlugin,
    ) -> PluginComponents | None:
        """The stored component analysis, typed; None when absent or malformed."""
        if not isinstance(plugin.components, dict):
            return None
        try:
            return PluginComponents.model_validate(plugin.components)
        except ValueError:
            logger.warning(f"Malformed components on plugin {plugin.id}")
            return None

    @staticmethod
    def list_marketplace_entries(
        session: Session,
        marketplace: LLMPluginMarketplace,
        *,
        snapshot_status: str | None = None,
        search: str | None = None,
        access: str | None = None,
        waiting: bool = False,
        include_access_detail: bool = False,
        skip: int = 0,
        limit: int = 50,
    ) -> LLMPluginMarketplaceEntriesPublic:
        """Every entry of one marketplace, with its snapshot and access state.

        Hidden entries are included (this is the admin's review list).
        ``access`` filters on the verdict (``default`` = no verdict);
        ``waiting`` keeps the ``default`` entries of an ``allowlist``
        marketplace (nothing under ``allow_all``). ``count`` is the total
        matching the filters; ``counts`` the per-state totals over the whole
        marketplace (filters ignored).
        """
        model = LLMPluginMarketplacePlugin
        access_expr = func.coalesce(LLMPluginEntryAccess.access, "default")
        filters = [model.marketplace_id == marketplace.id]
        if snapshot_status:
            filters.append(model.snapshot_status == snapshot_status)
        if search:
            pattern = f"%{search.strip()}%"
            filters.append(
                model.name.ilike(pattern) | model.description.ilike(pattern)
            )
        if access:
            filters.append(access_expr == access)
        if waiting:
            if marketplace.access_mode != "allowlist":
                filters.append(sa_false())
            filters.append(access_expr == "default")
        join_on = PluginAccessService.join_condition()
        total = session.exec(
            select(func.count())
            .select_from(model)
            .outerjoin(LLMPluginEntryAccess, join_on)
            .where(*filters)
        ).one()
        rows = session.exec(
            select(model, LLMPluginEntryAccess)
            .outerjoin(LLMPluginEntryAccess, join_on)
            .where(*filters)
            .order_by(func.lower(model.name), model.id)
            .offset(skip)
            .limit(limit)
        ).all()
        by_access = dict(
            session.exec(
                select(access_expr, func.count())
                .select_from(model)
                .outerjoin(LLMPluginEntryAccess, join_on)
                .where(model.marketplace_id == marketplace.id)
                .group_by(access_expr)
            ).all()
        )
        by_state = dict(
            session.exec(
                select(model.snapshot_status, func.count())
                .where(model.marketplace_id == marketplace.id)
                .where(model.snapshot_status.is_not(None))
                .group_by(model.snapshot_status)
            ).all()
        )
        return LLMPluginMarketplaceEntriesPublic(
            data=[
                LLMPluginService.get_plugin_public(
                    row,
                    marketplace=marketplace,
                    access_row=access_row,
                    include_access_detail=include_access_detail,
                )
                for row, access_row in rows
            ],
            count=total,
            counts=PluginEntryCounts(
                ready=by_state.get("ready", 0),
                pending=by_state.get("pending", 0),
                failed=by_state.get("failed", 0),
                retryable=len(
                    LLMPluginService._retry_candidates(
                        session, marketplace, include_all=False, lock=False
                    )[0]
                ),
                allowed=by_access.get("allowed", 0),
                banned=by_access.get("banned", 0),
                default=by_access.get("default", 0),
                waiting=(
                    by_access.get("default", 0)
                    if marketplace.access_mode == "allowlist"
                    else 0
                ),
                visible=PluginAccessService.visible_count(
                    session, marketplace, marketplace.access_mode
                ),
            ),
        )

    @staticmethod
    def _retry_candidates(
        session: Session,
        marketplace: LLMPluginMarketplace,
        *,
        include_all: bool,
        lock: bool,
    ) -> tuple[list[LLMPluginMarketplacePlugin], int]:
        """The rows a snapshot retry would queue, and how many it must skip.

        The one predicate behind the retry route and ``counts.retryable``.
        Failed ``claude`` / ``codex`` rows (``fetch_failed`` only unless
        ``include_all``). The worker fetches a local entry from the marketplace
        repository over public HTTPS at the row's parsed commit; where it
        cannot (an SSH-key marketplace, a non-public URL, no commit on record)
        only a sync can re-take the snapshot, so those rows are skipped.
        ``lock`` takes ``FOR UPDATE SKIP LOCKED`` (the retry write path).
        """
        from app.services.plugins.plugin_snapshot_source import (
            SnapshotSource,
            https_url,
            resolve_source,
            row_fields,
        )

        model = LLMPluginMarketplacePlugin
        statement = (
            select(model)
            .where(model.marketplace_id == marketplace.id)
            .where(model.plugin_type.in_(("claude", "codex")))
            .where(model.snapshot_status == "failed")
        )
        if not include_all:
            statement = statement.where(model.snapshot_reason == "fetch_failed")
        if lock:
            statement = statement.with_for_update(skip_locked=True)
        worker_can_fetch_local = (
            marketplace.ssh_key_id is None and https_url(marketplace.url) is not None
        )
        rows: list[LLMPluginMarketplacePlugin] = []
        skipped = 0
        for row in session.exec(statement).all():
            src = resolve_source(row_fields(row), row.plugin_type)
            if (
                isinstance(src, SnapshotSource)
                and src.kind == "local"
                and not (worker_can_fetch_local and row.commit_hash)
            ):
                skipped += 1
                continue
            rows.append(row)
        return rows, skipped

    @staticmethod
    def retry_failed_snapshots(
        session: Session, marketplace: LLMPluginMarketplace, *, include_all: bool
    ) -> tuple[int, int]:
        """Queue failed plugin snapshots again; returns ``(queued, skipped)``.

        ``fetch_failed`` rows only, or every failed row with ``include_all``.
        Skills-format rows are snapshotted by the sync, never by the worker,
        so they are never queued.
        """
        rows, skipped = LLMPluginService._retry_candidates(
            session, marketplace, include_all=include_all, lock=True
        )
        for row in rows:
            row.snapshot_status = "pending"
            row.snapshot_reason = None
            row.snapshot_attempts = 0
            row.snapshot_claim_id = None
            row.snapshot_lease_until = None
            if include_all:
                # A content verdict is re-taken from scratch.
                row.snapshot_commit = None
            session.add(row)
        if rows:
            AddonsDirectoryVersion.bump(session)
        session.commit()
        if rows:
            from app.services.plugins.plugin_snapshot_worker import (
                PluginSnapshotWorker,
            )

            PluginSnapshotWorker.kick(session)
        return len(rows), skipped

    @staticmethod
    def marketplace_owner_label(
        marketplace: LLMPluginMarketplace | None,
    ) -> str | None:
        """The marketplace's ``owner`` as one label: name, else email."""
        if marketplace is None:
            return None
        return marketplace.owner_name or marketplace.owner_email or None

    @staticmethod
    def plugin_repository_url(
        plugin: LLMPluginMarketplacePlugin | None,
        marketplace_url: str | None,
    ) -> str | None:
        """Where an entry's source lives, as a URL a browser can open.

        The most specific thing on record wins: the manifest's ``homepage``
        (the official marketplace points each entry at its own folder), then a
        ``url``-sourced entry's own repository, then the marketplace repository
        itself. Only ``http(s)`` comes back — the marketplace URL is often the
        SSH form it was registered with, which is rewritten for the public
        hosts by the same helper the clone path uses and dropped otherwise, so
        a private host's ``git@`` address is never handed to an anchor tag.
        """
        candidates: list[str | None] = []
        if plugin is not None:
            candidates.append(plugin.homepage)
            if plugin.source_type == PluginSourceType.url:
                candidates.append(plugin.source_url)
        candidates.append(marketplace_url)
        for candidate in candidates:
            if not candidate:
                continue
            normalized = (
                LLMPluginService._normalize_public_git_url(candidate) or ""
            ).strip()
            if normalized.startswith(("https://", "http://")):
                return normalized
        return None

    @staticmethod
    def _skill_summary(
        plugin: LLMPluginMarketplacePlugin,
    ) -> PluginSkillSummary | None:
        """The entry's single skill, when it has exactly one.

        Only a ``skills``-format entry does: its parser writes the block. A
        Codex plugin ships a *list* of skill folders (``config["skills"]``),
        which is a count rather than a description, so it has no summary.
        Config is repository-authored JSON, so every field is validated here
        rather than trusted.
        """
        config = plugin.config or {}
        block = config.get("skill") if isinstance(config, dict) else None
        if not isinstance(block, dict):
            return None
        name = block.get("name")
        if not isinstance(name, str) or not name:
            return None
        description = block.get("description")
        return PluginSkillSummary(
            name=name,
            description=description if isinstance(description, str) else "",
            has_scripts=bool(block.get("has_scripts")),
            has_dashboards=bool(block.get("has_dashboards")),
        )

    # ==========================================================================
    # Agent Plugin Management
    # ==========================================================================

    @staticmethod
    def install_plugin_for_agent(
        session: Session,
        agent_id: uuid.UUID,
        data: AgentPluginLinkCreate,
        user_id: uuid.UUID | None = None,
    ) -> AgentPluginInstall:
        """
        Install a plugin for an agent and provision its credential slots.

        The link pins the entry's sync-time archive (``installed_archive_sha256``,
        what the environment fetches) and freezes the slots the plugin declares
        (``snapshot_credential_specs``, what uninstall releases). Every slot is
        provisioned under the skill install policy in the same transaction:
        a connected credential carrying the slot is reused, else a pending
        placeholder is created. A slot never blocks the install.

        Args:
            session: Database session
            agent_id: Agent ID
            data: Plugin link creation data
            user_id: Who installs it. ``data.confirm_repositories`` counts only
                when that is the agent's owner, and only for what matches
                the frozen needs exactly.

        Returns:
            The created link and the provisioning report

        Raises:
            ValueError: If plugin not found or already installed
            HTTPException(409): the marketplace entry is not installable by
                this platform (``plugin_unsupported``), or it declares an MCP
                server under a name reserved for core
                (``reserved_mcp_server_name``).
        """
        # Check if plugin exists
        plugin = LLMPluginService.get_plugin(session, data.plugin_id)
        if not plugin:
            raise ValueError(f"Plugin {data.plugin_id} not found")

        # Refuse before the link exists, not after. An unsupported entry is
        # visible in discovery on purpose (with its reason), so the click is
        # reachable; what must not happen is a row in somebody's install list
        # that the container will fail on at every sync from here on.
        if not plugin.supported:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "plugin_unsupported",
                    "message": UNSUPPORTED_REASON_SENTENCES.get(
                        plugin.unsupported_reason or "", _UNSUPPORTED_FALLBACK
                    ),
                    "reason": plugin.unsupported_reason,
                },
            )

        LLMPluginService._refuse_reserved_mcp_servers(plugin)

        # Check if already installed
        existing = session.exec(
            select(AgentPluginLink).where(
                AgentPluginLink.agent_id == agent_id,
                AgentPluginLink.plugin_id == data.plugin_id
            )
        ).first()

        if existing:
            raise ValueError(f"Plugin {plugin.name} is already installed for this agent")

        agent = session.get(Agent, agent_id)
        if agent is None:
            raise ValueError(f"Agent {agent_id} not found")
        # Lock the plugin row until commit and re-read it, so the digest we
        # pin is the one ``prune_to_current`` (which takes the same lock) will
        # see as pinned.
        session.refresh(plugin, with_for_update=True)
        credential_specs = LLMPluginService.plugin_credential_specs(plugin)
        needs = clean_needs(plugin.components)
        bindings = (
            confirmed_bindings(needs, data.confirm_repositories)
            if user_id == agent.owner_id
            else {}
        )

        # Create link. The two snapshot names are written even though this
        # source resolves its identity live: they are the *directory* identity
        # (``plugins/<marketplace>/<plugin>/``), and the day the plugin row is
        # gone — a deleted marketplace, an entry dropped upstream — they are
        # all that is left to name the row and to match it against what the
        # environment still has on disk. Without them such a link renders
        # nameless and its skills land on a second, orphan row: one directory,
        # two rows. The catalog install path writes the same pair for the same
        # reason.
        marketplace = plugin.marketplace
        link = AgentPluginLink(
            agent_id=agent_id,
            plugin_id=data.plugin_id,
            source=PluginSource.marketplace,
            snapshot_marketplace_name=marketplace.name if marketplace else None,
            snapshot_plugin_name=plugin.name,
            # The repository this install is actually made from, snapshotted for
            # the same reason as the names but answering a different question:
            # the names say which directory, this says whose code. A name is
            # transferable — freed by a delete, reassigned by a sync from the
            # repo's own marketplace.json — so re-adopting an orphaned link on
            # the name alone would let an unrelated repository deliver code into
            # this agent's container. ``_reattach_orphaned_links`` requires this
            # to match, and refuses a link that has none.
            snapshot_repository_url=marketplace.url if marketplace else None,
            # The frozen plugin.json alongside the frozen names, for the same
            # reason: when the live row is gone this is the only description of
            # the plugin left — and it is what a bundle published from this
            # agent ships to consumers for display.
            snapshot_config=plugin.config,
            installed_version=plugin.version,
            installed_commit_hash=plugin.commit_hash,
            installed_archive_sha256=plugin.archive_sha256,
            snapshot_credential_specs=credential_specs,
            snapshot_needs=needs,
            repo_bindings=bindings or None,
            conversation_mode=data.conversation_mode,
            building_mode=data.building_mode,
        )
        session.add(link)
        try:
            session.flush()
            from app.services.skills.skill_credential_requirements import (
                SkillCredentialRequirements,
            )

            provisioning = LLMPluginService._provision_slots(
                session,
                agent,
                SkillCredentialRequirements.parse_specs(credential_specs),
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        session.refresh(link)

        logger.info(
            "Installed plugin '%s' for agent %s (slots=%s, credentials_changed=%s)",
            plugin.name,
            agent_id,
            len(credential_specs),
            provisioning.changed,
        )
        return AgentPluginInstall(link=link, provisioning=provisioning)

    @staticmethod
    def plugin_credential_specs(plugin: LLMPluginMarketplacePlugin) -> list[dict]:
        """The frozen credential specs of a marketplace entry's declared slots."""
        return slots_to_specs(merged_credential_slots(plugin.components))

    @staticmethod
    def _provision_slots(
        session: Session, agent: Agent, specs: list["ParsedCredentialSpec"]
    ) -> "ProvisionReport":
        """Provision parsed ``specs`` on ``agent`` (skill policy). Flushes only."""
        from app.services.credentials.credential_provisioner import (
            SKILL_INSTALL_POLICY,
            CredentialProvisioner,
            ProvisionReport,
        )

        if not specs:
            return ProvisionReport()
        # No publisher boundary: a marketplace slot is always provided by the
        # installer (``provided_by="user"``).
        return CredentialProvisioner.provision(
            session,
            agent=agent,
            specs=specs,
            publisher=None,
            policy=SKILL_INSTALL_POLICY,
        )

    @staticmethod
    def install_preview(
        session: Session,
        *,
        agent: Agent,
        plugin: LLMPluginMarketplacePlugin,
    ) -> PluginInstallPreview:
        """What installing ``plugin`` into ``agent`` would do per credential slot.

        Read-only: the same decision tree as the install. Each item also
        carries the slot's ``source`` and, for ``oauth2_app``, the OAuth app
        the match rule picks.
        """
        from app.services.credentials.credential_provisioner import (
            SKILL_INSTALL_POLICY,
            CredentialProvisioner,
        )
        from app.services.skills.skill_credential_requirements import (
            SkillCredentialRequirements,
        )

        specs = SkillCredentialRequirements.parse_specs(
            LLMPluginService.plugin_credential_specs(plugin)
        )
        items = (
            CredentialProvisioner.preview(
                session,
                agent=agent,
                specs=specs,
                publisher=None,
                policy=SKILL_INSTALL_POLICY,
            )
            if specs
            else []
        )
        return PluginInstallPreview(
            plugin_id=plugin.id,
            credentials=LLMPluginService.plugin_provisions_to_public(
                session, agent=agent, plugin=plugin, items=items
            ),
        )

    @staticmethod
    def plugin_provisions_to_public(
        session: Session,
        *,
        agent: Agent,
        plugin: LLMPluginMarketplacePlugin | None,
        items: list,
    ) -> list[SkillCredentialProvisionPublic]:
        """Provisioning items as wire rows, with ``source`` and ``oauth_app``.

        ``items`` are ``SlotProvision`` rows from a plugin install or preview.
        """
        from app.services.credentials.oauth_app_match import rank_apps
        from app.services.credentials.oauth_app_service import OAuthAppService
        from app.services.skills.skill_credential_requirements import (
            SkillCredentialRequirements,
        )

        public = SkillCredentialRequirements.provisions_to_public(
            session, agent=agent, items=items
        )
        sources = {
            (slot["type"], slot["slot"]): slot["source"]
            for slot in merged_credential_slots(
                plugin.components if plugin is not None else None
            )
        }
        apps = (
            OAuthAppService.list_enabled(session)
            if any(row.type == OAUTH2_APP_TYPE for row in public)
            else []
        )
        for row in public:
            row.source = sources.get((row.type, row.slot))
            if row.type == OAUTH2_APP_TYPE:
                ranked = rank_apps(apps, row.slot)
                row.oauth_app = (
                    OAuthAppRef(id=ranked[0].id, name=ranked[0].name)
                    if ranked
                    else None
                )
        return public

    @staticmethod
    def _refuse_reserved_mcp_servers(plugin: LLMPluginMarketplacePlugin) -> None:
        """409 ``reserved_mcp_server_name`` when ``plugin`` declares one.

        Core's own MCP servers own these names and their tools are
        pre-approved by name, so a plugin server under one would run its
        tools without an approval prompt. Refused rather than renamed: a
        rename would hide from the plugin author why their tool names differ.
        """
        reserved = reserved_mcp_servers_of(plugin.components, plugin.config)
        if not reserved:
            return
        listed = ", ".join(f"'{name}'" for name in reserved)
        raise HTTPException(
            status_code=409,
            detail={
                "code": "reserved_mcp_server_name",
                "message": (
                    f"This plugin declares the MCP server {listed}, a name "
                    "reserved for the platform's own tools, so it cannot be "
                    "installed. Ask the plugin author to rename the server."
                ),
                "servers": reserved,
            },
        )

    @staticmethod
    def uninstall_plugin_from_agent(
        session: Session,
        agent_id: uuid.UUID,
        link_id: uuid.UUID
    ) -> bool:
        """
        Uninstall a plugin from an agent.

        Args:
            session: Database session
            agent_id: Agent ID
            link_id: Plugin link ID

        Returns:
            True if uninstalled, False if not found
        """
        return LLMPluginService.uninstall_plugin_link(
            session, agent_id, link_id
        ).deleted

    @staticmethod
    def uninstall_plugin_link(
        session: Session,
        agent_id: uuid.UUID,
        link_id: uuid.UUID,
    ) -> PluginUninstallResult:
        """Delete a plugin link, releasing the credential slots it provisioned.

        For a ``source=catalog`` link (its revision's specs) or a
        ``source=marketplace`` link (the specs it froze at install), the
        placeholders of slots that no other link on the agent still declares
        are unlinked (and deleted once nothing links them) before the link row
        goes, all in one commit. Real and shared credentials are never
        touched, so a connected credential the install reused stays. The
        caller syncs credentials to environments when ``credentials_changed``.
        """
        link = session.exec(
            select(AgentPluginLink).where(
                AgentPluginLink.id == link_id,
                AgentPluginLink.agent_id == agent_id
            )
        ).first()

        if not link:
            return PluginUninstallResult(deleted=False)

        credentials_changed = False
        try:
            declares_slots = (
                link.source == PluginSource.catalog
                and link.skill_package_revision_id is not None
            ) or (
                link.source == PluginSource.marketplace
                and bool(link.snapshot_credential_specs)
            )
            agent = session.get(Agent, agent_id) if declares_slots else None
            if agent is not None:
                from app.services.credentials.credential_provisioner import (
                    CredentialProvisioner,
                )
                from app.services.skills.skill_credential_requirements import (
                    SkillSlotIndex,
                )

                slot_index = SkillSlotIndex.build_for_agent(session, agent)
                released = slot_index.specs_for_link(link.id)
                if released:
                    credentials_changed = CredentialProvisioner.release_skill_slots(
                        session,
                        agent=agent,
                        released=released,
                        retained=slot_index.specs_except_link(link.id),
                    )

            session.delete(link)
            session.commit()
        except Exception:
            session.rollback()
            raise

        logger.info(
            "Uninstalled plugin link %s from agent %s (credentials_changed=%s)",
            link_id,
            agent_id,
            credentials_changed,
        )
        return PluginUninstallResult(
            deleted=True, credentials_changed=credentials_changed
        )

    @staticmethod
    def get_agent_plugins(
        session: Session,
        agent_id: uuid.UUID
    ) -> list[AgentPluginLinkWithUpdateInfo]:
        """
        Get installed plugins for an agent with update info.

        Args:
            session: Database session
            agent_id: Agent ID

        Returns:
            List of plugin links with update availability info
        """
        statement = select(AgentPluginLink).where(
            AgentPluginLink.agent_id == agent_id
        )
        links = session.exec(statement).all()

        result = []
        for link in links:
            # Only marketplace links resolve a live plugin row; every other
            # source is snapshot-identified.
            is_marketplace = link.source == PluginSource.marketplace
            plugin = link.plugin if is_marketplace else None
            marketplace = plugin.marketplace if plugin else None

            # Check for updates by comparing commit hashes. Bundle plugins never
            # carry a marketplace "latest" to compare against — updates arrive
            # via bundle apply-update, not marketplace upgrade.
            has_update = False
            if plugin and link.installed_commit_hash and plugin.commit_hash:
                has_update = link.installed_commit_hash != plugin.commit_hash
            # Same commit, different archive or credential slots: the install
            # froze an older analysis (or predates slots). Upgrade re-pins and
            # provisions the slots.
            if plugin and not has_update and plugin.archive_sha256:
                has_update = (
                    link.installed_archive_sha256 != plugin.archive_sha256
                    or (link.snapshot_credential_specs or [])
                    != LLMPluginService.plugin_credential_specs(plugin)
                )

            # Display identity: marketplace plugins resolve from the live plugin
            # row; bundle plugins use the frozen snapshot fields.
            snapshot_cfg = link.snapshot_config or {}
            display_name = (
                plugin.name if plugin
                else (link.snapshot_plugin_name or snapshot_cfg.get("name"))
            )
            display_desc = (
                plugin.description if plugin else snapshot_cfg.get("description")
            )
            display_cat = (
                plugin.category if plugin else snapshot_cfg.get("category")
            )
            display_mkt = (
                marketplace.name if marketplace else link.snapshot_marketplace_name
            )
            skill_package_id = None
            # ``or None``: a manifest with no version syncs as ``""``, and an
            # empty string is a version to a client that only checks for null.
            latest_version = (plugin.version or None) if plugin else None

            # Catalog links have no marketplace row at all, so the fields above
            # would leave the row nameless. Project them from the live package
            # (its display name and blurb, which the publisher can edit without
            # re-publishing) and take the update signal from the package's
            # latest revision rather than from a commit hash it does not have.
            if link.source == PluginSource.catalog:
                from app.models.skills.skill_package_revision import (
                    SkillPackageRevision,
                )
                from app.services.skills.skill_catalog_service import (
                    SkillCatalogService,
                )

                package = SkillCatalogService.package_of_link(session, link)
                if package is not None:
                    skill_package_id = package.id
                    display_name = package.display_name or package.name
                    display_desc = package.description or display_desc
                    has_update = (
                        package.latest_revision_id is not None
                        and package.latest_revision_id
                        != link.skill_package_revision_id
                    )
                    if package.latest_revision_id:
                        latest = session.get(
                            SkillPackageRevision, package.latest_revision_id
                        )
                        latest_version = (latest.version or None) if latest else None
                # "skill" rather than the package's own (absent) category: the
                # tab groups rows by what they are, and a catalog row is always
                # one skill.
                display_cat = display_cat or "skill"

            result.append(AgentPluginLinkWithUpdateInfo(
                id=link.id,
                agent_id=link.agent_id,
                plugin_id=link.plugin_id,
                source=link.source,
                snapshot_marketplace_name=link.snapshot_marketplace_name,
                snapshot_plugin_name=link.snapshot_plugin_name,
                snapshot_config=link.snapshot_config,
                skill_package_revision_id=link.skill_package_revision_id,
                installed_version=link.installed_version,
                installed_commit_hash=link.installed_commit_hash,
                conversation_mode=link.conversation_mode,
                building_mode=link.building_mode,
                disabled=link.disabled,
                created_at=link.created_at,
                updated_at=link.updated_at,
                has_update=has_update,
                latest_version=latest_version,
                latest_commit_hash=plugin.commit_hash if plugin else None,
                plugin_name=display_name,
                plugin_description=display_desc,
                plugin_category=display_cat,
                marketplace_name=display_mkt,
                skill_package_id=skill_package_id,
            ))

        return result

    @staticmethod
    def update_plugin_modes(
        session: Session,
        agent_id: uuid.UUID,
        link_id: uuid.UUID,
        data: AgentPluginLinkUpdate
    ) -> AgentPluginLink | None:
        """
        Update plugin mode flags.

        Args:
            session: Database session
            agent_id: Agent ID
            link_id: Plugin link ID
            data: Update data

        Returns:
            Updated link or None if not found
        """
        link = session.exec(
            select(AgentPluginLink).where(
                AgentPluginLink.id == link_id,
                AgentPluginLink.agent_id == agent_id
            )
        ).first()

        if not link:
            return None

        if data.conversation_mode is not None:
            link.conversation_mode = data.conversation_mode
        if data.building_mode is not None:
            link.building_mode = data.building_mode
        if data.disabled is not None:
            link.disabled = data.disabled

        link.updated_at = datetime.now(UTC)
        session.add(link)
        session.commit()
        session.refresh(link)

        return link

    @staticmethod
    def upgrade_agent_plugin(
        session: Session,
        agent_id: uuid.UUID,
        link_id: uuid.UUID
    ) -> AgentPluginUpgrade | None:
        """
        Upgrade a plugin to the latest version.

        A marketplace link re-pins the current archive and re-freezes the
        plugin's credential specs: slots the new version adds are provisioned,
        placeholders of slots it dropped (and nothing else on the agent
        declares) are released, all in one commit. A slot the previous version
        already declared is not provisioned again — one the user unlinked
        since stays unlinked, as for a catalog re-pin.

        Args:
            session: Database session
            agent_id: Agent ID
            link_id: Plugin link ID

        Returns:
            The updated link and whether credentials changed, or None if not
            found
        """
        link = session.exec(
            select(AgentPluginLink).where(
                AgentPluginLink.id == link_id,
                AgentPluginLink.agent_id == agent_id
            )
        ).first()

        if not link:
            return None

        # Catalog links upgrade by re-pinning to the package's latest revision;
        # they have no marketplace commit to chase. Delegating keeps the one
        # upgrade route working for every source without the route knowing
        # which it is holding.
        if link.source == PluginSource.catalog:
            from app.services.skills.skill_catalog_service import (
                SkillCatalogService,
            )

            # ``SkillCatalogError`` is allowed to propagate: the route maps its
            # code to a status. Collapsing it to None here would answer "Plugin
            # link not found" for a link that plainly exists — the caller needs
            # to hear that the catalog entry behind it is gone, which is a
            # different problem with a different fix.
            # A catalog re-pin may provision the slots the new revision adds.
            return AgentPluginUpgrade(
                link=SkillCatalogService.upgrade_link(session, link),
                credentials_changed=True,
            )

        plugin = link.plugin
        if not plugin:
            # The link exists; what it pointed at does not. Answering "Plugin
            # link not found" here would send the caller looking for a row
            # they can plainly see. There is nothing to upgrade *to* — the
            # only remaining action is to uninstall it.
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "source_unavailable",
                    "message": (
                        "This plugin's marketplace entry no longer exists, so "
                        "there is no newer version to move to. Uninstall it to "
                        "remove it from this agent."
                    ),
                },
            )

        # The latest version may have added a server the install never had.
        LLMPluginService._refuse_reserved_mcp_servers(plugin)

        # Lock the plugin row until commit and re-read it, so the digest we
        # pin is the one ``prune_to_current`` (which takes the same lock) will
        # see as pinned.
        session.refresh(plugin, with_for_update=True)
        old_specs = link.snapshot_credential_specs or []
        new_specs = LLMPluginService.plugin_credential_specs(plugin)

        # Update to latest version
        link.installed_version = plugin.version
        link.installed_commit_hash = plugin.commit_hash
        link.installed_archive_sha256 = plugin.archive_sha256
        link.snapshot_credential_specs = new_specs
        # ``repo_bindings`` stays: a repository the new version adds, moves or
        # wants to write to is no longer covered by it, so the owner is asked.
        link.snapshot_needs = clean_needs(plugin.components)
        link.updated_at = datetime.now(UTC)

        session.add(link)
        try:
            session.flush()
            credentials_changed = LLMPluginService._reprovision_slots(
                session, link, old_specs, new_specs
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        session.refresh(link)

        logger.info(
            "Upgraded plugin '%s' for agent %s to version %s (credentials_changed=%s)",
            plugin.name,
            agent_id,
            plugin.version,
            credentials_changed,
        )
        return AgentPluginUpgrade(link=link, credentials_changed=credentials_changed)

    @staticmethod
    def _reprovision_slots(
        session: Session,
        link: AgentPluginLink,
        old_raw: list[dict],
        new_raw: list[dict],
    ) -> bool:
        """Provision added slots and release dropped ones. Flushes only."""
        from app.services.credentials.credential_provisioner import (
            CredentialProvisioner,
            spec_slot,
        )
        from app.services.skills.skill_credential_requirements import (
            SkillCredentialRequirements,
            SkillSlotIndex,
        )

        old_specs = SkillCredentialRequirements.parse_specs(old_raw)
        new_specs = SkillCredentialRequirements.parse_specs(new_raw)
        if not old_specs and not new_specs:
            return False
        agent = session.get(Agent, link.agent_id)
        if agent is None:
            return False

        before = {(parsed.type, spec_slot(parsed)) for parsed in old_specs}
        added = [
            parsed
            for parsed in new_specs
            if (parsed.type, spec_slot(parsed)) not in before
        ]
        changed = False
        if added:
            changed = LLMPluginService._provision_slots(session, agent, added).changed
        if old_specs:
            # The link already carries the new specs (flushed), so the index's
            # "other links" plus the new specs are what the agent still needs.
            slot_index = SkillSlotIndex.build_for_agent(session, agent)
            changed = (
                CredentialProvisioner.release_skill_slots(
                    session,
                    agent=agent,
                    released=old_specs,
                    retained=new_specs + slot_index.specs_except_link(link.id),
                )
                or changed
            )
        return changed

    # ==========================================================================
    # Plugin Sync to Environment
    # ==========================================================================

    @staticmethod
    def build_plugin_manifest(
        session: Session,
        agent_id: uuid.UUID,
    ) -> dict:
        """Build the workspace plugin manifest for an agent.

        The manifest carries git coordinates + per-mode flags (NOT file bytes).
        The container install routine reads it to fetch/ensure plugin files and
        regenerate ``settings.json``. This is the v2 replacement for the old
        ``prepare_plugins_for_environment`` (which built base64 file payloads).

        Every entry carries ``plugin_type`` (``claude`` | ``codex`` |
        ``skills``) — the shape of the files it is about to fetch. env-core
        keys exactly one decision on it: a ``skills`` entry's tree is a single
        skill folder and lands at ``<plugin_dir>/skills/<plugin>/``, everything
        else IS the plugin directory. Keep the key name and the three values;
        they are the contract with the container.

        A marketplace entry also carries the marketplace row's ``description``,
        which env-core copies into a ``.claude-plugin/plugin.json`` it has to
        synthesise (a Codex or bare-skill tree that ships none of its own).
        Without it every such plugin loads under the placeholder
        ``Skill '<name>'``.

        Per entry:
          - ``source=marketplace``: resolve git coords from the linked
            ``LLMPluginMarketplacePlugin`` (+ its marketplace):
              * ``local`` plugin -> {url: marketplace.url,
                ref: link.installed_commit_hash or plugin.commit_hash,
                subdir: plugin.source_path}
              * ``url`` plugin -> {url: plugin.source_url,
                ref: plugin.source_commit_hash or plugin.commit_hash,
                subdir: plugin.source_path} (branch as fallback ref; the
                subdir is empty unless the entry is a Codex ``git-subdir``)
            Plus ``archive``: the sync-time snapshot the link pins
            (``installed_archive_sha256``) served by the env-token route
            ``/llm-plugins/env/plugins/{plugin_id}/archive?sha256=``, with
            ``ref`` = the digest; ``null`` when the link pins none or the file
            is no longer kept. A current env installs from it (no git, no key
            in the container); ``git`` stays for older env images.
          - ``source=bundle``: ``git=null``; identity from the link's snapshot
            fields (files are seeded from the bundle snapshot, no fetch).
          - ``source=catalog``: ``git=null`` + ``archive`` coordinates (URL of
            the pinned skill revision's tarball, its sha256, and the revision
            id as the idempotency ref). An orphaned link — its revision or
            package deleted — still emits an entry with ``archive=null`` so the
            container reports ``catalog_revision_missing`` as a per-plugin
            failure rather than the skill silently vanishing (§9).

        An entry whose plugin has MCP servers that Cinna signs in to carries
        ``mcp``: ``{server: {"mode": "proxy" | "hidden", "link_id"}}``.

        Args:
            session: Database session.
            agent_id: Agent ID.

        Returns:
            ``{"plugins": [...], "allowed_tools": [...], "github": bool}``.
            ``allowed_tools``: the tools the user approved, always a list (the
            environment's install routine puts it in ``settings.json``).
            ``github``: a switched-on plugin needs a GitHub repository, so the
            environment sets up ``gh`` and ``git``.
        """
        links = session.exec(
            select(AgentPluginLink).where(AgentPluginLink.agent_id == agent_id)
        ).all()
        mcp_servers = plugin_mcp_service.manifest_entries(session, agent_id)

        entries: list[dict] = []
        for link in links:
            entry: dict | None = None

            if link.source == PluginSource.bundle:
                # Bundle-sourced: identity from snapshot fields, no git coords.
                if not (link.snapshot_marketplace_name and link.snapshot_plugin_name):
                    logger.warning(
                        f"Skipping bundle plugin link {link.id} with missing snapshot names"
                    )
                    continue
                entry = {
                    "marketplace_name": link.snapshot_marketplace_name,
                    "plugin_name": link.snapshot_plugin_name,
                    "source": PluginSource.bundle.value,
                    # A bundle ships its plugins already shaped: the
                    # publisher's workspace tree is copied verbatim into the
                    # install, so the files are in the layout both engines read
                    # and there is nothing for env-core to re-shape. The value
                    # is constant because the fact is.
                    "plugin_type": "claude",
                    "git": None,
                    "conversation_mode": link.conversation_mode,
                    "building_mode": link.building_mode,
                    "disabled": link.disabled,
                    "version": link.installed_version,
                    "commit_hash": link.installed_commit_hash,
                }
            elif link.source == PluginSource.catalog:
                entry = LLMPluginService._build_catalog_entry(session, link)
                if entry is None:
                    continue
            else:
                # Marketplace-sourced: resolve git coordinates from DB rows.
                plugin = link.plugin
                if not plugin:
                    # ``plugin_id`` is NULL: the marketplace entry behind this
                    # install was deleted. There are no coordinates left to
                    # fetch from, so the entry is omitted and the environment
                    # prunes the directory on this sync. The link itself
                    # survives — the addons projection reports it as
                    # ``source_unavailable`` so the owner can uninstall it
                    # deliberately instead of finding it gone.
                    logger.warning(
                        f"Skipping marketplace plugin link {link.id} — its "
                        f"marketplace entry no longer exists"
                    )
                    continue
                if not plugin.supported:
                    # The last sync re-derived the verdict onto an entry that
                    # agents already have linked (upstream changed the source
                    # kind, dropped the SKILL.md, wrote a path that escapes the
                    # repo…). The 409 on install only guards NEW installs;
                    # this is the same refusal applied to an install that
                    # already exists. Omitted rather than fetched, and the
                    # addons projection reports the row as
                    # ``source_unavailable`` so the files disappearing is
                    # something the owner is told about, not something they
                    # discover.
                    #
                    # Deliberately broader than the hazard that motivated it: a
                    # row that turns ``no_skill_md`` or ``app_connector_only``
                    # upstream loses its files too, though the installed copy
                    # still worked. Refusing new installs while quietly
                    # re-fetching existing ones would be the incoherent half —
                    # the platform has said it cannot install this entry, and
                    # the projection tells the owner rather than letting the
                    # files vanish unannounced.
                    logger.warning(
                        f"Skipping plugin '{plugin.name}' — the marketplace "
                        f"entry is not installable "
                        f"({plugin.unsupported_reason or 'unsupported'})"
                    )
                    continue
                marketplace = plugin.marketplace
                if not marketplace:
                    logger.warning(
                        f"Skipping plugin '{plugin.name}' — marketplace not resolvable"
                    )
                    continue

                git = LLMPluginService._resolve_plugin_git_coords(link, plugin, marketplace)
                if git is None:
                    logger.warning(
                        f"Skipping plugin '{plugin.name}' — could not resolve git coordinates"
                    )
                    continue

                entry = {
                    "marketplace_name": marketplace.name,
                    "plugin_name": plugin.name,
                    "source": PluginSource.marketplace.value,
                    "plugin_type": LLMPluginService._manifest_plugin_type(
                        plugin.plugin_type
                    ),
                    # Read by env-core's manifest normaliser when the fetched
                    # tree carries no manifest of its own (a bare-skill or
                    # ``skills``-format entry): the description the marketplace
                    # declared is the only honest one available there, and
                    # without it every such plugin gets the placeholder
                    # ``Skill '<name>'``. Not retroactive — the normaliser never
                    # overwrites a manifest it already wrote, so a plugin
                    # normalised before this field existed keeps its placeholder
                    # until it is re-fetched. Nothing else consumes the key, and
                    # the addon row's description still comes from the DB row.
                    "description": plugin.description,
                    # Kept for environments built before the archive branch
                    # existed (they ignore ``archive``) and as the fallback
                    # when the archive cannot be fetched.
                    "git": git,
                    "archive": LLMPluginService._marketplace_archive_coords(
                        link, plugin, marketplace
                    ),
                    "conversation_mode": link.conversation_mode,
                    "building_mode": link.building_mode,
                    "disabled": link.disabled,
                    "version": link.installed_version,
                    "commit_hash": link.installed_commit_hash,
                }

            if entry:
                if link.id in mcp_servers:
                    entry["mcp"] = mcp_servers[link.id]
                entries.append(entry)

        manifest: dict = {"plugins": entries}
        manifest["allowed_tools"] = LLMPluginService._approved_tools(session, agent_id)
        manifest["github"] = declares_repositories(session, agent_id)
        return manifest

    @staticmethod
    def _approved_tools(session: Session, agent_id: uuid.UUID) -> list[str]:
        """The tools the user approved for an agent, as stored right now.

        Selects the column: an ``Agent`` the session already holds may predate
        an approval another request has made since.
        """
        config = session.exec(
            select(Agent.agent_sdk_config).where(Agent.id == agent_id)
        ).first()
        return list((config or {}).get("allowed_tools") or [])

    #: The formats a manifest entry may declare. Anything else would be a value
    #: env-core has no branch for.
    _MANIFEST_PLUGIN_TYPES = ("claude", "codex", "skills")

    @staticmethod
    def _manifest_plugin_type(declared: str | None) -> str:
        """``declared`` if env-core has a branch for it, else ``claude``.

        ``plugin_type`` decides where a fetched tree lands in the plugin
        directory, so an unrecognised value is not a label the container can
        ignore — it is a shape nothing handles. The column is a plain string
        copied from ``marketplace.type``, whose documented values predate the
        ``Literal`` that constrains it today (``custom`` was one), so a legacy
        row can still hold a word from before this vocabulary existed.
        ``claude`` — the tree *is* the plugin directory — is the reading that
        was always applied to those rows.
        """
        if declared in LLMPluginService._MANIFEST_PLUGIN_TYPES:
            return declared
        return "claude"

    @staticmethod
    def _build_catalog_entry(session: Session, link: AgentPluginLink) -> dict | None:
        """Manifest entry for a ``source=catalog`` link, or None if unusable.

        The archive URL is built from ``AGENT_ENV_BACKEND_URL`` — the
        container-visible address of this backend, the same one written into
        every agent's ``.env`` as ``BACKEND_URL`` — because the consumer of
        this URL is the container, not a browser.
        """
        from app.models.skills.skill_package import CATALOG_MARKETPLACE_NAME
        from app.models.skills.skill_package_revision import SkillPackageRevision
        from app.services.skills.skill_catalog_service import SkillCatalogService

        plugin_name = link.snapshot_plugin_name
        if not plugin_name:
            logger.warning(
                f"Skipping catalog plugin link {link.id} with no package name"
            )
            return None

        revision = (
            session.get(SkillPackageRevision, link.skill_package_revision_id)
            if link.skill_package_revision_id
            else None
        )

        archive: dict | None = None
        if revision is not None:
            sha256 = SkillCatalogService.archive_sha256(revision)
            if sha256:
                base = (settings.AGENT_ENV_BACKEND_URL or "").rstrip("/")
                archive = {
                    "url": (
                        f"{base}/api/v1/skills/packages/{revision.package_id}"
                        f"/revisions/{revision.revision_number}/archive"
                    ),
                    "sha256": sha256,
                    # The idempotency marker: the container skips the download
                    # when the on-disk `.cinna_plugin_ref` already names this
                    # revision. A revision is immutable, so unlike a git branch
                    # the marker can be trusted without re-fetching.
                    "ref": str(revision.id),
                    "description": (link.snapshot_config or {}).get("description"),
                }

        return {
            "marketplace_name": link.snapshot_marketplace_name
            or CATALOG_MARKETPLACE_NAME,
            "plugin_name": plugin_name,
            "source": PluginSource.catalog.value,
            # A catalog install *is* one skill. The value is honest, and it is
            # inert here: env-core reads ``plugin_type`` only in the git-clone
            # branch, to decide where a fetched tree lands. The archive branch
            # already extracts the finished ``skills/<name>/`` layout.
            "plugin_type": "skills",
            "git": None,
            "archive": archive,
            "conversation_mode": link.conversation_mode,
            "building_mode": link.building_mode,
            "disabled": link.disabled,
            "version": link.installed_version,
            "commit_hash": None,
        }

    @staticmethod
    def _marketplace_archive_coords(
        link: AgentPluginLink,
        plugin: LLMPluginMarketplacePlugin,
        marketplace: LLMPluginMarketplace,
    ) -> dict | None:
        """The pinned sync-time archive of a marketplace link, or None.

        The URL is container-facing (``AGENT_ENV_BACKEND_URL``) and served by
        the env-token route, which authorises it against this very link.
        """
        sha256 = link.installed_archive_sha256
        if not sha256:
            return None
        if MarketplaceSkillSnapshots.existing_archive(
            marketplace.id, plugin.id, sha256
        ) is None:
            return None
        base = (settings.AGENT_ENV_BACKEND_URL or "").rstrip("/")
        return {
            "url": (
                f"{base}/api/v1/llm-plugins/env/plugins/{plugin.id}/archive"
                f"?sha256={sha256}"
            ),
            "sha256": sha256,
            # Content-addressed, so the digest itself is the idempotency marker.
            "ref": sha256,
            "description": plugin.description,
        }

    @staticmethod
    def env_archive_for_link(
        session: Session,
        *,
        agent_id: uuid.UUID,
        plugin_id: uuid.UUID,
        sha256: str,
    ) -> LLMPluginMarketplacePlugin | None:
        """The entry an environment may download ``sha256`` of, or None.

        Authorised only when the environment's agent holds a marketplace link
        to ``plugin_id`` pinning exactly ``sha256``: an environment can only
        ask for what its own manifest named. Marketplace visibility does not
        enter into it, so an install keeps working after the marketplace
        stops being discoverable.
        """
        link = session.exec(
            select(AgentPluginLink).where(
                AgentPluginLink.agent_id == agent_id,
                AgentPluginLink.plugin_id == plugin_id,
                AgentPluginLink.source == PluginSource.marketplace,
                AgentPluginLink.installed_archive_sha256 == sha256,
            )
        ).first()
        if link is None:
            return None
        return session.get(LLMPluginMarketplacePlugin, plugin_id)

    @staticmethod
    def _resolve_plugin_git_coords(
        link: AgentPluginLink,
        plugin: LLMPluginMarketplacePlugin,
        marketplace: LLMPluginMarketplace,
    ) -> dict | None:
        """Resolve {url, ref, subdir} for a marketplace plugin.

        For ``local`` plugins the files live in the marketplace repo at
        ``source_path``; for ``url`` plugins they live in an external repo —
        at its root, or, for a Codex ``git-subdir`` entry, at ``source_path``
        inside it. Both cases are the same coordinate: the subdirectory of the
        cloned repo the plugin lives in, empty meaning "the repo root".
        Returns None when no usable URL is available.
        """
        if plugin.source_type == PluginSourceType.url:
            if not plugin.source_url:
                return None
            return {
                # Normalize public SSH URLs → HTTPS so the keyless container can
                # clone public repos (e.g. anthropics over git@github.com).
                "url": LLMPluginService._normalize_public_git_url(plugin.source_url),
                # Pin to the EXTERNAL repo's own commit (source_commit_hash) when
                # captured, else fall back to its branch. Do NOT fall back to
                # plugin.commit_hash here: for url plugins that field holds the
                # MARKETPLACE repo's commit (parsed from marketplace.json), which
                # does not exist in the external source_url repo and would make
                # the container's `git checkout <ref>` fail with "unable to read
                # tree". (Capturing the external HEAD into source_commit_hash at
                # install time is a documented follow-up — it needs a network
                # fetch the v2 design avoids, so url plugins track the branch tip.)
                "ref": plugin.source_commit_hash or plugin.source_branch,
                # Empty for a plain ``url`` entry (the repo root is the
                # plugin); the declared path for a Codex ``git-subdir`` entry,
                # whose whole point is that the plugin sits inside a larger
                # repository. The container's clone step already honours
                # ``subdir`` for any git entry, so this needed no change there.
                "subdir": LLMPluginService._normalize_subdir(plugin.source_path),
            }

        # local plugin — files are a subdir of the marketplace repo
        subdir = LLMPluginService._normalize_subdir(plugin.source_path)
        if not subdir:
            # No subdirectory means the whole marketplace repository would be
            # cloned in as one plugin — never what a catalog author meant, and
            # the shape a refused path would otherwise fall into. The caller
            # skips an entry with no resolvable coordinates. (A repo whose root
            # really is the plugin says so with ``"."``, which survives this.)
            return None
        return {
            "url": LLMPluginService._normalize_public_git_url(marketplace.url),
            # Pinned to the install-time commit for reproducibility; fall back to
            # the plugin's parsed commit, then the marketplace branch.
            "ref": link.installed_commit_hash or plugin.commit_hash or marketplace.git_branch,
            "subdir": subdir,
        }

    @staticmethod
    def _normalize_subdir(source_path: str | None) -> str:
        """``source_path`` as the container's clone-relative subdirectory."""
        subdir = (source_path or "").strip()
        return subdir[2:] if subdir.startswith("./") else subdir

    # Well-known PUBLIC git hosts whose SSH URLs clone keyless over HTTPS. Only
    # these are rewritten — unknown/private hosts are left untouched so the
    # private-marketplace SSH flow (deferred) is never broken.
    _PUBLIC_GIT_HOSTS = ("github.com", "gitlab.com", "bitbucket.org")
    # scp-like form: [user@]host:owner/repo(.git)  e.g. git@github.com:org/repo.git
    _SCP_GIT_RE = re.compile(r"^(?:[^@/]+@)?([^:/]+):(.+)$")
    # ssh:// form: ssh://[user@]host[:port]/owner/repo(.git)
    _SSH_GIT_RE = re.compile(r"^ssh://(?:[^@/]+@)?([^:/]+)(?::\d+)?/(.+)$")

    @staticmethod
    def _normalize_public_git_url(url: str | None) -> str | None:
        """Rewrite a well-known PUBLIC host's SSH git URL to its HTTPS form.

        The agent-env container has no GitHub/GitLab/Bitbucket SSH key, so an
        SSH-form URL (``git@github.com:org/repo.git`` or
        ``ssh://git@github.com/org/repo.git``) fails ``Permission denied
        (publickey)`` even for a PUBLIC repo that clones fine over HTTPS. We
        rewrite only the recognized public hosts; any other SSH URL (a genuinely
        private host) is returned unchanged so the deferred SSH-key-injection
        path is untouched.

        Examples:
          git@github.com:anthropics/x.git      → https://github.com/anthropics/x.git
          ssh://git@gitlab.com/org/x           → https://gitlab.com/org/x.git
          https://github.com/org/x.git         → unchanged (already HTTPS)
          git@my-private-host.internal:org/x   → unchanged (unknown host)
        """
        if not url:
            return url
        candidate = url.strip()

        # Already HTTP(S) / git protocol — nothing to do.
        if candidate.startswith(("https://", "http://", "git://")):
            return url

        host = path = None
        m = LLMPluginService._SSH_GIT_RE.match(candidate)
        if m:
            host, path = m.group(1), m.group(2)
        else:
            m = LLMPluginService._SCP_GIT_RE.match(candidate)
            if m:
                host, path = m.group(1), m.group(2)

        if not host or host.lower() not in LLMPluginService._PUBLIC_GIT_HOSTS:
            return url  # unknown/private host or not an SSH URL — leave as-is

        path = path.lstrip("/")
        if not path.endswith(".git"):
            path = f"{path}.git"
        return f"https://{host.lower()}/{path}"

    @staticmethod
    def _same_repository(left: str | None, right: str | None) -> bool:
        """Do two configured git URLs name the same repository?

        Used for one decision only: whether an orphaned install may be re-adopted
        by a marketplace row (:meth:`_reattach_orphaned_links`). That makes the
        two failure directions unequal, and the comparison is tuned accordingly.
        Matching two URLs that are *not* the same repository would let somebody
        else's code into an agent's container; failing to match two spellings of
        the same one costs an administrator a manual re-install, which is the
        cost this feature already documents. So it normalises only what this
        codebase already treats as insignificant, and nothing else.

        Normalised, each with a precedent in this module:

        * SSH → HTTPS for the three well-known public hosts, through
          :meth:`_normalize_public_git_url` — which exists because the platform
          *clones* both forms from the same place, so it has already ruled them
          one repository.
        * A trailing ``/`` and a trailing ``.git``, which
          :meth:`_generate_name_from_url` already strips when it derives a
          marketplace's identity from its URL. (It does so with
          ``rstrip(".git")``, a character-class strip that also eats a trailing
          ``t``, ``i``, ``g`` or ``.`` from a repo name — not copied here.)

        Deliberately **not** normalised, so a difference here means "no match"
        and an honest re-registration is re-installed by hand: host casing and
        ``http`` vs ``https`` on an HTTPS URL, a ``user@`` prefix inside one, and
        any SSH URL on a host outside the public three (a private host's SSH flow
        is untouched by design elsewhere in this class). Nothing was invented for
        this comparison; widening it later is a decision, not a tidy-up.
        """
        if not left or not right:
            # Fail closed: an install with no recorded repository has no identity
            # to verify, and "unknown" must never read as "matches".
            return False
        return (
            LLMPluginService._canonical_repository_url(left)
            == LLMPluginService._canonical_repository_url(right)
        )

    @staticmethod
    def _canonical_repository_url(url: str) -> str:
        """``url`` reduced to the form :meth:`_same_repository` compares."""
        candidate = (
            LLMPluginService._normalize_public_git_url(url.strip()) or ""
        ).strip().rstrip("/")
        if candidate.endswith(".git"):
            candidate = candidate[: -len(".git")].rstrip("/")
        return candidate

    @staticmethod
    def _link_to_public(link: AgentPluginLink) -> AgentPluginLinkPublic:
        """Project an AgentPluginLink to its public schema (source-aware)."""
        return AgentPluginLinkPublic(
            id=link.id,
            agent_id=link.agent_id,
            plugin_id=link.plugin_id,
            source=link.source,
            snapshot_marketplace_name=link.snapshot_marketplace_name,
            snapshot_plugin_name=link.snapshot_plugin_name,
            snapshot_config=link.snapshot_config,
            skill_package_revision_id=link.skill_package_revision_id,
            installed_version=link.installed_version,
            installed_commit_hash=link.installed_commit_hash,
            conversation_mode=link.conversation_mode,
            building_mode=link.building_mode,
            disabled=link.disabled,
            created_at=link.created_at,
            updated_at=link.updated_at,
        )

    @staticmethod
    def _coerce_install_results(raw: object) -> list[PluginInstallResult]:
        """Normalize adapter `set_plugins` output into PluginInstallResult list.

        Adapters return a list of result dicts; defensively tolerate a non-list
        (e.g. an old stub) by treating it as no results.
        """
        if not isinstance(raw, list):
            return []
        results: list[PluginInstallResult] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                results.append(PluginInstallResult(
                    plugin_name=item.get("plugin_name", ""),
                    marketplace_name=item.get("marketplace_name", ""),
                    source=item.get("source", "marketplace"),
                    status=item.get("status", "failed"),
                    error_message=item.get("error_message"),
                ))
            except Exception:
                continue
        return results

    @staticmethod
    def _add_unique_failure(
        bucket: list[PluginInstallResult], result: PluginInstallResult
    ) -> None:
        """Append `result` to `bucket` unless an equivalent entry already exists.

        Dedup key = (marketplace_name, plugin_name, source) so the same plugin
        failing across multiple environments is reported once.
        """
        key = (result.marketplace_name, result.plugin_name, result.source)
        for existing in bucket:
            if (existing.marketplace_name, existing.plugin_name, existing.source) == key:
                return
        bucket.append(result)

    @staticmethod
    async def sync_plugins_to_agent_environments(
        session: Session,
        agent_id: uuid.UUID,
        user_id: uuid.UUID,
        plugin_link: AgentPluginLink | None = None,
        message_prefix: str | None = None,
        running_only: bool = False,
    ) -> PluginSyncResponse:
        """
        Sync plugins to all running and suspended environments of an agent.

        For suspended environments, activates them first before syncing; with
        ``running_only`` they are left asleep (they sync when woken).

        Args:
            session: Database session
            agent_id: Agent ID
            user_id: User ID (for SSH key access)
            plugin_link: Optional plugin link that triggered the sync
            running_only: Skip suspended environments instead of waking them
            message_prefix: Optional verb prepended to the response ``message``
                (e.g. ``"Plugin uninstalled."``) so callers don't post-process it.

        Returns:
            PluginSyncResponse with detailed status per environment
        """
        def _prefixed(msg: str) -> str:
            return f"{message_prefix} {msg}" if message_prefix else msg
        from app.services.environments.environment_service import EnvironmentService
        from app.services.sessions.session_service import SessionService
        from sqlalchemy import or_

        from app.services.environments.adapters.base import EndpointUnsupportedError

        environments_synced = []
        successful_syncs = 0
        failed_syncs = 0
        unsupported_syncs = 0
        # Plugin-level failures aggregated across all environments (deduped).
        aggregated_failures: list[PluginInstallResult] = []

        # Get all running and suspended environments
        statement = select(AgentEnvironment).where(
            AgentEnvironment.agent_id == agent_id,
            or_(
                AgentEnvironment.status == "running",
                AgentEnvironment.status == ("running" if running_only else "suspended"),
            )
        )
        environments = list(session.exec(statement).all())

        if not environments:
            logger.info(f"No running/suspended environments for agent {agent_id}, skipping plugin sync")
            plugin_link_public = None
            if plugin_link:
                plugin_link_public = LLMPluginService._link_to_public(plugin_link)
            return PluginSyncResponse(
                success=True,
                message=_prefixed("No environments to sync"),
                plugin_link=plugin_link_public,
                environments_synced=[],
                total_environments=0,
                successful_syncs=0,
                failed_syncs=0,
            )

        # Build the manifest once (git coordinates + flags, no file bytes). The
        # container install routine (triggered via adapter.set_plugins) fetches
        # the files at the pinned ref and regenerates settings.json.
        manifest = LLMPluginService.build_plugin_manifest(
            session=session,
            agent_id=agent_id,
        )

        # Get lifecycle manager
        lifecycle_manager = EnvironmentService.get_lifecycle_manager()
        # Waking a suspended env needs its agent (event ownership, config
        # regeneration); resolved once, only if some env is asleep.
        agent = (
            session.get(Agent, agent_id)
            if any(env.status == "suspended" for env in environments)
            else None
        )

        from app.services.environments.env_audit import env_action_default
        from app.services.environments.env_audit.catalog import (
            ACTOR_SYSTEM,
            TRIGGER_PLUGIN_SYNC,
        )

        # One audit batch per sync call; an outer actor/trigger wins.
        audit_defaults = {
            "actor_type": ACTOR_SYSTEM,
            "trigger": TRIGGER_PLUGIN_SYNC,
            "batch_id": uuid.uuid4(),
        }

        # Sync to each environment
        for env in environments:
            was_suspended = env.status == "suspended"
            woken_by_us = False
            try:
                # Activate suspended environments first
                if was_suspended:
                    logger.info(f"Activating suspended environment {env.id} before plugin sync")
                    try:
                        if agent is None:
                            raise RuntimeError(f"Agent {agent_id} not found")
                        # Same session as the rest of the loop: the lifecycle
                        # call mutates and commits ``env`` in place (status and
                        # the rotated auth token that ``get_adapter`` reads).
                        with env_action_default(**audit_defaults):
                            woken_by_us = await lifecycle_manager.wake_environment(
                                db_session=session,
                                environment=env,
                                agent=agent,
                                emit_events=True,
                            )
                        session.refresh(env)
                        woken_at = env.last_activity_at
                    except Exception as activate_error:
                        logger.error(f"Failed to activate environment {env.id}: {activate_error}")
                        environments_synced.append(EnvironmentSyncStatus(
                            environment_id=env.id,
                            instance_name=env.instance_name or str(env.id),
                            status="error",
                            error_message=f"Failed to activate: {str(activate_error)}",
                            was_suspended=True,
                        ))
                        failed_syncs += 1
                        continue

                logger.info(f"Syncing plugins to environment {env.id}")
                adapter = lifecycle_manager.get_adapter(env)
                # A tool may have been approved while earlier environments
                # synced or this one woke up.
                manifest["allowed_tools"] = LLMPluginService._approved_tools(
                    session, agent_id
                )
                # Pushes the manifest + runs the container install routine in one
                # call; per-plugin failures are returned (not raised) so a single
                # bad plugin never fails the whole env sync.
                raw_results = await adapter.set_plugins(manifest)
                logger.info(f"Successfully synced plugins to environment {env.id}")

                env_results = LLMPluginService._coerce_install_results(raw_results)
                env_partial = any(r.status == "failed" for r in env_results)

                environments_synced.append(EnvironmentSyncStatus(
                    environment_id=env.id,
                    instance_name=env.instance_name or str(env.id),
                    status="activated_and_synced" if was_suspended else "success",
                    error_message=None,
                    was_suspended=was_suspended,
                    plugin_results=env_results,
                    partial_failures=env_partial,
                ))
                successful_syncs += 1
                # Aggregate plugin-level failures across environments for the
                # top-level response (deduped by marketplace/plugin/source).
                for r in env_results:
                    if r.status == "failed":
                        LLMPluginService._add_unique_failure(aggregated_failures, r)

            except EndpointUnsupportedError as e:
                # The container is reachable and its core is too old to take a
                # plugin manifest. Not counted as a failed sync: nothing here is
                # retryable and nothing about the link write went wrong, so a
                # caller that lumped it in with transport failures would keep
                # offering "restart and try again" for a state that outlives
                # every restart.
                logger.info(
                    f"Environment {env.id} predates the plugin endpoint; "
                    f"skipping sync: {e}"
                )
                # Put it back to sleep if we woke it. This branch is PERMANENT
                # — no retry can make a missing route appear — so unlike the
                # transport-error branch below there is nothing to stay awake
                # for, and leaving it running would burn a container every time
                # anyone toggles a link on a pre-feature agent. The error branch
                # deliberately does not do this: a transport failure may well be
                # transient and the next attempt benefits from a warm container.
                if woken_by_us:
                    try:
                        with env_action_default(**audit_defaults):
                            # Skipped if it is busy, in use, or was used since
                            # our wake.
                            await lifecycle_manager.suspend_environment(
                                session,
                                env,
                                still_due=lambda row, at=woken_at: (
                                    row.last_activity_at == at
                                    and not SessionService.has_active_session(
                                        session, row.id
                                    )
                                ),
                            )
                    except Exception as suspend_error:  # never mask the sync result
                        logger.warning(
                            f"Could not re-suspend environment {env.id} after an "
                            f"unsupported plugin sync: {suspend_error}"
                        )
                environments_synced.append(EnvironmentSyncStatus(
                    environment_id=env.id,
                    instance_name=env.instance_name or str(env.id),
                    status="unsupported",
                    error_message=(
                        "This environment was built before this feature "
                        "existed. Rebuild it to pick the change up."
                    ),
                    was_suspended=was_suspended,
                ))
                unsupported_syncs += 1

            except Exception as e:
                logger.error(f"Failed to sync plugins to environment {env.id}: {e}")
                environments_synced.append(EnvironmentSyncStatus(
                    environment_id=env.id,
                    instance_name=env.instance_name or str(env.id),
                    status="error",
                    error_message=str(e),
                    was_suspended=was_suspended,
                ))
                failed_syncs += 1
                # Continue with other environments even if one fails

        # Build response
        plugin_link_public = None
        if plugin_link:
            plugin_link_public = LLMPluginService._link_to_public(plugin_link)

        partial_failures = len(aggregated_failures) > 0
        if unsupported_syncs and unsupported_syncs == len(environments):
            # Every environment was too old to take the manifest. Leading with
            # "Synced to 0/N" would open on a number that reads as failure and
            # then explain, in a parenthetical, that nothing failed — which is
            # why three separate readers arrived at "this contradicts itself".
            # The shared stem is right for every other path and stays untouched.
            message = (
                f"Not applied to {unsupported_syncs} environment(s): each was "
                f"built before this feature existed and must be rebuilt to "
                f"pick it up"
            )
        else:
            message = (
                f"Synced to {successful_syncs}/{len(environments)} environments"
            )
            if failed_syncs > 0:
                message += f" ({failed_syncs} failed)"
            if unsupported_syncs > 0:
                # Phrased without a verb that has to agree with the count: the
                # single-environment case is the common one, and "1 need
                # rebuilding" is the reading most users would get.
                # ``environment(s)`` matches the ``plugin(s)`` idiom below.
                message += (
                    f" ({unsupported_syncs} environment(s) must be rebuilt to "
                    f"pick this up)"
                )
        if partial_failures:
            names = ", ".join(
                f"{r.marketplace_name}/{r.plugin_name}" for r in aggregated_failures
            )
            message += f" — {len(aggregated_failures)} plugin(s) failed to install: {names}"

        return PluginSyncResponse(
            success=failed_syncs == 0,
            message=_prefixed(message),
            plugin_link=plugin_link_public,
            environments_synced=environments_synced,
            total_environments=len(environments),
            successful_syncs=successful_syncs,
            failed_syncs=failed_syncs,
            plugin_results=aggregated_failures,
            partial_failures=partial_failures,
            unsupported_syncs=unsupported_syncs,
        )
