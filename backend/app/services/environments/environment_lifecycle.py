import os
import shutil
import hashlib
import logging
import time
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID
from sqlmodel import Session, select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm.attributes import flag_modified
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from typing import Any, NamedTuple, Optional
from datetime import UTC, datetime, timedelta

from app.models.environments.environment import (
    RUNTIME_MANIFEST_SOURCE_IMAGE,
    RUNTIME_MANIFEST_SOURCE_LIVE,
    AgentEnvironment,
)
from app.models.agents.agent import Agent
from app.models import User
from app.models.credentials.ai_credential import AICredential, AICredentialType
from app.core.config import settings
from app.core import security
from app.utils import detect_anthropic_credential_type
from .adapters.base import EnvironmentAdapter, EnvInitConfig
from .adapters.docker_adapter import DockerEnvironmentAdapter
from .bring_up_lock import (
    BRING_UP_KINDS,
    ENDING_KINDS,
    BringUpCancelled,
    EnvironmentBusy,
    Holder,
    HolderKind,
    OnBusy,
    bring_up_lock,
    holder_kind,
    no_cancel,
    run_cancellable,
    run_to_end,
)
from .sdk_constants import (
    CREDENTIAL_TYPE_TO_BAG_KEY,
    SDK_TO_CREDENTIAL_TYPE,
    apply_credential_to_bag,
    is_credential_compatible_with_sdk,
    make_empty_credential_bag,
    sdk_expected_credential_type,
)
from .model_catalog import resolve_model
from .platform_protocol_files import install_platform_protocol, protocol_installed
from .env_audit.catalog import (
    ACTION_CREATE,
    ACTION_DELETE,
    ACTION_DISCARD,
    ACTION_REBUILD,
    ACTION_RESTART,
    ACTION_START,
    ACTION_STOP,
    ACTION_SUSPEND,
    ACTION_WAKE,
)
from .env_audit.context import current_env_action
from .env_audit.operation import audited_operation
from .env_audit.output_capture import capture_pre_removal_tail
from .env_audit.writer import EnvAuditWriter
from .use_holds import claim_suspend
from .workspace_switch import (
    PENDING_KEY,
    WorkspaceCopyError,
    WorkspaceSwitch,
    awaits_copy,
    find_source,
    give_back,
    hand_over,
    set_pending,
)
from .workspace_setup import (
    AGENT_ENV_SETUP_SCRIPT,
    SETUP_REASON_FILES_CHANGED,
    SETUP_REASON_NEW_CONTAINER,
    compute_setup_fingerprint,
    setup_input_present,
    tail_output,
)
from app.models.tasks.task_protocol import PROTOCOL_VERSION as TASK_PROTOCOL_VERSION

logger = logging.getLogger(__name__)

# Process-local set of environment ids for which a critical-state email has
# already been dispatched (transition-once gating for the setup-failure path,
# mirroring model_discovery_service._warned_env_ids). A persistently-critical
# env that is rebuilt again does not re-email; clearing critical state discards
# the id so a future re-failure re-emails. Reset on process restart is
# acceptable (at most one extra email after deploy).
_critical_warned_env_ids: set[str] = set()


class RebuildOutcome(NamedTuple):
    """What a completed rebuild has to tell its caller.

    Named rather than returned bare because the value is a *state reading*, not
    a verdict: a bare ``bool`` out of ``rebuild_environment`` reads as "it
    worked", and a reader who assumes that is wrong in exactly the case the
    flag exists for. Failure is signalled by raising, so there is no success
    field here and must never be one — it would carry no information.
    """

    #: Whether the container was running when the rebuild started, or was being
    #: brought up until the rebuild cancelled that. The rebuild restores the state
    #: it found, so this is what separates "rebuilt and left stopped, as it was"
    #: from "should have come back up and did not".
    was_running: bool


def _set_status(
    environment: AgentEnvironment,
    status: str,
    message: str | None = None,
) -> None:
    """Central writer for ``AgentEnvironment.status`` (+ its UI message).

    Stamps ``status_changed_at`` on every call, which is the only honest
    staleness signal the status-repair reconciler has: ``updated_at`` has no
    ``onupdate`` and is never bumped here, ``last_activity_at`` is bumped by
    usage-intent, and ``last_health_check`` is written only on success.

    The stamp is deliberately unconditional rather than transition-only.
    Re-asserting the *same* status is not a no-op here: it means a new operation
    just started on a row that was already in that status — the reachable case
    being a user clicking Activate on an environment stuck at ``starting`` from
    a crash hours ago (``activate_environment`` has no transitional-status
    guard, and adding one would take away the user's only way out). Keeping the
    old clock there would hand a live activation a stale one, and the reconciler
    would reap a genuinely in-flight operation within one tick. Re-stamping
    cannot hide a stuck row instead, because a wedged operation writes nothing
    at all — the only same-status re-assert in the lifecycle is the "rebuilding"
    write a few seconds into the same rebuild.

    Does not touch the session — callers keep their own ``add()``/``commit()``,
    which is what makes the transitional status visible to the UI mid-operation.

    Every writer of ``environment.status`` must go through this function; a raw
    assignment leaves ``status_changed_at`` pointing at the previous transition
    and makes the row look stale earlier than it is.
    """
    environment.status_changed_at = datetime.now(UTC)
    environment.status = status
    if message is not None:
        environment.status_message = message


def _clip_version(value: object) -> str | None:
    """A recorded version: a non-blank string trimmed to the 32-char column."""
    if isinstance(value, str) and value.strip():
        return value.strip()[:32]
    return None


def _read_core_version(core_dir: Path) -> str | None:
    """The env-core ``VERSION`` of a core directory (clipped), never raises."""
    try:
        return _clip_version((core_dir / "VERSION").read_text(encoding="utf-8"))
    except OSError:
        return None


def _core_outdated(instance_dir: Path) -> bool:
    """True when the instance's ``/app/core`` predates the token-file reader.

    A start or rebuild that stamped ``current_image_tag`` and then failed in
    ``_replace_core`` leaves the new compose template (token file only) with
    the old core, which reads ``AGENT_AUTH_TOKEN`` from env and allows every
    request when it is unset. Treating this like an image change makes the
    next start or activate replace the core.
    """
    return not (instance_dir / "app" / "core" / "agent_token.py").exists()


def _set_running(environment: AgentEnvironment, message: str) -> None:
    """End a bring-up with ``running``, the status that lets messages in.

    Not if the agent was switched to the environment meanwhile: it has to get its
    workspace first. The switch takes over from ``starting``.
    """
    if awaits_copy(environment.id):
        _set_status(environment, "starting", "Waiting for the workspace to be copied...")
    else:
        _set_status(environment, "running", message)


def _touch_progress(environment: AgentEnvironment, message: str) -> None:
    """Central writer for a progress message *within* the current status.

    The same stamp as ``_set_status``, minus the status change: a long operation
    (create, build, rebuild, start) reports its step through
    ``status_message`` — "Building template image...", "Installing custom
    packages...", "Syncing credentials..." — and each of those writes is proof
    that the operation is *still alive*.

    That is what makes ``status_changed_at`` a **liveness heartbeat** and not
    merely a start timestamp, which is what the status-repair reconciler needs:
    its build threshold then reads "no lifecycle progress for 60 minutes",
    rather than the much more dangerous "this build started 60 minutes ago". A
    genuinely slow build keeps re-stamping the clock and is never reaped; a
    build whose process died stops writing entirely, because the write and the
    work are the same thread of execution. A dead operation cannot fake a
    heartbeat.

    Like ``_set_status`` this does not touch the session — callers keep their
    own ``add()``/``commit()``, and the commit is what publishes the heartbeat
    to the reconciler (which runs in another process, or at least another
    transaction).

    Every writer of ``environment.status_message`` must go through this or
    ``_set_status``; a raw assignment is a step that does real work and leaves
    no trace of having done it.
    """
    environment.status_changed_at = datetime.now(UTC)
    environment.status_message = message


# Files from template root that should be overwritten during rebuild
# These are infrastructure files that may be updated in the template
REBUILD_OVERWRITE_FILES = [
    "docker-compose.template.yml",
]

# Shared app/core directory used by all environment templates
APP_CORE_BASE_DIR_NAME = "app_core_base"

# Files in the template root that are owned by TemplateImageService.
# They must NOT be copied into per-env instance directories — the service
# builds a shared image from the template dir directly; per-env dirs only
# need the generated docker-compose.yml (derived from docker-compose.template.yml).
TEMPLATE_ONLY_FILES = {"Dockerfile", "pyproject.toml", "uv.lock"}

# Host-side holder of the env auth token, bind-mounted read-only into the
# container at /run/cinna-secrets (the compose templates set
# AGENT_AUTH_TOKEN_FILE=/run/cinna-secrets/agent_auth_token). Lives in the
# instance dir, outside app/workspace, so no workspace copy picks it up.
RUNTIME_SECRETS_DIRNAME = "runtime_secrets"
AUTH_TOKEN_FILENAME = "agent_auth_token"

# OpenCode per-mode runtime dir + system-prompt filename, used to bake the
# absolute AGENTS.md path into opencode.json's ``instructions`` (so the prompt
# loads regardless of the session's project directory). These MUST mirror
# ``OPENCODE_RUNTIME_DIR_TEMPLATE`` / ``OPENCODE_AGENTS_MD_FILENAME`` in the
# env-template adapter (``core/server/adapters/opencode_sdk_adapter.py``), which
# is what actually writes AGENTS.md into that dir at runtime. The adapter runs
# inside the container and this module on the host, so they can't share an
# import — keep the two definitions in sync.
OPENCODE_RUNTIME_DIR_TEMPLATE = "/tmp/.opencode_{mode}"
OPENCODE_AGENTS_MD_FILENAME = "AGENTS.md"
# The skill root skills_projection writes into (mirrors DEFAULT_CLAUDE_HOME +
# "/skills" in the env-template's core/server/skills_projection.py).
OPENCODE_SKILLS_ROOT = "/root/.claude/skills"


class ContainerRemovalError(RuntimeError):
    """The container is still there, or Docker could not say that it is gone."""


class EnvironmentLifecycleManager:
    """
    Manages environment lifecycle using Docker terminology:

    Container Operations (Docker terminology):
    - UP: Create and start container (docker-compose up)
    - STOP: Stop container but keep it (docker-compose stop)
    - DOWN: Remove container completely (docker-compose down)

    Lifecycle Methods:
    - create_environment_instance: Copy template, build image, prepare instance
    - start_environment: Start/create container (UP), setup if new, sync data
    - stop_environment: Stop container but keep it (STOP)
    - suspend_environment: Stop container to save resources (STOP with status=suspended)
    - activate_suspended_environment: Restart suspended container (UP), sync data only
    - rebuild_environment: Update infrastructure (DOWN + build + UP), full setup
    - _delete_environment_instance_locked: Remove all resources (DOWN + cleanup)

    Data Sync Strategy:
    - DYNAMIC DATA (synced every UP): prompts, credentials, plugins, handover config
    - CONTAINER SETUP (only for NEW containers): custom packages, system files

    Layers per operation (see ``bring_up_lock`` for who takes the lock):
    - ``x()``: public entry point; takes the environment's lock. Only a user's own
      request may pass ``on_busy="cancel"``
    - ``_x_locked()``: audited; for callers inside an ``exclusive`` block
    - ``_x_unaudited()``: the body
    """

    def __init__(self):
        self.templates_dir = Path(settings.ENV_TEMPLATES_DIR)
        self.instances_dir = Path(settings.ENV_INSTANCES_DIR)
        self.port_range_start = settings.AGENT_PORT_RANGE_START
        self.port_range_end = settings.AGENT_PORT_RANGE_END
        self._allocated_ports = set()

    def get_adapter(self, environment: AgentEnvironment) -> EnvironmentAdapter:
        """
        Get appropriate adapter for environment type.

        Args:
            environment: Environment instance

        Returns:
            Adapter implementation
        """
        if environment.type == "docker":
            env_dir = self.instances_dir / str(environment.id)
            # NOTE: use an explicit None-check rather than ``config.get("port",
            # self._allocate_port())`` — dict.get evaluates its default eagerly,
            # so the latter would call _allocate_port() on every get_adapter()
            # call (even when a port is already assigned), leaking a port from
            # the in-memory set each time and eventually exhausting the range.
            port = environment.config.get("port")
            if port is None:
                port = self._allocate_port()
            auth_token = environment.config.get("auth_token")

            return DockerEnvironmentAdapter(
                env_id=environment.id,
                env_dir=env_dir,
                port=port,
                container_name=f"agent-{environment.id}",
                auth_token=auth_token
            )
        else:
            raise NotImplementedError(f"Environment type '{environment.type}' not implemented")

    async def _container_exists(self, environment: AgentEnvironment) -> bool:
        """
        Check if container exists (regardless of running state).

        Args:
            environment: Environment instance

        Returns:
            True if container exists (stopped or running)
        """
        adapter = self.get_adapter(environment)
        try:
            container = adapter.get_container()
            return container is not None
        except Exception:
            return False

    async def create_environment_instance(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        anthropic_api_key: str | None = None,
        minimax_api_key: str | None = None,
        openai_compatible_api_key: str | None = None,
        openai_compatible_base_url: str | None = None,
        openai_compatible_model: str | None = None,
        openai_api_key: str | None = None,
        google_api_key: str | None = None,
    ) -> bool:
        """Create the environment instance (audited ``create``; see the impl)."""
        async with audited_operation(environment, agent, ACTION_CREATE):
            return await self._create_environment_instance_unaudited(
                db_session,
                environment,
                agent,
                anthropic_api_key,
                minimax_api_key,
                openai_compatible_api_key,
                openai_compatible_base_url,
                openai_compatible_model,
                openai_api_key,
                google_api_key,
            )

    async def _create_environment_instance_unaudited(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        anthropic_api_key: str | None = None,
        minimax_api_key: str | None = None,
        openai_compatible_api_key: str | None = None,
        openai_compatible_base_url: str | None = None,
        openai_compatible_model: str | None = None,
        openai_api_key: str | None = None,
        google_api_key: str | None = None,
    ) -> bool:
        """
        Create environment instance:
        1. Copy template files to instance directory (excludes Dockerfile/pyproject/uv.lock — owned by TemplateImageService)
        2. Ensure the shared per-template Docker image exists (builds only on hash miss)
        3. Generate docker-compose.yml referencing the shared image tag
        4. Create .env file with environment variables

        Args:
            db_session: Database session
            environment: Environment model
            agent: Agent model
            anthropic_api_key: User's Anthropic API key (optional)
            minimax_api_key: User's MiniMax API key (optional)
            openai_compatible_api_key: User's OpenAI Compatible API key (optional)
            openai_compatible_base_url: User's OpenAI Compatible base URL (optional)
            openai_compatible_model: User's OpenAI Compatible model (optional)
            openai_api_key: OpenAI API key (for opencode/openai)
            google_api_key: Google API key (for opencode/google)

        Returns:
            True if creation successful
        """
        env_id = environment.id  # read before a failed commit can expire the row
        allocated_port: int | None = None
        try:
            # Update status: Creating
            _set_status(environment, "creating", "Preparing environment...")
            db_session.add(environment)
            db_session.commit()

            # 1. Setup directories
            template_dir = self.templates_dir / environment.env_name
            instance_dir = self.instances_dir / str(environment.id)

            logger.info(f"Creating environment instance {environment.id} from template {environment.env_name}")
            logger.debug(f"Template dir: {template_dir} (exists: {template_dir.exists()})")
            logger.debug(f"Instance dir: {instance_dir}")

            if not template_dir.exists():
                raise FileNotFoundError(f"Template not found: {environment.env_name} at {template_dir}")

            # Create instance directory
            instance_dir.mkdir(parents=True, exist_ok=True)
            logger.debug(f"Instance directory created: {instance_dir}")

            # 2. Copy template files
            _touch_progress(environment, "Copying template files...")
            db_session.add(environment)
            db_session.commit()

            await self._copy_template(template_dir, instance_dir)
            await self._stamp_core_version(
                environment, self.templates_dir / APP_CORE_BASE_DIR_NAME / "core"
            )
            # The core just laid down carries the `cinna` task tools; record it
            # now so the first turn's task context already says whether a
            # report is required (the done event keeps it current afterwards).
            # Only when the schema actually landed (a missing kit snapshot is
            # only logged by install_platform_protocol).
            if protocol_installed(instance_dir / "app" / "core"):
                environment.task_protocol_version = TASK_PROTOCOL_VERSION

            # 3. Allocate port (only on first create)
            _touch_progress(environment, "Configuring environment...")
            db_session.add(environment)
            db_session.commit()

            port = self._allocate_port(db_session)
            allocated_port = port
            environment.config["port"] = port
            environment.config["container_name"] = f"agent-{environment.id}"
            flag_modified(environment, "config")
            logger.debug(f"Allocated port {port} for environment {environment.id}")

            # 4. Build (or reuse) shared template image
            _set_status(environment, "building", "Building template image...")
            db_session.add(environment)
            db_session.commit()

            from app.services.environments.template_image_service import template_image_service
            image_tag = await template_image_service.ensure_template_image(environment.env_name)
            logger.info(f"Template image ready: {image_tag}")

            # 5. Update configuration files (auth token, compose, env)
            _touch_progress(environment, "Configuring environment...")
            db_session.add(environment)
            db_session.commit()

            self._update_environment_config(
                db_session, instance_dir, environment, agent,
                anthropic_api_key, minimax_api_key,
                openai_compatible_api_key, openai_compatible_base_url, openai_compatible_model,
                openai_api_key=openai_api_key,
                google_api_key=google_api_key,
                image_tag=image_tag,
            )

            # Update environment status
            _set_status(environment, "stopped", "Environment ready")
            db_session.add(environment)
            db_session.commit()

            return True

        except Exception as e:
            # Update status to error with detailed message. When the row was
            # deleted mid-build the failure IS that delete (the step's commit
            # matched no row), so recording it can fail too; the caller's tail
            # (``EnvironmentService._discard_if_deleted_during_build``) removes
            # what the build left.
            try:
                if not db_session.is_active:
                    db_session.rollback()
                _set_status(environment, "error", f"Failed to create environment: {str(e)}")
                db_session.add(environment)
                db_session.commit()
            except Exception as status_error:
                db_session.rollback()
                # The row is gone with the port it would have recorded; free
                # it here, since ``discard_instance`` cannot know it.
                if allocated_port is not None:
                    self._allocated_ports.discard(allocated_port)
                logger.warning(
                    f"Could not record the build failure of environment {env_id} "
                    f"(deleted meanwhile?): {status_error}"
                )
            logger.error(f"Failed to create environment {env_id}: {e}")
            raise

    async def _sync_dynamic_data(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent
    ):
        """
        Sync dynamic agent data to running container.

        DYNAMIC DATA (synced every time on activation/up):
        - Agent prompts (workflow, entrypoint)
        - Credentials files
        - Plugins configuration
        - Handover configuration

        This should be called every time container becomes running:
        - After container starts (new or existing)
        - After backend updates (even if container was already running)

        Note: Handover config sync is critical for cloned agents to ensure
        they get empty handover config (queried from DB) instead of stale
        parent config that may have been copied during workspace copy.

        Args:
            db_session: Database session
            environment: Environment instance
            agent: Agent instance
        """
        adapter = self.get_adapter(environment)

        # Reconcile prompts between DB and env (three-way merge — never blindly
        # overwrites either side, so an edit made inside the env via cinna-cli
        # survives a restart instead of being clobbered). Covers all three
        # prompts including refiner_prompt.
        _touch_progress(environment, "Syncing agent prompts...")
        db_session.add(environment)
        db_session.commit()

        from app.services.environments.environment_service import EnvironmentService
        await EnvironmentService.reconcile_agent_prompts(
            db_session, environment, agent
        )

        # Refresh the pull-only caches (STATUS.md, CLI_COMMANDS.yaml, skills/,
        # docs/AGENT_DETAILS.*) so they are current at activation rather than
        # waiting for the first action. Each is best-effort and env→DB only — a
        # failed pull must never block env start.
        from app.services.agents.agent_details.cache import AgentDetailsCacheService
        from app.services.agents.agent_skills_service import AgentSkillsService
        from app.services.agents.agent_status_service import AgentStatusService
        from app.services.agents.cli_commands_service import CLICommandsService
        try:
            await AgentStatusService.refresh_after_action(
                environment, db_session=db_session, force=True
            )
        except Exception as e:
            logger.debug(f"Status refresh during start sweep failed for env {environment.id}: {e}")
        try:
            await CLICommandsService.refresh_after_action(
                environment, db_session=db_session, force=True
            )
        except Exception as e:
            logger.debug(f"CLI commands refresh during start sweep failed for env {environment.id}: {e}")
        try:
            await AgentSkillsService.refresh_after_action(
                environment, db_session=db_session, force=True
            )
        except Exception as e:
            logger.debug(f"Skills refresh during start sweep failed for env {environment.id}: {e}")
        # Never raises; failures are logged by the cache service at warning.
        await AgentDetailsCacheService.refresh_after_action(
            environment, db_session=db_session, force=True
        )

        # Sync credentials to environment
        _touch_progress(environment, "Syncing credentials...")
        db_session.add(environment)
        db_session.commit()

        from app.services.credentials.credentials_service import CredentialsService
        # Refreshes expiring OAuth tokens first; a refresh failure never raises
        # (and never enters critical state) — only set_credentials below can.
        # Not cancellable: a provider that rotates refresh tokens may already have
        # issued one that is not stored yet.
        with no_cancel(environment.id):
            credentials_data = await CredentialsService.prepare_fresh_credentials_for_environment(
                session=db_session,
                agent_id=agent.id
            )
        try:
            await adapter.set_credentials(credentials_data)
        except Exception as e:
            # SANITIZE: log only the failure type/transport reason, NEVER the
            # credential payload. set_credentials raises HTTP/transport errors,
            # not the secrets themselves, but we still scrub to the type + str.
            sanitized = f"{type(e).__name__}: {e}"
            if await self._container_alive_else_raise(adapter, e):
                await self._enter_critical_state(
                    db_session,
                    environment,
                    agent,
                    cause="credential_sync_failed",
                    summary="Failed to sync credentials to the environment",
                    detail=sanitized,
                    action="credential_sync",
                )

        # Sync plugins to environment
        _touch_progress(environment, "Syncing plugins...")
        db_session.add(environment)
        db_session.commit()

        plugin_results = await self._sync_plugins_to_environment(
            db_session, environment, agent
        )
        # Surface any per-plugin install failures (non-blocking): live amber
        # banner via realtime event + email to the agent owner. Best-effort —
        # surfacing must never break env start.
        await self._surface_plugin_failures(
            db_session, environment, agent, plugin_results
        )

        # Sync handover configuration to environment
        # This ensures cloned agents get empty handover config (not stale parent config)
        # and all agents have current handover state on activation
        _touch_progress(environment, "Syncing handover configuration...")
        db_session.add(environment)
        db_session.commit()

        from app.services.agents.agent_service import AgentService
        await AgentService.sync_agent_handover_config(db_session, agent.id)

        # Sync the per-mode MCP-provider server manifest (RD-5 baseline). This
        # injects credential-derived remote MCP servers into the SDK runtime
        # config; it runs after credential sync because the manifest is built
        # from the same mcp_provider credentials. Non-blocking.
        _touch_progress(environment, "Syncing MCP providers...")
        db_session.add(environment)
        db_session.commit()
        await self._sync_mcp_servers_to_environment(db_session, environment, agent)

    async def _sync_mcp_servers_to_environment(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
    ) -> None:
        """
        Build and push the per-mode MCP-provider server manifest to an env.

        Collects the agent's ``mcp_provider`` credentials into a per-mode
        manifest (``conversation`` / ``building``) via
        ``CredentialsService.collect_mcp_provider_manifest`` (which applies the
        RD-4 container-URL rewrite) and pushes it to the env-core
        ``POST /config/mcp-servers`` route. The env-core persists it as the
        ``user_mcp.json`` baseline; the next session merges it into the SDK
        runtime config.

        MCP-provider sync must never block env start: a transport/endpoint error
        is logged and swallowed.
        """
        from app.services.credentials.credentials_service import CredentialsService

        adapter = self.get_adapter(environment)
        manifest = {
            "conversation": CredentialsService.collect_mcp_provider_manifest(
                session=db_session, agent_id=agent.id, mode="conversation"
            ),
            "building": CredentialsService.collect_mcp_provider_manifest(
                session=db_session, agent_id=agent.id, mode="building"
            ),
        }
        try:
            await adapter.set_mcp_servers(manifest)
        except Exception as e:
            logger.warning(
                f"MCP-provider sync to environment {environment.id} failed "
                f"(non-blocking): {e}"
            )

    async def _sync_plugins_to_environment(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent
    ) -> list[dict]:
        """
        Push the plugin manifest and run the container install routine.

        Builds the manifest (git coordinates + per-mode flags, no file bytes)
        and hands it to the adapter, which writes ``manifest.json``, fetches /
        ensures plugin files at the pinned ref, regenerates ``settings.json``,
        and returns a per-plugin install result list.

        Args:
            db_session: Database session
            environment: Environment instance
            agent: Agent instance

        Returns:
            Per-plugin install result dicts (collected for surfacing). Empty
            list on transport failure (logged; never blocks env start).
        """
        from app.services.plugins.llm_plugin_service import LLMPluginService

        adapter = self.get_adapter(environment)

        # Get allowed_tools from agent SDK config (pass-through into manifest).
        allowed_tools = None
        if agent.agent_sdk_config:
            allowed_tools = agent.agent_sdk_config.get("allowed_tools", [])

        manifest = LLMPluginService.build_plugin_manifest(
            session=db_session,
            agent_id=agent.id,
            allowed_tools=allowed_tools,
        )

        try:
            results = await adapter.set_plugins(manifest)
            if not isinstance(results, list):
                results = []

            failures = [r for r in results if r.get("status") == "failed"]
            if failures:
                logger.warning(
                    f"Plugin install reported {len(failures)} failure(s) for env "
                    f"{environment.id}: "
                    + ", ".join(
                        f"{r.get('marketplace_name')}/{r.get('plugin_name')}" for r in failures
                    )
                )
            return results
        except Exception as e:
            # Plugin sync must never block env start / setup; per-plugin failures
            # are returned as results (surfaced in Phase 2). A transport/endpoint
            # error is logged and swallowed here.
            logger.warning(
                f"Plugin sync to environment {environment.id} failed (non-blocking): {e}"
            )
            return []

    async def _surface_plugin_failures(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        plugin_results: list[dict],
    ) -> None:
        """Surface per-plugin install failures non-blockingly.

        On start / rebuild, if any plugin failed to install in the container:
          1. Emit a ``PLUGIN_SYNC_WARNING`` realtime event to the agent owner so
             the plugins tab shows a live amber banner + invalidates its query.
          2. Send a ``PLUGIN_SYNC_FAILED`` system notification (email) to the
             owner, deduped per environment by the notification throttle.

        Entirely best-effort: every failure here is logged and swallowed so it
        can never break env start.
        """
        try:
            failures = [
                r for r in (plugin_results or []) if r.get("status") == "failed"
            ]
            if not failures:
                return

            # Compact, secret-free failure payload (never log/transmit file content).
            failure_payload = [
                {
                    "marketplace_name": r.get("marketplace_name", ""),
                    "plugin_name": r.get("plugin_name", ""),
                    "source": r.get("source", "marketplace"),
                    "error_message": r.get("error_message"),
                }
                for r in failures
            ]
            instance_name = environment.instance_name or str(environment.id)

            # 1) Realtime event → live amber banner (mirror model-health/agent-api).
            try:
                from app.models.events.event import EventType
                from app.services.events.event_service import event_service

                await event_service.emit_event(
                    event_type=EventType.PLUGIN_SYNC_WARNING,
                    model_id=agent.id,
                    user_id=agent.owner_id,
                    meta={
                        "agent_id": str(agent.id),
                        "environment_id": str(environment.id),
                        "instance_name": instance_name,
                        "failures": failure_payload,
                    },
                )
            except Exception as e:
                logger.debug(f"Failed to emit PLUGIN_SYNC_WARNING: {e}")

            # 2) System notification (email) → agent owner, deduped per env.
            try:
                from app.core.config import settings
                from app.services.notifications.notification_catalog import (
                    NotificationType,
                )
                from app.services.notifications.notification_service import (
                    SystemNotificationService,
                )

                detail = "; ".join(
                    f"{f['marketplace_name']}/{f['plugin_name']}"
                    + (f": {f['error_message']}" if f.get("error_message") else "")
                    for f in failure_payload
                ) or "One or more plugins failed to install."

                await SystemNotificationService.notify(
                    db_session,
                    user_id=agent.owner_id,
                    notification_type=NotificationType.PLUGIN_SYNC_FAILED,
                    context={
                        "project_name": settings.PROJECT_NAME,
                        "agent_name": agent.name or "your agent",
                        "instance_name": instance_name,
                        "environment_id": str(environment.id),
                        "detail": detail,
                        "link": f"{settings.FRONTEND_HOST}/agent/{agent.id}",
                    },
                )
            except Exception as e:
                logger.debug(f"Failed to dispatch PLUGIN_SYNC_FAILED notification: {e}")
        except Exception as e:
            logger.debug(f"Plugin failure surfacing failed for env {environment.id}: {e}")

    async def _container_alive_else_raise(
        self,
        adapter: EnvironmentAdapter,
        original_exc: Exception,
    ) -> bool:
        """Probe whether the container is still alive after a setup step raised.

        Returns ``True`` if the container is up (caller should enter critical
        state and continue). Re-raises ``original_exc`` if the container is gone
        OR the probe itself errors — failing safe toward the existing offline
        ``status="error"`` path rather than masking a dead container as merely
        "critical".
        """
        try:
            alive = await adapter.is_container_running()
        except Exception as probe_exc:
            logger.warning(
                f"Container liveness probe failed after a setup step error "
                f"({type(probe_exc).__name__}); treating as offline."
            )
            raise original_exc
        if not alive:
            raise original_exc
        return True

    async def _emit_critical_state_event(
        self,
        environment: AgentEnvironment,
        agent: Agent,
        *,
        critical_state: bool,
        cause: str | None,
        summary: str | None,
    ) -> None:
        """Emit ENVIRONMENT_CRITICAL_STATE_CHANGED (best-effort, never raises)."""
        try:
            from app.services.events.event_service import event_service
            from app.models.events.event import EventType

            await event_service.emit_event(
                event_type=EventType.ENVIRONMENT_CRITICAL_STATE_CHANGED,
                model_id=environment.id,
                user_id=agent.owner_id,
                meta={
                    "environment_id": str(environment.id),
                    "agent_id": str(agent.id),
                    "instance_name": environment.instance_name,
                    "critical_state": critical_state,
                    "cause": cause,
                    "summary": summary,
                },
            )
        except Exception as e:
            logger.debug(
                f"Failed to emit ENVIRONMENT_CRITICAL_STATE_CHANGED for env "
                f"{environment.id}: {e}"
            )

    async def _enter_critical_state(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        *,
        cause: str,
        summary: str,
        detail: str | None = None,
        action: str = "provisioning",
    ) -> None:
        """Enter (or refresh) critical state for a running-but-degraded env.

        The container is alive — status STAYS "running" so sessions/chat/terminals
        keep working. Records a full-detail action-log row, sets the persisted
        critical columns (stamping ``critical_since`` only on the False→True
        transition), emits the realtime event, and dispatches the owner email
        once per transition. Best-effort throughout: a notification/action-log
        failure must never abort the lifecycle.

        ``detail`` is operational text only — callers must already have stripped
        any secret/credential payload before passing it here.
        """
        was_critical = bool(environment.critical_state)
        env_key = str(environment.id)

        # 1) Record the full-detail action-log row (best-effort, own session).
        EnvAuditWriter.record_step(
            environment_id=environment.id,
            agent_id=agent.id,
            action=action,
            status="error",
            cause=cause,
            summary=summary,
            detail=detail,
        )

        # 2) Set the persisted critical columns. status STAYS "running".
        environment.critical_state = True
        environment.critical_cause = cause
        if not was_critical:
            environment.critical_since = datetime.now(UTC)
        _touch_progress(environment, f"Running, but setup incomplete: {summary}")
        db_session.add(environment)
        db_session.commit()

        # 3) Realtime event so the env card updates live.
        await self._emit_critical_state_event(
            environment,
            agent,
            critical_state=True,
            cause=cause,
            summary=summary,
        )

        # 4) Transition-gated owner email (fire-once per transition).
        if env_key in _critical_warned_env_ids:
            return
        _critical_warned_env_ids.add(env_key)
        try:
            from app.services.notifications.notification_catalog import (
                NotificationType,
            )
            from app.services.notifications.notification_service import (
                SystemNotificationService,
            )

            await SystemNotificationService.notify(
                db_session,
                user_id=agent.owner_id,
                notification_type=NotificationType.ENVIRONMENT_CRITICAL,
                context={
                    "project_name": settings.PROJECT_NAME,
                    "agent_name": agent.name or "your agent",
                    "instance_name": environment.instance_name or env_key,
                    "environment_id": env_key,
                    "reason": summary,
                    "detail": summary,
                    "link": f"{settings.FRONTEND_HOST}/agent/{agent.id}",
                },
            )
        except Exception as e:
            logger.debug(
                f"Failed to dispatch ENVIRONMENT_CRITICAL notification for env "
                f"{environment.id}: {e}"
            )

    async def _clear_critical_state(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        *,
        action: str = "provisioning",
        summary: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Clear critical state after a subsequent successful setup.

        Records a ``success`` action-log row, clears the persisted critical
        columns, restores a normal status_message, emits the realtime event, and
        discards the env from the transition set so a future re-failure re-emails.
        Best-effort throughout.
        """
        if not environment.critical_state:
            return

        EnvAuditWriter.record_step(
            environment_id=environment.id,
            agent_id=agent.id,
            action=action,
            status="success",
            summary=summary or "Environment setup completed; critical state cleared",
            detail=detail,
        )

        environment.critical_state = False
        environment.critical_cause = None
        environment.critical_since = None
        _touch_progress(environment, "Environment is running")
        db_session.add(environment)
        db_session.commit()

        _critical_warned_env_ids.discard(str(environment.id))

        await self._emit_critical_state_event(
            environment,
            agent,
            critical_state=False,
            cause=None,
            summary=summary,
        )

    async def _record_setup_action_log(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        *,
        action: str,
        status: str,
        summary: str,
        detail: str | None = None,
    ) -> None:
        """Record a non-error workspace-setup action-log row (best-effort)."""
        EnvAuditWriter.record_step(
            environment_id=environment.id,
            agent_id=agent.id,
            action=action,
            status=status,
            summary=summary,
            detail=detail,
        )

    async def _run_setup_install_step(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        adapter: EnvironmentAdapter,
        *,
        progress: str,
        install: Callable[..., Awaitable[bool]],
        cause: str,
        summary: str,
        action: str,
    ) -> bool:
        """Run one package install step; return whether it succeeded.

        A failure while the container is alive enters critical state (the env
        stays usable); a failure with the container gone re-raises to the
        offline ``status="error"`` path.
        """
        _touch_progress(environment, progress)
        db_session.add(environment)
        db_session.commit()

        try:
            await install(timeout=settings.WORKSPACE_SETUP_STEP_TIMEOUT_SECONDS)
            return True
        except Exception as e:
            if await self._container_alive_else_raise(adapter, e):
                await self._enter_critical_state(
                    db_session,
                    environment,
                    agent,
                    cause=cause,
                    summary=summary,
                    detail=str(e),
                    action=action,
                )
            return False

    async def _run_setup_script_step(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        adapter: EnvironmentAdapter,
        *,
        reason: str,
    ) -> bool | None:
        """Run ``agent_env_setup.sh``; True/False for success/failure, None if absent."""
        step_timeout = settings.WORKSPACE_SETUP_STEP_TIMEOUT_SECONDS
        _touch_progress(environment, f"Running {AGENT_ENV_SETUP_SCRIPT}...")
        db_session.add(environment)
        db_session.commit()

        started = time.monotonic()
        try:
            result = await adapter.run_workspace_setup_script(
                reason=reason, timeout=step_timeout
            )
        except Exception as e:
            exec_error: Exception | None = e
            result = None
        else:
            if result is None:
                return None
            exec_error = (
                Exception(f"Could not run {AGENT_ENV_SETUP_SCRIPT} in container: {result.stderr}")
                if result.exec_failed
                else None
            )
        elapsed = time.monotonic() - started

        if exec_error is not None:
            if await self._container_alive_else_raise(adapter, exec_error):
                await self._enter_critical_state(
                    db_session,
                    environment,
                    agent,
                    cause="setup_script_failed",
                    summary=f"Could not run {AGENT_ENV_SETUP_SCRIPT}",
                    detail=str(exec_error),
                    action="workspace_setup_script",
                )
            return False

        detail = tail_output(result.stdout, script=True)
        if result.exit_code != 0:
            if result.exit_code == 124:
                summary = f"{AGENT_ENV_SETUP_SCRIPT} timed out after {step_timeout} s"
            elif result.exit_code == 137:
                summary = (
                    f"{AGENT_ENV_SETUP_SCRIPT} timed out or was killed (exit 137) "
                    f"after {step_timeout} s"
                )
            else:
                summary = f"{AGENT_ENV_SETUP_SCRIPT} exited with code {result.exit_code}"
            await self._enter_critical_state(
                db_session,
                environment,
                agent,
                cause="setup_script_failed",
                summary=summary,
                detail=detail,
                action="workspace_setup_script",
            )
            return False

        await self._record_setup_action_log(
            db_session,
            environment,
            agent,
            action="workspace_setup_script",
            status="success",
            summary=f"{AGENT_ENV_SETUP_SCRIPT} completed in {round(elapsed)}s",
            detail=detail,
        )
        return True

    async def _ensure_workspace_setup(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        *,
        force: bool,
        reason: str,
    ) -> None:
        """Apply the workspace setup inputs to the container when needed.

        Steps, in order: system packages (apt), custom packages (pip), then
        ``agent_env_setup.sh``. apt and pip each run regardless of the other;
        the script is skipped when either failed. A step failure on a live
        container enters critical state (through ``self._enter_critical_state``,
        so the start/activate tracking wrappers see it); a failure with the
        container gone re-raises.

        ``force=False`` (existing container) first compares the fingerprint of
        the three input files with the marker stored in the container and
        returns after that single exec when they match; on a mismatch it clears
        the marker before installing. The marker is written only when every
        step succeeded, so a failed run retries on next start.

        ``force=True`` skips the comparison: a new container (from
        ``_setup_new_container``) or an existing one that ``adapter.start()``
        replaced (start/activate compare the container id across ``start()``;
        reason ``new_container``).
        """
        from app.services.environments.workspace_classification import WORKSPACE_ROOT_REL

        adapter = self.get_adapter(environment)
        workspace_dir = self.instances_dir / str(environment.id) / WORKSPACE_ROOT_REL
        fingerprint = await asyncio.to_thread(compute_setup_fingerprint, workspace_dir)

        if not force:
            marker = await adapter.read_setup_marker()
            if marker == fingerprint:
                logger.info(f"Workspace setup up to date for environment {environment.id}")
                return
            logger.info(
                f"Workspace setup inputs changed for environment {environment.id} "
                f"(marker={marker or 'none'}); re-running installs"
            )
            # The marker means "the last run with these inputs fully
            # succeeded"; a run that starts installs invalidates it first, so a
            # failed run followed by reverting the inputs cannot match a stale
            # marker and skip setup. Unconditional: a None read may also be a
            # failed exec with a valid marker still in place.
            await adapter.clear_setup_marker()

        ok_apt = await self._run_setup_install_step(
            db_session,
            environment,
            agent,
            adapter,
            progress="Installing system packages...",
            install=adapter.install_system_packages,
            cause="system_package_install_failed",
            summary="Failed to install system packages",
            action="system_package_install",
        )
        ok_pip = await self._run_setup_install_step(
            db_session,
            environment,
            agent,
            adapter,
            progress="Installing custom packages...",
            install=adapter.install_custom_packages,
            cause="package_install_failed",
            summary="Failed to install custom packages",
            action="package_install",
        )

        if ok_apt and ok_pip:
            script_outcome = await self._run_setup_script_step(
                db_session, environment, agent, adapter, reason=reason
            )
        else:
            script_outcome = False
            script_present = await asyncio.to_thread(
                setup_input_present, workspace_dir, AGENT_ENV_SETUP_SCRIPT
            )
            if script_present:
                await self._record_setup_action_log(
                    db_session,
                    environment,
                    agent,
                    action="workspace_setup_script",
                    status="skipped",
                    summary="Skipped: an earlier install step failed",
                )

        if not (ok_apt and ok_pip and script_outcome is not False):
            return

        try:
            await adapter.write_setup_marker(fingerprint)
        except Exception as e:
            logger.warning(
                f"Failed to write workspace setup marker for environment "
                f"{environment.id}; setup will re-run on next start: {e}"
            )

        script_label = "script ok" if script_outcome else "no script"
        await self._record_setup_action_log(
            db_session,
            environment,
            agent,
            action="workspace_setup",
            status="success",
            summary=f"Workspace setup ran ({reason}): apt ok, pip ok, {script_label}",
        )

    @staticmethod
    def _container_replaced(
        environment: AgentEnvironment,
        id_before: str | None,
        id_after: str | None,
    ) -> bool:
        """True when ``adapter.start()`` did not keep the container it found.

        ``docker compose up`` recreates a container whose image or compose
        config changed (rebuild, image-tag change, AI key or model change), and
        ``adapter.start()`` recreates a stopped one whose Docker network was
        deleted and created again (main compose project down/up), so an
        "existing" container can come back as a new one without the state
        installed in it. The rotated auth token no longer forces this: it is
        delivered through the mounted ``runtime_secrets`` file, and the
        compose file stays byte-identical across a plain stop/start. An
        unknown id on either side counts as replaced.
        """
        if id_before is not None and id_before == id_after:
            return False
        logger.info(
            f"Container replaced on start for environment {environment.id} "
            f"({id_before} -> {id_after}); running full workspace setup"
        )
        return True

    async def _setup_new_container(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent
    ):
        """
        Setup operations for NEW container only.

        CONTAINER SETUP (only when container is newly created):
        - Workspace setup, forced: system packages (workspace_system_packages.txt),
          custom Python packages (workspace_requirements.txt), then
          agent_env_setup.sh (see ``_ensure_workspace_setup``)
        - Plugins and the prompt-sync baseline

        Existing containers do not come here; start/activate call
        ``_ensure_workspace_setup(force=False)``, which re-runs the workspace
        setup only when its input files changed, or ``force=True`` (reason
        ``new_container``) when ``adapter.start()`` replaced the container.
        Plugins and the prompt reconcile are not re-run in that case.

        Args:
            db_session: Database session
            environment: Environment instance
            agent: Agent instance
        """
        await self._ensure_workspace_setup(
            db_session,
            environment,
            agent,
            force=True,
            reason=SETUP_REASON_NEW_CONTAINER,
        )

        # Install plugins the same way libraries are installed: declaratively,
        # from the workspace manifest, by the container itself. For a rebuilt
        # container the persisted manifest + most files survive, so this is an
        # idempotent ensure/heal step (re-fetches missing/partial plugin trees).
        # The manifest is rebuilt from DB here so a fresh container also gets a
        # correct manifest before the dynamic-data sync runs. Non-blocking.
        _touch_progress(environment, "Installing plugins...")
        db_session.add(environment)
        db_session.commit()

        await self._sync_plugins_to_environment(db_session, environment, agent)

        # Seed the prompt-sync baselines for this brand-new container: the DB is
        # authoritative at first setup, so push DB prompts and initialise the
        # per-environment baseline hashes. Subsequent reconciles are full
        # three-way. Best-effort — reconcile never raises into the lifecycle.
        from app.services.environments.environment_service import EnvironmentService
        await EnvironmentService.reconcile_agent_prompts(
            db_session, environment, agent, prefer="db"
        )

        logger.debug(f"New container setup completed for environment {environment.id}")

    @asynccontextmanager
    async def exclusive(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        kind: HolderKind,
        on_busy: OnBusy = "wait",
        *,
        queued: Holder | None = None,
    ) -> AsyncIterator[Holder | None]:
        """Hold the environment's lock (see ``bring_up_lock``) with a fresh row.

        Inside the block ``environment`` shows the row as the previous holder
        left it (status, rotated auth token). The caller's pending changes are
        committed first, so the wait holds no open transaction. Yields the
        holder (None only for a delete during the creation).

        A user's stop, suspend or delete (``on_busy="cancel"``) also sets the chat
        sessions idle that were waiting for a bring-up when it was requested,
        unless they got another message since. Their messages stay pending and
        go out with the next one. Sessions parked later stay parked: after the
        block, a stop or suspend calls ``resume_parked_sessions``.

        The lock is not re-entrant: nothing awaited inside the block may call a
        public lifecycle method for the same environment; use the
        ``_..._locked`` ones. Event handlers are safe, they run as separate
        tasks.
        """
        from app.services.sessions.session_service import SessionService

        env_id = environment.id
        db_session.add(environment)
        parked: dict[UUID, int] = {}
        if on_busy == "cancel" and kind in ENDING_KINDS:
            # Read now: a message sent later waits for a bring-up after this one.
            parked = SessionService.parked_sessions(db_session, env_id)
        db_session.commit()
        async with bring_up_lock(env_id, kind, on_busy, queued=queued) as held:
            try:
                db_session.refresh(environment)
            except InvalidRequestError as e:
                from app.services.environments.environment_service import (
                    EnvironmentNotFoundError,
                )

                raise EnvironmentNotFoundError(
                    f"Environment {env_id} was deleted meanwhile"
                ) from e
            if parked:
                await SessionService.unpark_sessions(db_session, parked)
            if held is not None and not held.switching:
                self._settle_switch_before(db_session, environment, held)
            yield held

    @staticmethod
    def _settle_switch_before(
        db_session: Session, environment: AgentEnvironment, holder: Holder
    ) -> None:
        """Deal with an ended switch to the environment before bringing it up.

        Raises:
            BringUpCancelled: the request waited for the switch, and messages go to
                another environment now. They are sent on there.
        """
        if holder.met_switch and holder.kind in BRING_UP_KINDS:
            agent = db_session.get(Agent, environment.agent_id, populate_existing=True)
            if agent is not None and agent.active_environment_id != environment.id:
                from app.services.sessions.session_service import SessionService

                SessionService.resume_parked_sessions(db_session, environment.id)
                raise BringUpCancelled(holder.kind, "switch", queued=True)
        if holder.kind in (*BRING_UP_KINDS, "rebuild") and (
            environment.config or {}
        ).get(PENDING_KEY):
            # From here on it may hold work of its own: a later start of the
            # backend must not point the agent away from it.
            set_pending(environment, False)
            db_session.add(environment)
            db_session.commit()

    async def _run_bring_up[T](
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        holder: Holder,
        operation: Coroutine[Any, Any, T],
        *,
        emit_failure: bool = False,
    ) -> T:
        """Run a start, wake, restart or rebuild so that a user can cancel it.

        However (and however often) it is cancelled, the row is settled before
        the lock is released.
        """
        was_critical = bool(environment.critical_state)
        try:
            return await run_cancellable(holder, operation)
        except (asyncio.CancelledError, BringUpCancelled):
            try:
                await run_to_end(
                    self._settle_cancelled(
                        db_session,
                        environment,
                        agent,
                        cancelled_by=holder.cancelled_by,
                        was_critical=was_critical,
                        emit_failure=emit_failure,
                    )
                )
            except Exception:
                logger.exception("Could not settle a cancelled environment operation")
            raise

    async def _settle_cancelled(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        *,
        cancelled_by: HolderKind | None,
        was_critical: bool,
        emit_failure: bool,
    ) -> None:
        """Leave no transitional status behind a cancelled bring-up or rebuild.

        ``stopped``, not ``error``: the next message then starts the environment
        again. With no canceller to take over (``cancelled_by`` None) the
        container is stopped too, otherwise it would run unnoticed: the idle
        check looks at ``running`` rows only.
        """
        db_session.rollback()
        try:
            db_session.refresh(environment)
        except InvalidRequestError:
            return  # deleted meanwhile

        if environment.critical_state and not was_critical:
            await self._clear_critical_state(
                db_session,
                environment,
                agent,
                summary="Setup was cancelled; critical state cleared",
            )
        if environment.status in ("starting", "activating", "rebuilding"):
            operation = "Rebuild" if environment.status == "rebuilding" else "Start"
            _set_status(environment, "stopped", f"{operation} cancelled")
            db_session.add(environment)
            db_session.commit()

        if emit_failure and cancelled_by not in ("rebuild", "restart"):
            from app.services.events.event_service import event_service
            from app.models.events.event import EventType

            await event_service.emit_event(
                event_type=EventType.ENVIRONMENT_ACTIVATION_FAILED,
                model_id=environment.id,
                user_id=agent.owner_id,
                meta={
                    "environment_id": str(environment.id),
                    "agent_id": str(agent.id),
                    "error": "Environment start was cancelled",
                },
            )

        if cancelled_by is None and environment.status == "stopped":
            try:
                # No shorter limit than compose's own: the next start must not
                # meet a container that is still being stopped.
                await self.get_adapter(environment).stop()
            except Exception as e:
                logger.warning(
                    f"Could not stop the container of environment {environment.id} "
                    f"after its bring-up was cancelled: {e!r}"
                )

    async def _is_already_up(self, environment: AgentEnvironment) -> bool:
        """Whether the row says ``running`` and the container has not gone away.

        The row alone is not enough: the container can crash.
        ``get_status()`` returns "stopped" only for an exited or missing
        container; a Docker error (``get_adapter`` also talks to Docker) or a
        failed health check does not justify another bring-up.
        """
        if environment.status != "running":
            return False
        try:
            return await self.get_adapter(environment).get_status() != "stopped"
        except Exception as e:
            logger.warning(
                f"Could not check the container of environment {environment.id}, "
                f"assuming it is up: {e}"
            )
            return True

    @staticmethod
    def _record_use(db_session: Session, environment: AgentEnvironment) -> None:
        """Count a bring-up request as activity.

        Call it while holding the lock: an automatic suspend re-checks the
        activity under the same lock, so it cannot suspend an environment
        between its bring-up and the first request to it.
        """
        environment.last_activity_at = datetime.now(UTC)
        db_session.add(environment)
        db_session.commit()

    async def _announce_reuse(
        self, environment: AgentEnvironment, agent: Agent, emit_events: bool = True
    ) -> bool:
        """Finish a bring-up request that found the environment running.

        Another bring-up got there first. Running it again would rotate the auth
        token (and possibly replace the container) under that caller's stream.

        ENVIRONMENT_ACTIVATED is emitted even if the other bring-up emitted it:
        this caller's session may have been parked as ``pending_stream`` after
        that event was handled. A second drain is harmless, the per-session lock
        in ``process_pending_messages`` serializes it.
        """
        logger.info(f"Environment {environment.id} is already running; skipping bring-up")
        if emit_events:
            from app.services.events.event_service import event_service
            from app.models.events.event import EventType
            await event_service.emit_event(
                event_type=EventType.ENVIRONMENT_ACTIVATED,
                model_id=environment.id,
                user_id=agent.owner_id,
                meta={
                    "environment_id": str(environment.id),
                    "agent_id": str(agent.id),
                    "instance_name": environment.instance_name
                }
            )
        return True

    async def start_environment(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        *,
        reuse_if_running: bool = False,
        switch: WorkspaceSwitch | None = None,
        queued: Holder | None = None,
    ) -> bool:
        """Start the environment (audited ``start``; see the impl).

        Waits for any other holder of the environment's lock. Counts as
        activity; ``_start_environment_locked`` does not.

        Args:
            reuse_if_running: For callers that only need a running environment:
                when another bring-up has already made it ``running`` (and the
                container is still there), return True without a second one.
                Leave False when starting in order to apply changes.
            switch: Take over the agent's current workspace before starting,
                under the same lock (``_take_over_workspace_locked``).
            queued: The request of an enclosing ``queued_bring_up``.

        Returns:
            False if a later switch replaced this one: not started.

        Raises:
            BringUpCancelled: a user's stop, suspend, restart, rebuild or delete
                cancelled it.
            WorkspaceCopyError: ``switch`` could not copy; ``error``, not started.
        """
        async with self.exclusive(
            db_session, environment, "start", queued=queued
        ) as holder:
            reused = reuse_if_running and await self._is_already_up(environment)
            if reused and switch is not None:
                # Copies nothing, as the environment is running.
                await self._take_over_workspace_locked(db_session, environment, switch)
            started = reused or await self._run_bring_up(
                db_session,
                environment,
                agent,
                holder,
                self._start_environment_locked(
                    db_session, environment, agent, switch
                ),
            )
            if switch is not None and not started:
                return False
            self._record_use(db_session, environment)
        if reused:
            return await self._announce_reuse(environment, agent)
        return started

    async def _start_environment_locked(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        switch: WorkspaceSwitch | None = None,
    ) -> bool:
        """``start_environment`` for a caller that holds the lock."""
        if switch is not None:
            # A cancel cannot stop the copying thread; the next operation must
            # not meet it.
            with no_cancel(environment.id):
                if not await self._take_over_workspace_locked(
                    db_session, environment, switch
                ):
                    return False
        async with audited_operation(environment, agent, ACTION_START):
            return await self._start_environment_unaudited(
                db_session, environment, agent
            )

    async def _take_over_workspace_locked(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        switch: WorkspaceSwitch,
    ) -> bool:
        """Make the environment the holder of the agent's current workspace.

        The copy source is chosen here, not at the click: an earlier switch may
        have ended in between. Its lock is not taken. See ``workspace_switch``.

        Nothing is copied over an environment that is current already, nor over
        one that is ``running`` (the click wrote ``starting``, and ``_set_running``
        keeps it): messages may have been processed in it.

        Returns:
            False if a later switch replaced this one.

        Raises:
            WorkspaceCopyError: the old environment is still the current one.
        """
        while switch.is_latest():
            if environment.is_active:
                switch.needs_copy = False
                return True
            source = None
            if environment.status == "running":
                logger.warning(
                    f"Environment {environment.id} came up during the switch to it: "
                    "its workspace is kept, not replaced by the previous one"
                )
            else:
                source = find_source(db_session, switch.agent_id, switch.target_id)
            if source is None:
                hand_over(db_session, None, environment)
                return True

            source_id, source_name = source.id, source.instance_name
            if holder_kind(environment.id) == "start":  # else it is not started
                _set_status(
                    environment,
                    "starting",
                    "Copying workspace from the previous environment...",
                )
                db_session.add(environment)
            db_session.commit()
            # Again: an operation that was running at the click may have written
            # an older ``config`` over it.
            db_session.refresh(environment)
            set_pending(environment, True)
            db_session.add(environment)
            db_session.commit()
            try:
                await self.copy_workspace_between_environments(source, environment)
            except Exception as e:
                message = (
                    f"Could not copy the workspace from '{source_name}', "
                    f"so the switch was not made: {e}"
                )
                logger.error(f"Switch to environment {environment.id}: {message}")
                # First: a message must not start a half-copied environment.
                give_back(db_session, switch)
                await self._stop_unstarted_locked(db_session, environment)
                _set_status(environment, "error", message[:1000])
                db_session.add(environment)
                db_session.commit()
                raise WorkspaceCopyError(message) from e
            source = db_session.get(
                AgentEnvironment, source_id, populate_existing=True
            )
            if switch.is_latest() and (source is None or source.is_active):
                hand_over(db_session, source, environment)
                return True

        if not switch.is_repeated():
            await self._stop_unstarted_locked(db_session, environment)
        return False

    async def _stop_unstarted_locked(
        self, db_session: Session, environment: AgentEnvironment
    ) -> None:
        """Settle the ``starting`` of a click whose start is not going to happen.

        The container may have been running before the click.
        """
        if environment.status != "starting":
            return
        try:
            await self._stop_environment_locked(db_session, environment)
        except Exception as e:
            logger.warning(f"Failed to stop environment {environment.id}: {e}")

    async def take_over_workspace(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        switch: WorkspaceSwitch,
    ) -> None:
        """Make the copy of a switch whose start was cancelled, if it is missing.

        The environment is the active one all the same, so it needs the
        workspace. It is not started. A user's operation does not cancel it.
        """
        async with self.exclusive(
            db_session,
            environment,
            "update",
            queued=Holder("update", switching=True),
        ):
            # A cancel cannot stop the copying thread.
            await run_to_end(
                self._take_over_workspace_locked(db_session, environment, switch)
            )

    async def _start_environment_unaudited(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent
    ) -> bool:
        """
        Start (up) environment container.

        Docker terminology: 'docker-compose up' - creates and starts container

        Process:
        1. Check if container exists
        2. Update configuration files (regenerate auth token, docker-compose.yml, .env)
        3. Start/create container (docker up)
        4. Setup new container if it was just created; for an existing one,
           ``_ensure_workspace_setup``: fingerprint check, or forced
           (reason ``new_container``) when its id changed across ``up``
        5. Sync dynamic data (always)
        6. Update status to 'running'

        Args:
            db_session: Database session
            environment: Environment instance
            agent: Agent instance
        """
        # Update status
        _set_status(environment, "starting", "Checking container state...")
        db_session.add(environment)
        db_session.commit()

        # Emit ENVIRONMENT_ACTIVATING event so frontend can show loading state
        from app.services.events.event_service import event_service
        from app.models.events.event import EventType
        await event_service.emit_event(
            event_type=EventType.ENVIRONMENT_ACTIVATING,
            model_id=environment.id,
            user_id=agent.owner_id,
            meta={
                "environment_id": str(environment.id),
                "agent_id": str(agent.id),
                "instance_name": environment.instance_name
            }
        )
        logger.info(f"Emitted ENVIRONMENT_ACTIVATING event for environment {environment.id}")

        try:
            # Check if container exists
            container_existed = await self._container_exists(environment)
            logger.info(f"Starting environment {environment.id} (container_existed={container_existed})")

            # Get instance directory
            instance_dir = self.instances_dir / str(environment.id)

            # Update configuration files (generates new auth token, docker-compose.yml, .env)
            # This ensures the environment always has a fresh JWT token before starting
            _touch_progress(environment, "Updating configuration files...")
            db_session.add(environment)
            db_session.commit()

            from app.services.environments.template_image_service import template_image_service
            image_tag = await template_image_service.ensure_template_image(environment.env_name)
            # Read before _update_environment_config stamps the new tag.
            image_changed = image_tag != environment.current_image_tag
            if not image_changed and _core_outdated(instance_dir):
                logger.info(
                    f"Environment {environment.id}: instance core lacks agent_token.py; "
                    "replacing core as for an image change"
                )
                image_changed = True
            template_dir = self.templates_dir / environment.env_name
            # One piece for a cancel: the image tag is stamped before the core it
            # needs is replaced.
            with no_cancel(environment.id):
                # Always: the compose template is not part of the image hash, so a
                # compose-only change (e.g. a new env var) must still reach the env.
                await self._overwrite_infra_files(template_dir, instance_dir)

                self._update_environment_config(db_session, instance_dir, environment, agent, image_tag=image_tag)
                db_session.add(environment)  # Save updated config with new auth token
                db_session.commit()

                if image_changed:
                    # Record the new image's baked versions now, so a bring-up that
                    # fails below still shows what the env is on (live wins later).
                    await self._record_image_manifest(
                        db_session, environment, image_tag, image_changed=True
                    )
                    # A new image needs the core (and generated configs) it was
                    # built for; the container is recreated, so set it up as new.
                    _touch_progress(environment, "Template image changed; replacing core files...")
                    db_session.add(environment)
                    db_session.commit()
                    await self._replace_core(db_session, environment, agent, instance_dir, template_dir)
                    container_existed = False

            # Get adapter
            adapter = self.get_adapter(environment)

            # Start container (docker-compose up)
            _touch_progress(environment, "Starting container...")
            db_session.add(environment)
            db_session.commit()

            # Compared after start() to detect a container that `up` replaced.
            container_id_before = await adapter.get_container_id()
            await adapter.start()
            container_id_after = await adapter.get_container_id()

            # Snapshot critical state before setup so we can auto-recover a
            # previously-critical env when this bring-up fully succeeds.
            was_critical_before = bool(environment.critical_state)
            # Track whether any setup step re-entered critical state this run.
            # We cannot rely on environment.critical_state for this because it
            # retains its old value (True) if no step raised and therefore
            # _enter_critical_state was never called — the value is only
            # refreshed by _enter_critical_state (→ True) or _clear_critical_state
            # (→ False). Using a local flag avoids the false-negative where
            # "env was already critical, setup succeeded, flag still True" would
            # suppress the recovery call.
            entered_critical_this_run = False

            # Monkey-patch _enter_critical_state on this call only so it also
            # flips the local flag. Store original, wrap it, restore after.
            _orig_enter = self._enter_critical_state

            async def _tracked_enter(*args, **kwargs):
                nonlocal entered_critical_this_run
                entered_critical_this_run = True
                return await _orig_enter(*args, **kwargs)

            self._enter_critical_state = _tracked_enter

            try:
                # Setup new container if it was just created
                if not container_existed:
                    logger.info(f"Setting up new container for environment {environment.id}")
                    await self._setup_new_container(db_session, environment, agent)
                else:
                    # Existing container: fingerprint check, unless start()
                    # replaced it (its installs are gone) -> forced setup.
                    replaced = self._container_replaced(
                        environment, container_id_before, container_id_after
                    )
                    await self._ensure_workspace_setup(
                        db_session,
                        environment,
                        agent,
                        force=replaced,
                        reason=SETUP_REASON_NEW_CONTAINER if replaced else SETUP_REASON_FILES_CHANGED,
                    )

                # Always sync dynamic data
                await self._sync_dynamic_data(db_session, environment, agent)
            finally:
                self._enter_critical_state = _orig_enter

            # If the env was critical and no step this run re-entered critical
            # state, the issue is resolved — clear the flag and record recovery.
            if was_critical_before and not entered_critical_this_run:
                await self._clear_critical_state(db_session, environment, agent)

            await self._record_runtime_manifest(db_session, environment)

            # Update status
            _set_running(environment, "Environment is running")
            environment.last_health_check = datetime.now(UTC)
            db_session.add(environment)
            db_session.commit()

            # Emit ENVIRONMENT_ACTIVATED event to process any pending sessions
            # This is critical for handovers that occur while environment is building/starting
            from app.services.events.event_service import event_service
            from app.models.events.event import EventType
            await event_service.emit_event(
                event_type=EventType.ENVIRONMENT_ACTIVATED,
                model_id=environment.id,
                user_id=agent.owner_id,
                meta={
                    "environment_id": str(environment.id),
                    "agent_id": str(agent.id),
                    "instance_name": environment.instance_name
                }
            )
            logger.info(f"Emitted ENVIRONMENT_ACTIVATED event for environment {environment.id}")

            return True

        except Exception as e:
            # Update status to error
            _set_status(environment, "error", f"Failed to start environment: {str(e)}")
            environment.config["last_error"] = str(e)
            flag_modified(environment, "config")
            db_session.add(environment)
            db_session.commit()
            raise

    async def stop_environment(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        *,
        only_if_running: bool = False,
        still_wanted: Callable[[], bool] | None = None,
        on_busy: OnBusy = "wait",
    ) -> bool:
        """Stop the environment (audited ``stop``; see the impl).

        Args:
            only_if_running: Leave an environment alone that is not ``running``
                once the lock is ours.
            still_wanted: Asked once the lock is ours; False leaves the
                environment alone.
            on_busy: ``cancel`` for a user's own stop: it cancels a running
                bring-up or rebuild instead of waiting for it.

        Returns:
            True if stopped, False if there was nothing to do.
        """
        env_id = environment.id
        async with self.exclusive(db_session, environment, "stop", on_busy):
            if only_if_running and environment.status != "running":
                return False
            if still_wanted is not None and not still_wanted():
                return False
            stopped = await self._stop_environment_locked(db_session, environment)
        if on_busy == "cancel":
            self._resume_sessions_parked_meanwhile(db_session, env_id)
        return stopped

    @staticmethod
    def _resume_sessions_parked_meanwhile(db_session: Session, env_id: UUID) -> None:
        """Bring the environment up again for messages sent during a user's stop.

        They were parked behind the bring-up that the stop cancelled, so nothing
        else delivers them. Call it after the lock is released.
        """
        from app.services.sessions.session_service import SessionService

        SessionService.resume_parked_sessions(db_session, env_id)

    async def _stop_environment_locked(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        update_status: bool = True
    ) -> bool:
        """``stop_environment`` for a caller that holds the lock.

        Once begun it runs to its end, even if the calling task is cancelled.
        """
        async with audited_operation(environment, None, ACTION_STOP):
            return await run_to_end(
                self._stop_environment_unaudited(
                    db_session, environment, update_status=update_status
                )
            )

    async def _stop_environment_unaudited(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        update_status: bool = True
    ) -> bool:
        """
        Stop environment container (keeps container).

        Docker terminology: 'docker-compose stop' - stops container but keeps it

        The container can be quickly restarted later without rebuilding.

        Args:
            db_session: Database session
            environment: Environment instance
            update_status: When True (default) persist ``status="stopped"``
                before the container stops: until it exits it still answers
                health checks, so a request that read ``running`` would be sent
                to a dying container. Not written again afterwards, so it cannot
                overwrite the status of a later operation. The rebuild path
                passes ``False`` so the in-progress ``"rebuilding"`` status is not clobbered — otherwise a
                status poll landing during the rebuild window would flip the UI to
                "stopped" until the env comes back online. The error path still
                stamps ``"error"`` regardless of this flag.

        Returns:
            True if successful
        """
        try:
            logger.info(f"Stopping environment {environment.id}")
            if update_status:
                _set_status(environment, "stopped", "Environment stopped")
                db_session.add(environment)
                db_session.commit()

            adapter = self.get_adapter(environment)
            await adapter.stop()

            logger.info(f"Environment {environment.id} stopped successfully")
            return True
        except Exception as e:
            _set_status(environment, "error", f"Failed to stop environment: {str(e)}")
            environment.config["last_error"] = str(e)
            flag_modified(environment, "config")
            db_session.add(environment)
            db_session.commit()
            logger.error(f"Failed to stop environment {environment.id}: {e}")
            raise

    async def suspend_environment(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        *,
        still_due: Callable[[AgentEnvironment], bool] | None = None,
    ) -> bool:
        """Suspend the environment (audited ``suspend``; see the impl).

        Args:
            still_due: Required for every automatic suspend. The suspend then
                never waits for the environment's lock, and happens only if the
                refreshed row is ``running``, ``still_due`` accepts it and no
                CLI request holds the environment (``use_holds``).
                Without it this is a user's own suspend, which cancels a running
                bring-up or rebuild and ignores holds.

        Returns:
            True if suspended, False if it was no longer due (nothing written,
            no audit row).

        Raises:
            EnvironmentBusy: another operation holds the environment (for a
                user's suspend: one that cannot be cancelled).
        """
        env_id = environment.id
        if still_due is not None:
            async with self.exclusive(db_session, environment, "suspend", "skip"):
                with claim_suspend(env_id, automatic=True) as claimed:
                    if not claimed:
                        return False
                    # Again, after the claim: a CLI request may have begun and
                    # ended since ``exclusive`` read the row.
                    db_session.refresh(environment)
                    if environment.status != "running" or not still_due(environment):
                        return False
                    return await self._suspend_environment_locked(
                        db_session, environment
                    )
        # Claimed before the wait for the lock: a command that arrives meanwhile
        # would still read ``running`` and die halfway.
        with claim_suspend(env_id, automatic=False):
            async with self.exclusive(db_session, environment, "suspend", "cancel"):
                suspended = await self._suspend_environment_locked(
                    db_session, environment
                )
        self._resume_sessions_parked_meanwhile(db_session, env_id)
        return suspended

    async def _suspend_environment_locked(
        self,
        db_session: Session,
        environment: AgentEnvironment
    ) -> bool:
        """``suspend_environment`` for a caller that holds the lock.

        Once begun it runs to its end, even if the calling task is cancelled.
        """
        async with audited_operation(environment, None, ACTION_SUSPEND):
            return await run_to_end(
                self._suspend_environment_unaudited(db_session, environment)
            )

    async def _suspend_environment_unaudited(
        self,
        db_session: Session,
        environment: AgentEnvironment
    ) -> bool:
        """
        Suspend environment container to save resources.

        Docker terminology: 'docker-compose stop' - stops container but keeps it

        This stops the container but keeps the status as 'suspended' instead of 'stopped',
        indicating it will be automatically reactivated when needed.
        The container can be quickly restarted without rebuilding.

        The status is written before the container stops and not again after it,
        for the reasons given in ``_stop_environment_unaudited``.

        Args:
            db_session: Database session
            environment: Environment instance

        Returns:
            True if suspension successful
        """
        try:
            logger.info(f"Suspending environment {environment.id}")
            _set_status(environment, "suspended", "Environment suspended due to inactivity")
            db_session.add(environment)
            db_session.commit()

            adapter = self.get_adapter(environment)
            await adapter.stop()

            logger.info(f"Environment {environment.id} suspended successfully")
            return True

        except Exception as e:
            _set_status(environment, "error", f"Failed to suspend environment: {str(e)}")
            environment.config["last_error"] = str(e)
            flag_modified(environment, "config")
            db_session.add(environment)
            db_session.commit()
            logger.error(f"Failed to suspend environment {environment.id}: {e}")
            raise

    async def activate_suspended_environment(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        emit_events: bool = True
    ) -> bool:
        """Wake a suspended environment (audited ``wake``; see the impl).

        Waits for any other holder of the environment's lock, and returns True
        without a second bring-up when it is ``running`` by then and its
        container is still there. Can be cancelled like ``start_environment``.
        """
        await self.wake_environment(
            db_session, environment, agent, emit_events=emit_events
        )
        return True

    async def wake_environment(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        emit_events: bool = True
    ) -> bool:
        """``activate_suspended_environment`` that tells who did it.

        Returns:
            True if this call brought the environment up, False if another
            request already had.
        """
        async with self.exclusive(db_session, environment, "wake") as holder:
            if not await self._is_already_up(environment):
                await self._run_bring_up(
                    db_session,
                    environment,
                    agent,
                    holder,
                    self._activate_suspended_environment_locked(
                        db_session, environment, agent, emit_events=emit_events
                    ),
                    emit_failure=emit_events,
                )
                return True
            self._record_use(db_session, environment)
        await self._announce_reuse(environment, agent, emit_events=emit_events)
        return False

    async def _activate_suspended_environment_locked(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        emit_events: bool = True
    ) -> bool:
        """``activate_suspended_environment`` for a caller that holds the lock."""
        async with audited_operation(environment, agent, ACTION_WAKE):
            return await self._activate_suspended_environment_unaudited(
                db_session, environment, agent, emit_events=emit_events
            )

    async def _activate_suspended_environment_unaudited(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        emit_events: bool = True
    ) -> bool:
        """
        Activate a suspended environment.

        Docker terminology: 'docker-compose up' - starts existing stopped container

        When a container is suspended, it exists but is stopped. We just need to:
        1. Start the existing container (docker-compose up)
        2. Workspace setup check (fingerprint; forced when ``up`` replaced the container)
        3. Sync dynamic data (prompts and credentials)

        No new-container setup (plugins, prompt baseline) unless the image changed.

        Args:
            db_session: Database session
            environment: Environment instance (must be in 'suspended' status)
            agent: Agent instance
            emit_events: If True, emit activation events via event service

        Returns:
            True if activation successful
        """
        try:
            logger.info(f"Activating suspended environment {environment.id}")

            # Emit activating event
            if emit_events:
                from app.services.events.event_service import event_service
                from app.models.events.event import EventType
                await event_service.emit_event(
                    event_type=EventType.ENVIRONMENT_ACTIVATING,
                    model_id=environment.id,
                    user_id=agent.owner_id,
                    meta={
                        "environment_id": str(environment.id),
                        "agent_id": str(agent.id),
                        "instance_name": environment.instance_name
                    }
                )

            # Update status
            _set_status(environment, "activating", "Activating environment...")
            db_session.add(environment)
            db_session.commit()

            # Get instance directory
            instance_dir = self.instances_dir / str(environment.id)

            # Update configuration files (generates new auth token, docker-compose.yml, .env)
            _touch_progress(environment, "Updating configuration files...")
            db_session.add(environment)
            db_session.commit()

            from app.services.environments.template_image_service import template_image_service
            image_tag = await template_image_service.ensure_template_image(environment.env_name)
            # Read before _update_environment_config stamps the new tag.
            image_changed = image_tag != environment.current_image_tag
            if not image_changed and _core_outdated(instance_dir):
                logger.info(
                    f"Environment {environment.id}: instance core lacks agent_token.py; "
                    "replacing core as for an image change"
                )
                image_changed = True
            template_dir = self.templates_dir / environment.env_name
            # One piece for a cancel: the image tag is stamped before the core it
            # needs is replaced.
            with no_cancel(environment.id):
                # Always: the compose template is not part of the image hash, so a
                # compose-only change (e.g. a new env var) must still reach the env.
                await self._overwrite_infra_files(template_dir, instance_dir)

                self._update_environment_config(db_session, instance_dir, environment, agent, image_tag=image_tag)
                db_session.add(environment)
                db_session.commit()

                if image_changed:
                    # Same as start: record the new image's baked versions first.
                    await self._record_image_manifest(
                        db_session, environment, image_tag, image_changed=True
                    )
                    # Same as start: image and core move together. The container
                    # is recreated, so it needs the new-container setup below.
                    _touch_progress(environment, "Template image changed; replacing core files...")
                    db_session.add(environment)
                    db_session.commit()
                    await self._replace_core(db_session, environment, agent, instance_dir, template_dir)

            # Get adapter
            adapter = self.get_adapter(environment)

            # Start container (docker-compose up on existing stopped container)
            _touch_progress(environment, "Starting container...")
            db_session.add(environment)
            db_session.commit()

            container_id_before = await adapter.get_container_id()
            await adapter.start()
            container_id_after = await adapter.get_container_id()

            # Container already exists: re-run the workspace setup only if its
            # input files changed (fingerprint vs. in-container marker), or in
            # full when start() replaced the container; then sync dynamic data
            # (prompts and credentials).
            logger.info(f"Syncing dynamic data for suspended environment {environment.id}")
            # Snapshot critical state so a previously-critical env (e.g. from a
            # credential-sync failure) recovers automatically when this
            # resume-from-suspend completes its dynamic-data sync successfully.
            was_critical_before = bool(environment.critical_state)
            entered_critical_this_run = False

            _orig_enter_rst = self._enter_critical_state

            async def _tracked_enter_rst(*args, **kwargs):
                nonlocal entered_critical_this_run
                entered_critical_this_run = True
                return await _orig_enter_rst(*args, **kwargs)

            self._enter_critical_state = _tracked_enter_rst

            try:
                if image_changed:
                    logger.info(f"Setting up recreated container for environment {environment.id}")
                    await self._setup_new_container(db_session, environment, agent)
                else:
                    replaced = self._container_replaced(
                        environment, container_id_before, container_id_after
                    )
                    await self._ensure_workspace_setup(
                        db_session,
                        environment,
                        agent,
                        force=replaced,
                        reason=SETUP_REASON_NEW_CONTAINER if replaced else SETUP_REASON_FILES_CHANGED,
                    )
                await self._sync_dynamic_data(db_session, environment, agent)
            finally:
                self._enter_critical_state = _orig_enter_rst

            # Auto-recover: clear critical state if the sync completed without
            # re-entering critical this run.
            if was_critical_before and not entered_critical_this_run:
                await self._clear_critical_state(db_session, environment, agent)

            await self._record_runtime_manifest(db_session, environment)

            # Update status
            _set_running(environment, "Environment activated")
            environment.last_health_check = datetime.now(UTC)
            environment.last_activity_at = datetime.now(UTC)
            db_session.add(environment)
            db_session.commit()

            # Emit activated event
            if emit_events:
                await event_service.emit_event(
                    event_type=EventType.ENVIRONMENT_ACTIVATED,
                    model_id=environment.id,
                    user_id=agent.owner_id,
                    meta={
                        "environment_id": str(environment.id),
                        "agent_id": str(agent.id),
                        "instance_name": environment.instance_name
                    }
                )

            logger.info(f"Environment {environment.id} activated successfully")
            return True

        except Exception as e:
            # Update status to error
            _set_status(environment, "error", f"Failed to activate environment: {str(e)}")
            environment.config["last_error"] = str(e)
            flag_modified(environment, "config")
            db_session.add(environment)
            db_session.commit()

            # Emit activation failed event
            if emit_events:
                from app.services.events.event_service import event_service
                from app.models.events.event import EventType
                await event_service.emit_event(
                    event_type=EventType.ENVIRONMENT_ACTIVATION_FAILED,
                    model_id=environment.id,
                    user_id=agent.owner_id,
                    meta={
                        "environment_id": str(environment.id),
                        "agent_id": str(agent.id),
                        "error": str(e)
                    }
                )

            logger.error(f"Failed to activate environment {environment.id}: {e}")
            raise

    async def restart_environment(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        *,
        reuse_if_running: bool = False,
        only_if_running: bool = False,
        on_busy: OnBusy = "wait",
    ) -> bool:
        """Restart environment: stop + start, recorded as steps of one op.

        Holds the environment's lock across both, and decides on the row as
        refreshed under it. Can be cancelled like ``start_environment``.

        Args:
            reuse_if_running: Error recovery: when another request has already
                brought the environment up, use that instead of restarting it.
            only_if_running: Restart to apply changes: an environment that is
                no longer ``running`` picks them up on its next start.
            on_busy: ``cancel`` for a user's own restart.

        Returns:
            True if the environment was restarted or reused, False if
            ``only_if_running`` found nothing to do.
        """
        async with self.exclusive(db_session, environment, "restart", on_busy) as holder:
            if only_if_running and environment.status != "running":
                return False
            reused = reuse_if_running and await self._is_already_up(environment)
            if not reused:
                await self._run_bring_up(
                    db_session,
                    environment,
                    agent,
                    holder,
                    self._restart_environment_locked(db_session, environment, agent),
                )
            self._record_use(db_session, environment)
        if reused:
            return await self._announce_reuse(environment, agent)
        return True

    async def _restart_environment_locked(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
    ) -> None:
        """``restart_environment`` for a caller that holds the lock."""
        async with audited_operation(environment, agent, ACTION_RESTART):
            await self._stop_environment_locked(db_session, environment)
            await self._start_environment_locked(db_session, environment, agent)

    async def _overwrite_infra_files(self, template_dir: Path, instance_dir: Path) -> None:
        """Copy infra files (docker-compose.template.yml) from the template and
        drop legacy build files (Dockerfile/pyproject.toml/uv.lock) that are now
        owned by TemplateImageService. Must run BEFORE
        ``_update_environment_config`` so compose regeneration reads the
        updated template."""
        for filename in REBUILD_OVERWRITE_FILES:
            src_file = template_dir / filename
            dst_file = instance_dir / filename
            if src_file.exists():
                await asyncio.to_thread(shutil.copy2, src_file, dst_file)
                logger.debug(f"Overwrote {filename} from template")
        for legacy_name in TEMPLATE_ONLY_FILES:
            legacy_path = instance_dir / legacy_name
            if legacy_path.exists():
                await asyncio.to_thread(legacy_path.unlink)
                logger.info(f"Removed legacy file {legacy_name} from instance dir (now owned by TemplateImageService)")

    async def _replace_core(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        instance_dir: Path,
        template_dir: Path,
    ) -> None:
        """Replace the instance's ``/app/core`` from ``app_core_base`` and
        regenerate the SDK files that live inside it.

        Shared by ``rebuild_environment`` and by ``start_environment`` /
        ``activate_suspended_environment`` when the template image tag changed:
        image, core and the generated OpenCode config must always move together
        (a new image under an old core would run the wrong engine adapter).

        The adapter removes the container (``docker compose down``, volumes
        kept), so the caller must treat the next ``up`` as a NEW container and
        run it itself.
        """
        adapter = self.get_adapter(environment)
        template_core_dir = self.templates_dir / APP_CORE_BASE_DIR_NAME / "core"
        if not template_core_dir.exists():
            raise FileNotFoundError(f"Shared app_core_base directory not found: {template_core_dir}")

        # Adapter does: down, update core files. The image is
        # built by TemplateImageService and infra files are overwritten by the
        # caller (before compose regeneration), so pass an empty list here.
        await adapter.rebuild(
            template_dir=template_dir,
            template_core_dir=template_core_dir,
            rebuild_overwrite_files=[],
            was_running=False
        )
        await self._stamp_core_version(environment, template_core_dir)
        # The replaced core carries the `cinna` task tools (see create),
        # provided the schema was installed; otherwise leave it as it is.
        if protocol_installed(instance_dir / "app" / "core"):
            environment.task_protocol_version = TASK_PROTOCOL_VERSION
            db_session.add(environment)
            db_session.commit()

        # Regenerate SDK settings files after core replacement (MiniMax settings)
        # These files are in /app/core/.claude/ which get replaced during rebuild
        sdk_conversation = environment.agent_sdk_conversation or "claude-code/anthropic"
        sdk_building = environment.agent_sdk_building or "claude-code/anthropic"
        uses_minimax = sdk_conversation == "claude-code/minimax" or sdk_building == "claude-code/minimax"

        # Fetch user credentials for SDK settings regeneration.
        #
        # Resolution mirrors _update_environment_config: build a credential
        # bag from any env-assigned ids (filed by the credential's ACTUAL
        # type, incompatible ids skipped), then fall back PER MODE to the
        # user's default / profile credentials for any mode without a usable
        # assigned credential. The shared bag helpers keep this rebuild path
        # and the start/reconfigure path from drifting.
        user = db_session.get(User, agent.owner_id)
        anthropic_api_key = None
        minimax_api_key = None
        openai_compatible_api_key = None
        openai_compatible_base_url = None
        openai_compatible_model = None
        openai_api_key = None
        google_api_key = None

        if user:
            bag = make_empty_credential_bag()

            # Per-mode assignment flags. Tracked separately (not OR'd into a
            # single all-or-nothing flag) so the fallback runs for a mode
            # with no usable assigned credential even when the OTHER mode
            # pins one.
            conv_assigned = self._usable_assigned_credential(
                db_session, user, environment.conversation_ai_credential_id, sdk_conversation
            )
            build_assigned = self._usable_assigned_credential(
                db_session, user, environment.building_ai_credential_id, sdk_building
            )

            # Apply env-assigned credentials (handles shared credentials).
            self._resolve_assigned_credential_into_bag(
                db_session, user, environment, bag,
                environment.conversation_ai_credential_id, sdk_conversation, "conversation",
            )
            self._resolve_assigned_credential_into_bag(
                db_session, user, environment, bag,
                environment.building_ai_credential_id, sdk_building, "building",
            )

            # Per-mode fallback for any mode without a usable assigned credential.
            if not conv_assigned:
                self._fallback_fill_bag_for_sdk(
                    db_session, user, bag, sdk_conversation, mode="conversation"
                )
            if not build_assigned:
                self._fallback_fill_bag_for_sdk(
                    db_session, user, bag, sdk_building, mode="building"
                )

            anthropic_api_key = bag["anthropic_api_key"]
            minimax_api_key = bag["minimax_api_key"]
            openai_compatible_api_key = bag["openai_compatible_api_key"]
            openai_compatible_base_url = bag["openai_compatible_base_url"]
            openai_compatible_model = bag["openai_compatible_model"]
            openai_api_key = bag["openai_api_key"]
            google_api_key = bag["google_api_key"]
            model_default_conversation = bag.get("model_default_conversation")
            model_default_building = bag.get("model_default_building")

            # Regenerate MiniMax settings if needed
            if uses_minimax and minimax_api_key:
                self._generate_minimax_settings_files(
                    instance_dir,
                    environment,
                    minimax_api_key,
                    sdk_building,
                    sdk_conversation
                )
                logger.info(f"Regenerated MiniMax settings files after rebuild for environment {environment.id}")

            # Regenerate OpenCode config files if needed
            uses_opencode = sdk_conversation.startswith("opencode") or sdk_building.startswith("opencode")
            if uses_opencode:
                self._generate_opencode_config_files(
                    instance_dir,
                    environment,
                    anthropic_api_key=anthropic_api_key,
                    openai_api_key=openai_api_key,
                    openai_compatible_api_key=openai_compatible_api_key,
                    openai_compatible_base_url=openai_compatible_base_url,
                    openai_compatible_model=openai_compatible_model,
                    google_api_key=google_api_key,
                    model_default_conversation=model_default_conversation,
                    model_default_building=model_default_building,
                )
                logger.info(f"Regenerated OpenCode config files after rebuild for environment {environment.id}")

    async def _stamp_core_version(
        self, environment: AgentEnvironment, template_core_dir: Path
    ) -> None:
        """Record the env-core ``VERSION`` and content hash just copied (D16, D17).

        Reads the **template** core (never the instance copy). A hash change
        under an unchanged ``VERSION`` flags ``meta.core_version_drift`` on
        the open operation; never blocks. The caller's next commit persists
        the columns. Never raises.
        """
        try:
            from app.services.environments.template_image_service import compute_core_hash

            new_version = await asyncio.to_thread(_read_core_version, template_core_dir)
            new_hash = await asyncio.to_thread(compute_core_hash, template_core_dir)
        except Exception as e:
            logger.warning(f"Could not read env-core version for {environment.id}: {e}")
            return

        old_hash = environment.env_core_hash
        if (
            old_hash is not None
            and new_hash != old_hash
            and new_version == environment.env_core_version
        ):
            EnvAuditWriter.annotate_operation(
                current_env_action().operation_id, {"core_version_drift": True}
            )
        environment.env_core_version = new_version
        environment.env_core_hash = new_hash

    def _store_recorded_versions(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        *,
        image_version: object,
        opencode: object,
        claude_code: object,
        claude_agent_sdk: object,
        source: str,
        env_core: object = None,
    ) -> None:
        """Write one version record (trimmed to the column width) and commit.

        ``env_core`` (live manifest only) updates ``env_core_version`` when
        present; a missing value leaves the stored one (old cores report none).
        """
        if _clip_version(env_core) is not None:
            environment.env_core_version = _clip_version(env_core)
        environment.image_version = _clip_version(image_version)
        environment.opencode_version = _clip_version(opencode)
        environment.claude_code_version = _clip_version(claude_code)
        environment.claude_agent_sdk_version = _clip_version(claude_agent_sdk)
        environment.runtime_manifest_at = datetime.now(UTC)
        environment.runtime_manifest_source = source
        db_session.add(environment)
        db_session.commit()
        logger.info(
            f"Recorded runtime versions for environment {environment.id} "
            f"(source={source}): image={environment.image_version} "
            f"opencode={environment.opencode_version} "
            f"claude_code={environment.claude_code_version} "
            f"sdk={environment.claude_agent_sdk_version}"
        )

    async def _record_runtime_manifest(
        self,
        db_session: Session,
        environment: AgentEnvironment,
    ) -> bool:
        """Store what the running env reports from env-core ``GET /runtime/manifest``.

        Engine versions come from ``live`` (the binaries), falling back to the
        baked image ``manifest``; ``image_version`` comes from the manifest only
        (an image built before versioning has none and stores NULL). A failed
        read — unreachable, an old core without the route — logs and leaves the
        stored values untouched; it never fails the bring-up and never invents
        values. Records ``runtime_manifest_source="live"``. Returns True when
        values were recorded.
        """
        try:
            data = await self.get_adapter(environment).get_runtime_manifest()
        except Exception as e:
            logger.info(
                f"Runtime manifest not recorded for environment {environment.id}: {e}"
            )
            return False

        manifest = data.get("manifest") if isinstance(data.get("manifest"), dict) else {}
        live = data.get("live") if isinstance(data.get("live"), dict) else {}

        def _engine(key: str) -> str | None:
            return _clip_version(live.get(key)) or _clip_version(manifest.get(key))

        environment.runtime_manifest = data
        self._store_recorded_versions(
            db_session,
            environment,
            image_version=manifest.get("image_version"),
            opencode=_engine("opencode"),
            claude_code=_engine("claude_code_cli"),
            claude_agent_sdk=_engine("claude_agent_sdk"),
            source=RUNTIME_MANIFEST_SOURCE_LIVE,
            env_core=live.get("env_core"),
        )
        return True

    async def _record_image_manifest(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        image_tag: str,
        *,
        image_changed: bool,
    ) -> bool:
        """Store the versions baked into ``image_tag`` (its LABELs), no container.

        Used when an env moves to an image while no env-core runs to ask (a
        stopped rebuild, or a start/activate that may still fail after the
        image switch). Records ``runtime_manifest_source="image"``; the raw
        ``runtime_manifest`` payload is left alone (it is the last live read).

        Leaves the stored values alone when the read fails, when the image has
        no version LABELs, or when ``image_changed`` is False and the stored
        record came from a live read (a live read of the same image is never
        downgraded; a record without a source predates the column and was
        live). Returns True when values were recorded.
        """
        if (
            not image_changed
            and environment.runtime_manifest_at is not None
            and environment.runtime_manifest_source != RUNTIME_MANIFEST_SOURCE_IMAGE
        ):
            return False

        from app.services.environments.template_image_service import template_image_service
        versions = await template_image_service.read_image_versions(image_tag)
        if versions is None:
            logger.info(
                f"Image versions not recorded for environment {environment.id}: "
                f"{image_tag} has no version labels or could not be inspected"
            )
            return False

        self._store_recorded_versions(
            db_session,
            environment,
            image_version=versions.image_version,
            opencode=versions.opencode,
            claude_code=versions.claude_code_cli,
            claude_agent_sdk=versions.claude_agent_sdk,
            source=RUNTIME_MANIFEST_SOURCE_IMAGE,
        )
        return True

    async def rebuild_environment(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        *,
        on_busy: OnBusy = "wait",
    ) -> RebuildOutcome:
        """Rebuild the environment (audited ``rebuild``; see the impl).

        Can be cancelled like ``start_environment``.

        Args:
            on_busy: ``cancel`` for a user's own rebuild: it cancels a running
                bring-up, and then starts the container, as that was wanted.
        """
        env_id = environment.id
        async with self.exclusive(db_session, environment, "rebuild", on_busy) as holder:
            outcome = await self._run_bring_up(
                db_session,
                environment,
                agent,
                holder,
                self._rebuild_environment_locked(
                    db_session, environment, agent, bring_up=holder.interrupted
                ),
            )
            if outcome.was_running:
                self._record_use(db_session, environment)
        if not outcome.was_running:
            # Nothing else starts it for the sessions that arrived meanwhile.
            from app.services.sessions.session_service import SessionService

            SessionService.resume_parked_sessions(db_session, env_id)
        return outcome

    async def _rebuild_environment_locked(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        *,
        bring_up: bool = False,
    ) -> RebuildOutcome:
        """``rebuild_environment`` for a caller that holds the lock."""
        async with audited_operation(environment, agent, ACTION_REBUILD):
            return await self._rebuild_environment_unaudited(
                db_session, environment, agent, bring_up=bring_up
            )

    async def _rebuild_environment_unaudited(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        *,
        bring_up: bool = False,
    ) -> RebuildOutcome:
        """
        Rebuild environment with updated core files while preserving workspace.

        Docker terminology: 'docker-compose down' + 'docker-compose up'

        This operation:
        1. Checks if container is running
        2. Stops container if running (docker-compose stop)
        3. Deletes container (docker-compose down) - NEW container will be created
        4. Updates core files from template
        5. Ensures the shared per-template image is up-to-date (rebuilds only if hash changed)
        6. Starts NEW container if it was running before (docker-compose up) using the shared image
        7. Setup new container (install packages, etc.)
        8. Syncs dynamic data (prompts and credentials)

        A container that is not started again leaves a ``suspended`` environment
        ``suspended``, any other ``stopped``.

        Args:
            db_session: Database session
            environment: Environment instance
            agent: Agent instance
            bring_up: Start the container even if it is not running now; counts
                as ``was_running``

        Returns:
            A :class:`RebuildOutcome` carrying ``was_running``. It is handed out
            from here rather than probed by the caller beforehand because this
            is the reading the rebuild itself branched on, so the two can never
            disagree about a container that started or stopped in between.
        """
        from app.services.events.event_service import event_service
        from app.models.events.event import EventType

        try:
            # Check current status
            current_status = await self.get_status(environment)
            was_running = bring_up or current_status == "running"
            idle_status = "suspended" if environment.status == "suspended" else "stopped"

            logger.info(f"Rebuilding environment {environment.id} (was_running={was_running})")

            # Update status
            _set_status(environment, "rebuilding", "Stopping container for rebuild...")
            db_session.add(environment)
            db_session.commit()

            # Notify frontend immediately so the App icon updates
            await event_service.emit_event(
                event_type=EventType.ENVIRONMENT_STATUS_CHANGED,
                model_id=environment.id,
                user_id=agent.owner_id,
                meta={
                    "environment_id": str(environment.id),
                    "agent_id": str(agent.id),
                    "status": "rebuilding",
                }
            )

            # Keep the old container's last output before stop/down removes it.
            await capture_pre_removal_tail(
                current_env_action().operation_id,
                self.get_adapter(environment),
                environment.id,
            )

            # Stop if running. Keep the persisted status as "rebuilding" — passing
            # update_status=False prevents the stop from committing
            # "stopped", which a status poll could otherwise catch and surface in
            # the UI mid-rebuild (the status flips to "stopped" then back online).
            if was_running:
                await self._stop_environment_locked(
                    db_session, environment, update_status=False
                )
                # Re-assert the in-progress status: adapter.stop() can take many
                # seconds, and any concurrent refresh may have re-read the row.
                _set_status(environment, "rebuilding", "Container stopped; rebuilding...")
                db_session.add(environment)
                db_session.commit()

            # Get template directory; check the shared core early (before the
            # image build) — _replace_core uses it below.
            template_dir = self.templates_dir / environment.env_name
            template_core_dir = self.templates_dir / APP_CORE_BASE_DIR_NAME / "core"

            if not template_core_dir.exists():
                raise FileNotFoundError(f"Shared app_core_base directory not found: {template_core_dir}")

            # Get instance directory
            instance_dir = self.instances_dir / str(environment.id)

            # Ensure shared template image is up to date (rebuilds only if hash changed)
            _touch_progress(environment, "Building template image...")
            db_session.add(environment)
            db_session.commit()

            from app.services.environments.template_image_service import template_image_service
            image_tag = await template_image_service.ensure_template_image(environment.env_name)
            logger.info(f"Template image ready for rebuild: {image_tag}")

            # One piece for a cancel, as in start.
            with no_cancel(environment.id):
                # Overwrite infra files from template (docker-compose.template.yml) and clean up
                # legacy build files (Dockerfile/pyproject.toml/uv.lock) that are no longer used.
                # This must happen BEFORE _update_environment_config so compose regeneration reads
                # the updated template.
                await self._overwrite_infra_files(template_dir, instance_dir)

                # Update configuration files (generates new auth token, docker-compose.yml, .env)
                _touch_progress(environment, "Updating configuration files...")
                db_session.add(environment)
                db_session.commit()

                # Read before _update_environment_config stamps the new tag.
                image_changed = image_tag != environment.current_image_tag
                self._update_environment_config(db_session, instance_dir, environment, agent, image_tag=image_tag)
                db_session.add(environment)  # Save updated config with new auth token
                db_session.commit()

                # Record the image's baked versions without a running env-core: a
                # stopped env stays on this record; a running one is re-read live
                # after the restart below.
                await self._record_image_manifest(
                    db_session, environment, image_tag, image_changed=image_changed
                )

                # Update status
                _touch_progress(environment, "Updating core files...")
                db_session.add(environment)
                db_session.commit()

                # Replace /app/core and regenerate the files that live in it
                # (does: down, update core files).
                await self._replace_core(
                    db_session, environment, agent, instance_dir, template_dir
                )

            if was_running:
                _touch_progress(environment, "Starting container...")
                db_session.add(environment)
                db_session.commit()
                await self.get_adapter(environment).start()

            # Record successful rebuild timestamp (used by admin console)
            environment.last_build_at = datetime.now(UTC)

            # If container was restarted, setup new container and sync data
            if was_running:
                # Snapshot critical state so a previously-critical env recovers
                # automatically when this rebuild's setup fully succeeds.
                was_critical_before = bool(environment.critical_state)
                entered_critical_this_run = False

                _orig_enter_rb = self._enter_critical_state

                async def _tracked_enter_rb(*args, **kwargs):
                    nonlocal entered_critical_this_run
                    entered_critical_this_run = True
                    return await _orig_enter_rb(*args, **kwargs)

                self._enter_critical_state = _tracked_enter_rb

                try:
                    # Setup new container (install packages, etc.)
                    logger.info(f"Setting up new container after rebuild for environment {environment.id}")
                    await self._setup_new_container(db_session, environment, agent)

                    # Sync dynamic data
                    await self._sync_dynamic_data(db_session, environment, agent)
                finally:
                    self._enter_critical_state = _orig_enter_rb

                # Auto-recover: clear critical state if this rebuild's setup
                # completed without re-entering critical.
                if was_critical_before and not entered_critical_this_run:
                    await self._clear_critical_state(db_session, environment, agent)

                await self._record_runtime_manifest(db_session, environment)

                _set_running(environment, "Environment rebuilt and restarted")
                environment.last_health_check = datetime.now(UTC)
                db_session.add(environment)
                db_session.commit()

                # Emit ENVIRONMENT_ACTIVATED event to process any pending sessions
                await event_service.emit_event(
                    event_type=EventType.ENVIRONMENT_ACTIVATED,
                    model_id=environment.id,
                    user_id=agent.owner_id,
                    meta={
                        "environment_id": str(environment.id),
                        "agent_id": str(agent.id),
                        "instance_name": environment.instance_name
                    }
                )
                logger.info(f"Emitted ENVIRONMENT_ACTIVATED event for rebuilt environment {environment.id}")
            else:
                _set_status(environment, idle_status, "Environment rebuilt successfully")
                db_session.add(environment)
                db_session.commit()

                await event_service.emit_event(
                    event_type=EventType.ENVIRONMENT_STATUS_CHANGED,
                    model_id=environment.id,
                    user_id=agent.owner_id,
                    meta={
                        "environment_id": str(environment.id),
                        "agent_id": str(agent.id),
                        "status": idle_status,
                    }
                )

            logger.info(f"Environment {environment.id} rebuilt successfully")
            return RebuildOutcome(was_running=was_running)

        except Exception as e:
            # Update status to error
            _set_status(environment, "error", f"Failed to rebuild environment: {str(e)}")
            environment.config["last_error"] = str(e)
            flag_modified(environment, "config")
            db_session.add(environment)
            db_session.commit()

            await event_service.emit_event(
                event_type=EventType.ENVIRONMENT_STATUS_CHANGED,
                model_id=environment.id,
                user_id=agent.owner_id,
                meta={
                    "environment_id": str(environment.id),
                    "agent_id": str(agent.id),
                    "status": "error",
                    "error": str(e),
                }
            )

            logger.error(f"Failed to rebuild environment {environment.id}: {e}")
            raise

    async def check_health(
        self,
        db_session: Session,
        environment: AgentEnvironment
    ) -> dict:
        """
        Check environment health.

        Returns:
            Health status dict
        """
        adapter = self.get_adapter(environment)
        health = await adapter.health_check()

        # Update last health check
        environment.last_health_check = datetime.now(UTC)
        db_session.add(environment)
        db_session.commit()

        return health.model_dump()

    async def get_status(
        self,
        environment: AgentEnvironment
    ) -> str:
        """
        Get current environment status.

        Returns:
            Status string
        """
        adapter = self.get_adapter(environment)
        return await adapter.get_status()

    async def get_logs(
        self,
        environment: AgentEnvironment,
        lines: int = 100
    ) -> list[str]:
        """Get environment logs."""
        adapter = self.get_adapter(environment)
        return await adapter.get_logs(lines=lines, follow=False)

    async def _delete_environment_instance_locked(
        self,
        environment: AgentEnvironment
    ) -> bool:
        """Delete the environment instance (audited ``delete``; see the impl).

        For a caller that holds the lock.
        """
        async with audited_operation(environment, None, ACTION_DELETE):
            return await self._delete_environment_instance_unaudited(environment)

    async def _delete_environment_instance_unaudited(
        self,
        environment: AgentEnvironment
    ) -> bool:
        """
        Delete environment instance completely.

        Docker terminology: 'docker-compose down' - removes container, volumes, networks

        Process:
        1. Delete container and all associated resources (docker-compose down -v)
        2. Remove instance directory from filesystem
        3. Release port allocation

        Args:
            environment: Environment instance

        Returns:
            True if deletion successful

        Raises:
            ContainerRemovalError: the container may still exist. The directory
                and the port are kept.
        """
        # Delete container and all associated resources (docker-compose down -v)
        try:
            adapter = self.get_adapter(environment)
            await capture_pre_removal_tail(
                current_env_action().operation_id, adapter, environment.id
            )
            # To its end for the same reason as a stop: the daemon goes on anyway.
            await run_to_end(adapter.delete())
        except Exception as e:
            raise ContainerRemovalError(
                f"Container agent-{environment.id} could not be removed: {e}"
            ) from e

        # Remove instance directory (run in thread pool to avoid blocking)
        instance_dir = self.instances_dir / str(environment.id)
        if instance_dir.exists():
            logger.debug(f"Removing instance directory: {instance_dir}")
            # Run blocking I/O operation in thread pool executor
            await asyncio.to_thread(shutil.rmtree, instance_dir)
            logger.debug(f"Instance directory removed: {instance_dir}")

        # Release port
        if "port" in environment.config:
            self._allocated_ports.discard(environment.config["port"])

        return True

    async def discard_instance(self, env_id: UUID, *, on_busy: OnBusy = "wait") -> None:
        """Remove the container and folder of an environment whose row is gone.

        The row (and with it the env config) no longer exists, so the adapter
        is resolved from a transient stand-in carrying only the id; a
        placeholder port keeps ``get_adapter`` from allocating one.

        For background work only, it can wait long. ``on_busy`` is ``cancel``
        when the user deleted the agent or the account; a holder that cannot be
        cancelled (an update) is then waited for as well, since it could still
        start the container.
        """
        stand_in = AgentEnvironment(id=env_id, type="docker", config={"port": 0})

        async def discard(mode: OnBusy) -> None:
            async with (
                bring_up_lock(env_id, "delete", mode),
                audited_operation(stand_in, None, ACTION_DISCARD),
            ):
                await self._delete_environment_instance_locked(stand_in)

        try:
            await discard(on_busy)
        except EnvironmentBusy:
            await discard("wait")

    # === Helper Methods ===

    async def _copy_template(self, template_dir: Path, instance_dir: Path):
        """Copy template files to instance directory, then overlay shared app/core."""
        logger.debug(f"Copying template from {template_dir} to {instance_dir}")

        app_core_base_dir = self.templates_dir / APP_CORE_BASE_DIR_NAME

        def _copy_sync():
            """Synchronous copy operation to run in thread pool."""
            # 1. Copy template-specific files
            for item in template_dir.iterdir():
                if item.name.startswith('.'):
                    logger.debug(f"Skipping hidden file: {item.name}")
                    continue  # Skip hidden files

                if item.is_file() and item.name in TEMPLATE_ONLY_FILES:
                    logger.debug(f"Skipping template-only file (owned by TemplateImageService): {item.name}")
                    continue

                dest = instance_dir / item.name

                if item.is_dir():
                    shutil.copytree(item, dest, dirs_exist_ok=True)
                else:
                    shutil.copy2(item, dest)

            # 2. Overlay shared app/core from app_core_base
            if app_core_base_dir.exists():
                instance_app_core = instance_dir / "app" / "core"
                shutil.copytree(
                    app_core_base_dir / "core",
                    instance_app_core,
                    dirs_exist_ok=True,
                )
                logger.debug(f"Overlaid shared app/core from {app_core_base_dir}")
            else:
                logger.warning(f"Shared app_core_base not found at {app_core_base_dir}")

            # 2b. Platform protocol files (tasks schema, cinna-tasks skill) from the kit
            install_platform_protocol(instance_dir / "app" / "core", self.templates_dir)

            # 3. Create claude_sessions directory for persistent SDK session storage
            # Mounted as /root/.claude inside the container to survive rebuilds
            claude_sessions_dir = instance_dir / "claude_sessions"
            claude_sessions_dir.mkdir(parents=True, exist_ok=True)
            logger.debug(f"Created claude_sessions directory: {claude_sessions_dir}")

            # 4. Create opencode_sessions directory for persistent OpenCode session storage
            # Mounted as /root/.local/share/opencode inside the container to survive rebuilds
            opencode_sessions_dir = instance_dir / "opencode_sessions"
            opencode_sessions_dir.mkdir(parents=True, exist_ok=True)
            logger.debug(f"Created opencode_sessions directory: {opencode_sessions_dir}")

        # Run blocking I/O operation in thread pool executor
        await asyncio.to_thread(_copy_sync)
        logger.debug(f"Template copy completed")

    def _update_environment_config(
        self,
        db_session: Session,
        instance_dir: Path,
        environment: AgentEnvironment,
        agent: Agent,
        anthropic_api_key: str | None = None,
        minimax_api_key: str | None = None,
        openai_compatible_api_key: str | None = None,
        openai_compatible_base_url: str | None = None,
        openai_compatible_model: str | None = None,
        openai_api_key: str | None = None,
        google_api_key: str | None = None,
        image_tag: str = "",
    ):
        """
        Update environment configuration files.

        This method regenerates:
        1. Auth token (JWT), written to ``runtime_secrets/agent_auth_token``
        2. docker-compose.yml  (substitutes ${TEMPLATE_IMAGE_TAG} with image_tag)
        3. .env file
        4. SDK-specific settings files (for MiniMax, OpenAI Compatible)

        This should be called:
        - During initial environment creation
        - During environment rebuild
        - Before environment start (to ensure fresh configs)

        Args:
            db_session: Database session
            instance_dir: Path to environment instance directory
            environment: Environment model
            agent: Agent model
            anthropic_api_key: User's Anthropic API key (optional, if not provided will fetch from user settings)
            minimax_api_key: User's MiniMax API key (optional, if not provided will fetch from user settings)
            openai_compatible_api_key: User's OpenAI Compatible API key (optional)
            openai_compatible_base_url: User's OpenAI Compatible base URL (optional)
            openai_compatible_model: User's OpenAI Compatible model (optional)
            openai_api_key: OpenAI API key (for opencode/openai)
            google_api_key: Google API key (for opencode/google)
            image_tag: Shared template image tag from TemplateImageService (substituted as ${TEMPLATE_IMAGE_TAG})
        """
        # 1. Generate new auth token (rotates on every configure — create /
        #    start / restart / rebuild). The raw token stays in config so the
        #    inbound-bearer + HMAC roles read it back verbatim; auth_token_hash
        #    is the authoritative verification + revocation anchor checked by
        #    AgentEnvContextDep. Rotating both together (same configure step)
        #    keeps the HMAC sign/verify keys in lockstep.
        auth_token = self._generate_auth_token(
            agent.owner_id, environment.id, environment.agent_id
        )
        environment.config["auth_token"] = auth_token
        environment.auth_token_hash = hashlib.sha256(
            auth_token.encode("utf-8")
        ).hexdigest()
        flag_modified(environment, "config")
        # The container reads the token from this file at use time, so a
        # rotation never changes the compose config (and never recreates the
        # container). Written before the DB commit done by the callers.
        self._write_auth_token_file(instance_dir, auth_token)
        logger.debug(f"Generated new auth token for environment {environment.id}")

        # Persist the image tag so the admin console can detect stale environments.
        # Set here (before config files are written) so it's always in sync with
        # the docker-compose.yml that references the same tag.
        if image_tag:
            environment.current_image_tag = image_tag

        # 2. Get port from config (should already be set)
        port = environment.config.get("port")
        if not port:
            raise ValueError(f"Port not configured for environment {environment.id}")

        # 3. Fetch API keys - use assigned credentials if set, otherwise fall back to user profile
        #    If specific credentials are assigned to the environment, use ONLY those (no fallback)
        #    This is critical for cloned agents that use shared AI credentials
        user = db_session.get(User, agent.owner_id)

        sdk_conversation = environment.agent_sdk_conversation or "claude-code/anthropic"
        sdk_building = environment.agent_sdk_building or "claude-code/anthropic"

        # Build a credential bag from the caller-supplied values
        bag = {
            "anthropic_api_key": anthropic_api_key,
            "minimax_api_key": minimax_api_key,
            "openai_compatible_api_key": openai_compatible_api_key,
            "openai_compatible_base_url": openai_compatible_base_url,
            "openai_compatible_model": openai_compatible_model,
            "openai_api_key": openai_api_key,
            "google_api_key": google_api_key,
            # Per-mode admin-curated default model carriers (filled by the
            # resolve helpers below; consumed as the resolve_model override
            # fallback in _generate_env_file / _generate_opencode_config_files).
            "model_default_conversation": None,
            "model_default_building": None,
        }

        # Track if specific credentials are assigned (to prevent fallback). An
        # incompatible stored id is NOT treated as assigned — see
        # _usable_assigned_credential.
        has_assigned_conversation_credential = self._usable_assigned_credential(
            db_session, user, environment.conversation_ai_credential_id, sdk_conversation
        )
        has_assigned_building_credential = self._usable_assigned_credential(
            db_session, user, environment.building_ai_credential_id, sdk_building
        )

        # Resolve conversation and building credentials if stored on environment
        if user:
            self._resolve_assigned_credential_into_bag(
                db_session, user, environment, bag,
                environment.conversation_ai_credential_id, sdk_conversation, "conversation",
            )
            self._resolve_assigned_credential_into_bag(
                db_session, user, environment, bag,
                environment.building_ai_credential_id, sdk_building, "building",
            )

        # Per-mode fallback to the user's default / profile credentials.
        #
        # The fallback is gated PER MODE, not globally. A mode whose credential
        # id was never persisted on the environment — e.g. building resolved
        # from a type-level default at create time, which fills the bag but
        # stores no id — must still re-resolve its key on every reconfigure
        # (start / restart / rebuild). A previous all-or-nothing gate
        # ("fall back only if NEITHER mode is assigned") silently dropped that
        # mode's key whenever the OTHER mode happened to have a pinned id,
        # leaving e.g. ANTHROPIC_API_KEY empty for a claude-code/anthropic
        # building mode. Suppressing fallback is the right behaviour only for a
        # mode that actually pins a credential, so we scope it to that mode.
        if user:
            if not has_assigned_conversation_credential:
                self._fallback_fill_bag_for_sdk(
                    db_session, user, bag, sdk_conversation, mode="conversation"
                )
            if not has_assigned_building_credential:
                self._fallback_fill_bag_for_sdk(
                    db_session, user, bag, sdk_building, mode="building"
                )

        # Unpack bag back to local vars for downstream methods that use positional args
        anthropic_api_key = bag["anthropic_api_key"]
        minimax_api_key = bag["minimax_api_key"]
        openai_compatible_api_key = bag["openai_compatible_api_key"]
        openai_compatible_base_url = bag["openai_compatible_base_url"]
        openai_compatible_model = bag["openai_compatible_model"]
        openai_api_key = bag["openai_api_key"]
        google_api_key = bag["google_api_key"]
        model_default_conversation = bag.get("model_default_conversation")
        model_default_building = bag.get("model_default_building")

        # 4. Generate docker-compose.yml (injects shared template image tag
        # and the per-(user, bundle) app-data host path).
        self._generate_compose_file(
            db_session, instance_dir, environment, agent, port, auth_token, image_tag=image_tag
        )

        # 5. Generate .env file and SDK settings files
        self._generate_env_file(
            instance_dir, environment, agent, port,
            anthropic_api_key, minimax_api_key,
            openai_compatible_api_key, openai_compatible_base_url, openai_compatible_model,
            openai_api_key=openai_api_key, google_api_key=google_api_key,
            model_default_conversation=model_default_conversation,
            model_default_building=model_default_building,
        )

        # 6. Write Claude Code PreToolUse hook settings for credential access detection
        self._write_claude_code_hook_settings(instance_dir, environment)

        # 7. Ensure opencode_sessions directory exists for persistent session storage
        # (covers environments created before this volume mount was added)
        opencode_sessions_dir = instance_dir / "opencode_sessions"
        opencode_sessions_dir.mkdir(parents=True, exist_ok=True)

        # 8. Generate OpenCode config files if any mode uses the opencode SDK
        uses_opencode = sdk_conversation.startswith("opencode") or sdk_building.startswith("opencode")
        if uses_opencode:
            self._generate_opencode_config_files(
                instance_dir,
                environment,
                anthropic_api_key=anthropic_api_key,
                openai_api_key=openai_api_key,
                openai_compatible_api_key=openai_compatible_api_key,
                openai_compatible_base_url=openai_compatible_base_url,
                openai_compatible_model=openai_compatible_model,
                google_api_key=google_api_key,
                model_default_conversation=model_default_conversation,
                model_default_building=model_default_building,
            )

        logger.info(f"Updated configuration files for environment {environment.id}")

    def _usable_assigned_credential(
        self,
        db_session: Session,
        user: "User | None",
        credential_id,
        sdk_id: str | None,
    ) -> bool:
        """Whether a stored credential id counts as 'assigned' for a mode.

        True only if the id exists AND is type-compatible with the mode's SDK. A
        poisoned env whose stored id is incompatible is treated as not-assigned,
        so the profile / named-default fallback can resolve the correct slot
        instead of being suppressed by a mismatched id.
        """
        if not credential_id or not user:
            return False
        cred = db_session.get(AICredential, credential_id)
        if cred is None:
            return False
        return is_credential_compatible_with_sdk(sdk_id, cred.type)

    def _resolve_assigned_credential_into_bag(
        self,
        db_session: Session,
        user: "User",
        environment: AgentEnvironment,
        bag: dict,
        credential_id,
        sdk_id: str | None,
        label: str,
    ) -> None:
        """Resolve an env-assigned credential into the bag (fills empty slots only).

        Files the credential by its ACTUAL type and never applies one whose type
        is incompatible with the mode's SDK. A stored id that doesn't match the
        SDK (e.g. a ``conversation_ai_credential_id`` pointing at an OpenAI
        credential while the SDK is ``claude-code/anthropic``) is skipped so the
        correct typed default can resolve instead — otherwise we'd mis-file an
        OpenAI key into ``ANTHROPIC_API_KEY``.
        """
        if not credential_id or not user:
            return
        from app.services.credentials.ai_credentials_service import ai_credentials_service

        cred = db_session.get(AICredential, credential_id)
        if cred and not is_credential_compatible_with_sdk(sdk_id, cred.type):
            logger.warning(
                "Skipping assigned %s credential %s (type=%s) for environment "
                "%s: incompatible with SDK '%s' (expects %s).",
                label, credential_id, cred.type, environment.id, sdk_id,
                sdk_expected_credential_type(sdk_id),
            )
            return
        cred_data = ai_credentials_service.get_credential_for_use(
            db_session, credential_id, user.id
        )
        if not cred_data:
            logger.warning(
                f"Assigned {label} credential {credential_id} not accessible "
                f"for environment {environment.id}"
            )
            return
        # Use the credential's actual type, not one inferred from the SDK.
        cred_type = cred.type if cred else SDK_TO_CREDENTIAL_TYPE.get(sdk_id)
        if not cred_type:
            return
        # Only fill keys that are still empty.
        temp_bag = make_empty_credential_bag()
        apply_credential_to_bag(temp_bag, cred_type, cred_data)
        for key, val in temp_bag.items():
            if val is not None and bag.get(key) is None:
                bag[key] = val
        # Capture the admin-curated per-mode default model (see
        # admin_curated_model_list). ``label`` is the mode ("conversation" /
        # "building"); fill only an empty carrier so the assigned credential wins
        # over the fallback.
        self._set_mode_default_model_in_bag(bag, label, cred)
        logger.debug(f"Resolved {label} credential for environment {environment.id}")

    def _set_mode_default_model_in_bag(
        self, bag: dict, mode: str, cred_row: "AICredential | None"
    ) -> None:
        """Capture a credential's admin-curated ``default_model`` into the bag's
        per-mode carrier (see admin_curated_model_list).

        Mirrors ``EnvironmentService._set_mode_default_model``: fills only an
        empty carrier (first resolved credential wins) and only when the row has
        a non-empty ``default_model``. The carrier feeds the resolve_model
        override fallback (env per-mode override → credential default → catalog).
        """
        if cred_row is None:
            return
        default_model = getattr(cred_row, "default_model", None)
        if not default_model:
            return
        key = (
            "model_default_building" if mode == "building"
            else "model_default_conversation"
        )
        if bag.get(key) is None:
            bag[key] = default_model

    def _fallback_fill_bag_for_sdk(
        self,
        db_session: Session,
        user: User,
        bag: dict,
        sdk_id: str | None,
        mode: str | None = None,
    ) -> None:
        """Fill the bag slot for a single mode's SDK from the user's defaults.

        Resolves the credential type the SDK expects and, if that slot is still
        empty, fills it from the user's named default credential for that type,
        falling back to the legacy encrypted profile for the types it stores.
        Only ever fills empty slots, so a credential already resolved from an
        assigned id (or shared with the other mode via the same type) is never
        overwritten.

        This is the per-mode fallback used on reconfigure for a mode that has no
        usable assigned credential id — see the call site in
        ``_update_environment_config``.
        """
        from app.services.credentials.ai_credentials_service import ai_credentials_service

        cred_type = sdk_expected_credential_type(sdk_id)
        if cred_type is None:
            return
        bag_key = CREDENTIAL_TYPE_TO_BAG_KEY.get(cred_type)
        if not bag_key or bag.get(bag_key) is not None:
            return

        # Prefer the user's named default credential for this type.
        default_cred = ai_credentials_service.get_default_for_type(
            db_session, user.id, cred_type
        )
        if default_cred:
            apply_credential_to_bag(
                bag, cred_type, ai_credentials_service.decrypt_credential(default_cred)
            )
            if mode:
                self._set_mode_default_model_in_bag(bag, mode, default_cred)
            return

        # Fall back to the legacy encrypted profile for the types it stores
        # (anthropic / minimax / openai_compatible). OpenAI and Google live only
        # as named credentials, so they have no profile fallback.
        ai_credentials = ai_credentials_service.get_user_ai_credentials(user=user)
        if not ai_credentials:
            return
        if cred_type == AICredentialType.ANTHROPIC and ai_credentials.anthropic_api_key:
            bag["anthropic_api_key"] = ai_credentials.anthropic_api_key
        elif cred_type == AICredentialType.MINIMAX and ai_credentials.minimax_api_key:
            bag["minimax_api_key"] = ai_credentials.minimax_api_key
        elif cred_type == AICredentialType.OPENAI_COMPATIBLE and ai_credentials.openai_compatible_api_key:
            bag["openai_compatible_api_key"] = ai_credentials.openai_compatible_api_key
            bag["openai_compatible_base_url"] = ai_credentials.openai_compatible_base_url
            bag["openai_compatible_model"] = ai_credentials.openai_compatible_model

    @staticmethod
    def _write_auth_token_file(instance_dir: Path, auth_token: str) -> None:
        """Write the env auth token to ``<instance_dir>/runtime_secrets/agent_auth_token``.

        The directory (not the file) is bind-mounted read-only at
        ``/run/cinna-secrets``: a single-file mount pins the inode and would
        keep serving the old token after a rename. The write is atomic (tmp
        file in the same dir + ``os.replace``) so the container never reads a
        partial token. The dir sits outside ``app/workspace``, so workspace
        copy / clone / export paths never pick it up. Dir 0700, file 0600.
        """
        secrets_dir = instance_dir / RUNTIME_SECRETS_DIRNAME
        secrets_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(secrets_dir, 0o700)
        token_path = secrets_dir / AUTH_TOKEN_FILENAME
        tmp_path = secrets_dir / f"{AUTH_TOKEN_FILENAME}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(auth_token)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, token_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def _generate_compose_file(
        self,
        db_session: Session,
        instance_dir: Path,
        environment: AgentEnvironment,
        agent: Agent,
        port: int,
        auth_token: str,
        image_tag: str = "",
    ):
        """Generate docker-compose.yml from template.

        Substitutes per-environment variables, including the per-(user, bundle)
        app-data host path. The app-data volume is created on demand here so
        existing environments pick up the new mount on their next configure.
        """
        template_path = instance_dir / "docker-compose.template.yml"
        output_path = instance_dir / "docker-compose.yml"

        logger.debug(f"Generating docker-compose.yml from {template_path}")
        if not template_path.exists():
            raise FileNotFoundError(f"Template not found: {template_path}")

        # Read template
        with open(template_path, 'r') as f:
            content = f.read()

        # Determine the host path for volumes
        # If HOST_AGENT_ENVIRONMENTS_DIR is set, use it (for Docker-in-Docker)
        # Otherwise, use the instance_dir as-is (for local dev)
        if settings.HOST_AGENT_ENVIRONMENTS_DIR:
            host_instance_dir = f"{settings.HOST_AGENT_ENVIRONMENTS_DIR}/{environment.id}"
            logger.debug(f"Using host path for volumes: {host_instance_dir}")
        else:
            host_instance_dir = str(instance_dir.absolute())
            logger.debug(f"Using container path for volumes: {host_instance_dir}")

        # Resolve / create the app-data volume for this install. Phase 1: every
        # agent has a ``bundle_id``, so this always succeeds. The host path
        # produced here is what docker-compose will bind-mount into the
        # container at ``/app/workspace/app-data``.
        app_data_host_path = self._resolve_app_data_host_path(
            db_session, environment, agent, instance_dir
        )

        # Replace variables
        content = content.replace("${ENV_ID}", str(environment.id))
        content = content.replace("${AGENT_ID}", str(agent.id))
        content = content.replace("${ENV_NAME}", environment.env_name)
        content = content.replace("${ENV_VERSION}", environment.env_version)
        content = content.replace("${AGENT_PORT}", str(port))
        # Legacy path: instance templates copied before the token-file rollout
        # still carry ``AGENT_AUTH_TOKEN=${AGENT_AUTH_TOKEN}`` (and run a core
        # that reads only the env var). A no-op on the current templates,
        # which deliver the token via ``runtime_secrets`` instead.
        content = content.replace("${AGENT_AUTH_TOKEN}", auth_token)
        content = content.replace("${HOST_INSTANCE_DIR}", host_instance_dir)
        content = content.replace("${APP_DATA_HOST_PATH}", app_data_host_path)
        content = content.replace("${TEMPLATE_IMAGE_TAG}", image_tag)

        # Write output
        with open(output_path, 'w') as f:
            f.write(content)

    def _resolve_app_data_host_path(
        self,
        db_session: Session,
        environment: AgentEnvironment,
        agent: Agent,
        instance_dir: Path,
    ) -> str:
        """Resolve the host-side app-data path for the agent's install.

        Creates the ``AppDataVolume`` row + on-disk tree on demand. Falls back
        to a per-environment empty directory under the env's instance dir when
        the agent has no ``bundle_id`` (legacy rows present at migration time
        before backfill, or DB shapes that pre-date this column). The container
        always sees ``/app/workspace/app-data`` whether or not a real volume is
        attached, matching the prompt convention agents now rely on.
        """
        from app.services.bundles.app_data_service import (
            APP_DATA_SUBDIRS,
            AppDataService,
        )

        bundle_id = getattr(agent, "bundle_id", None)
        if not bundle_id:
            # Should never happen post-Phase-1 migration: bundle_id is
            # backfilled for every existing row and NOT NULL going forward.
            # Reaching here means a bug — either an agent slipped through
            # without a bundle_id or the column got cleared. Log loud
            # (ERROR, not WARN — this is not noise) but don't crash the
            # env: degrade to a per-env scratch dir so the running env
            # stays up while the issue is investigated.
            logger.error(
                "Agent %s has no bundle_id — using per-env fallback app-data dir. "
                "This should not happen post-Phase-1 migration; investigate.",
                agent.id,
            )
            fallback = instance_dir / "app-data"
            for sub in APP_DATA_SUBDIRS:
                (fallback / sub).mkdir(parents=True, exist_ok=True, mode=0o755)
            if settings.HOST_AGENT_ENVIRONMENTS_DIR:
                return f"{settings.HOST_AGENT_ENVIRONMENTS_DIR}/{environment.id}/app-data"
            return str(fallback.absolute())

        # Slot the volume by source. The rule is:
        #   - Unpublished standalone agents (``bundle_uuid IS NULL``) and
        #     publisher installs (``is_publisher_install=True``) share the
        #     NULL ``catalog_type`` slot. An unpublished agent becomes a
        #     publisher install on first publish, so reserving the NULL
        #     slot from creation keeps the on-disk data stable across the
        #     publish promotion.
        #   - Consumer installs from this server's local catalog
        #     (``bundle_uuid != NULL`` and ``is_publisher_install=False``)
        #     go in the ``"server"`` slot. This keeps a publisher who
        #     dogfoods their own bundle as a consumer from clobbering the
        #     publisher install's app-data — the two volumes coexist.
        volume = AppDataService.get_or_create_volume(
            db_session,
            user_id=agent.owner_id,
            bundle_id=bundle_id,
            current_install_id=agent.id,
            catalog_type=agent.app_data_catalog_type,
        )
        return volume.host_path

    def _generate_env_file(
        self,
        instance_dir: Path,
        environment: AgentEnvironment,
        agent: Agent,
        port: int,
        anthropic_api_key: str | None = None,
        minimax_api_key: str | None = None,
        openai_compatible_api_key: str | None = None,
        openai_compatible_base_url: str | None = None,
        openai_compatible_model: str | None = None,
        openai_api_key: str | None = None,
        google_api_key: str | None = None,
        model_default_conversation: str | None = None,
        model_default_building: str | None = None,
    ):
        """Generate .env files for docker-compose and application, and SDK settings files."""
        logger.debug(f"Generating .env files for environment {environment.id}")

        # Determine SDK providers for each mode (default to anthropic for backward compatibility)
        sdk_conversation = environment.agent_sdk_conversation or "claude-code/anthropic"
        sdk_building = environment.agent_sdk_building or "claude-code/anthropic"

        # Check if each SDK is used in any mode
        uses_anthropic = sdk_conversation == "claude-code/anthropic" or sdk_building == "claude-code/anthropic"
        uses_minimax = sdk_conversation == "claude-code/minimax" or sdk_building == "claude-code/minimax"

        # Resolve the per-mode model from the central catalog and inject it as
        # MODEL_<MODE> env vars. These reach the claude-code adapter inside the
        # container (the only adapter that reads them — OpenCode bakes its model
        # into opencode.json). For claude-code/anthropic with no override this
        # is a tier WORD (haiku/sonnet) that the CLI auto-resolves; for minimax
        # or any explicit override it is the concrete model id.
        def _resolve_mode_model(sdk_value: str, mode: str) -> str:
            engine, _, provider = sdk_value.partition("/")
            provider = provider or "anthropic"
            env_override = (
                environment.model_override_building if mode == "building"
                else environment.model_override_conversation
            )
            # Admin-curated credential default (see admin_curated_model_list).
            # Precedence: env per-mode override → credential default → catalog
            # tier default. The credential default is injected AS the override
            # only when there is no explicit env override, so env overrides keep
            # top precedence and resolve_model's contract is unchanged.
            credential_default = (
                model_default_building if mode == "building"
                else model_default_conversation
            )
            override = env_override or credential_default
            return resolve_model(
                engine=engine,
                provider=provider,
                mode=mode,
                override=override,
                openai_compatible_model=openai_compatible_model,
            )

        model_building = _resolve_mode_model(sdk_building, "building")
        model_conversation = _resolve_mode_model(sdk_conversation, "conversation")

        # 1. Generate root .env file for docker-compose
        agent_personal_database_url = ''  # To be implemented
        agent_container_log_level = 'INFO'

        # Generate Anthropic credential environment variables based on credential type
        if uses_anthropic and anthropic_api_key:
            env_var_name, key_type = detect_anthropic_credential_type(anthropic_api_key)
            logger.info(f"Detected Anthropic credential: {key_type} -> {env_var_name}")

            if env_var_name == "ANTHROPIC_API_KEY":
                anthropic_api_key_line = f"ANTHROPIC_API_KEY={anthropic_api_key}"
                claude_code_oauth_token_line = "# CLAUDE_CODE_OAUTH_TOKEN not set"
            else:  # CLAUDE_CODE_OAUTH_TOKEN
                anthropic_api_key_line = "# ANTHROPIC_API_KEY not set"
                claude_code_oauth_token_line = f"CLAUDE_CODE_OAUTH_TOKEN={anthropic_api_key}"
        elif uses_anthropic:
            anthropic_api_key_line = "ANTHROPIC_API_KEY="
            claude_code_oauth_token_line = "# CLAUDE_CODE_OAUTH_TOKEN not set"
        else:
            anthropic_api_key_line = "# ANTHROPIC_API_KEY not used (other SDK configured)"
            claude_code_oauth_token_line = "# CLAUDE_CODE_OAUTH_TOKEN not used (other SDK configured)"

        env_content = f"""# Environment Identification
ENV_ID={environment.id}
AGENT_ID={agent.id}
ENV_NAME={environment.env_name}
ENV_VERSION={environment.env_version}

# Network Configuration
AGENT_PORT={port}

# Backend API Configuration
BACKEND_URL={settings.AGENT_ENV_BACKEND_URL}

# Database (private database for the agent)
DATABASE_URL={agent_personal_database_url}

# Resource Limits
CPU_LIMIT={environment.config.get('cpu_limit', settings.AGENT_ENV_CPU_LIMIT)}
MEMORY_LIMIT={environment.config.get('memory_limit', settings.AGENT_ENV_MEMORY_LIMIT)}
CPU_RESERVATION={environment.config.get('cpu_reservation', settings.AGENT_ENV_CPU_RESERVATION)}
MEMORY_RESERVATION={environment.config.get('memory_reservation', settings.AGENT_ENV_MEMORY_RESERVATION)}

# Logging
LOG_LEVEL={agent_container_log_level}

# Claude Code Configuration
CLAUDE_CODE_WORKSPACE=/app/app
CLAUDE_CODE_PERMISSION_MODE=acceptEdits

# AI Service Credentials (passed to container)
{anthropic_api_key_line}
{claude_code_oauth_token_line}
OPENAI_API_KEY={openai_api_key or ""}
GOOGLE_API_KEY={google_api_key or ""}

# SDK Adapter Configuration
# These variables tell the agent-env which adapter to use for each mode
# Format: <adapter-type>/<provider> (e.g., claude-code/anthropic, claude-code/minimax, opencode/anthropic)
SDK_ADAPTER_BUILDING={sdk_building}
SDK_ADAPTER_CONVERSATION={sdk_conversation}

# Per-mode resolved model (from the central model catalog).
# Consumed by the claude-code adapter inside the container. For
# claude-code/anthropic with no override this is a tier word (haiku/sonnet)
# the CLI auto-resolves; otherwise a concrete model id.
MODEL_BUILDING={model_building}
MODEL_CONVERSATION={model_conversation}
"""

        env_path = instance_dir / ".env"
        with open(env_path, 'w') as f:
            f.write(env_content)

        # 2. Generate app/.env file for application-specific variables (if needed)
        app_env_content = """# Application-specific environment variables can be added here
# Note: API keys are provided via container environment variables or SDK settings files
"""

        app_dir = instance_dir / "app"
        app_dir.mkdir(parents=True, exist_ok=True)
        app_env_path = app_dir / ".env"
        with open(app_env_path, 'w') as f:
            f.write(app_env_content)

        # 3. Generate MiniMax SDK settings files if MiniMax is used
        if uses_minimax and minimax_api_key:
            self._generate_minimax_settings_files(
                instance_dir,
                environment,
                minimax_api_key,
                sdk_building,
                sdk_conversation
            )

    def _generate_minimax_settings_files(
        self,
        instance_dir: Path,
        environment: AgentEnvironment,
        minimax_api_key: str,
        sdk_building: str,
        sdk_conversation: str
    ):
        """
        Generate MiniMax SDK settings files in the core .claude folder.

        These files are used by Claude Code SDK to configure the MiniMax API endpoint.
        Files are placed in /app/core/.claude/ which is part of the core directory.

        Note: Since core files are replaced during rebuild, this method must be called
        AFTER the core files are copied from template.

        Args:
            instance_dir: Environment instance directory
            environment: Environment model
            minimax_api_key: User's MiniMax API key
            sdk_building: SDK for building mode
            sdk_conversation: SDK for conversation mode
        """
        import json

        def _build_minimax_settings(mode: str) -> dict:
            """Build the MiniMax settings dict for a mode, sourcing model ids
            from the central catalog.

            Behavior is preserved exactly: the catalog's BALANCED tier is the
            primary MiniMax model and fills every Claude Code tier slot
            (sonnet/opus/haiku) and the top-level ``ANTHROPIC_MODEL``; the FAST
            tier fills only the ``ANTHROPIC_SMALL_FAST_MODEL`` slot — matching
            the previous hardcoded literals. A per-mode ``model_override_*`` is
            now honored verbatim (catalog ``resolve_model`` returns it as-is)
            and applied to the primary model slot.
            """
            override = (
                environment.model_override_building if mode == "building"
                else environment.model_override_conversation
            )
            # Fallback primary model (override → catalog BALANCED default) for
            # the settings file. ANTHROPIC_MODEL is only the fallback: the
            # adapter passes MODEL_<MODE> (see _resolve_mode_model) as --model,
            # which picks the running model — so conversation runs FAST and
            # building runs BALANCED. Model health resolves per mode the same way.
            primary_model = resolve_model(
                engine="claude-code",
                provider="minimax",
                mode="building",
                override=override,
            )
            # The small/fast slot always uses the catalog FAST tier id.
            fast_model = resolve_model("claude-code", "minimax", "conversation", None)
            return {
                "env": {
                    "ANTHROPIC_BASE_URL": "https://api.minimax.io/anthropic",
                    "ANTHROPIC_AUTH_TOKEN": minimax_api_key,
                    "API_TIMEOUT_MS": "3000000",
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": 1,
                    "ANTHROPIC_MODEL": primary_model,
                    "ANTHROPIC_SMALL_FAST_MODEL": fast_model,
                    "ANTHROPIC_DEFAULT_SONNET_MODEL": primary_model,
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": primary_model,
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL": primary_model,
                }
            }

        # Create .claude directory in core folder
        # Inside container this will be at /app/core/.claude/
        claude_settings_dir = instance_dir / "app" / "core" / ".claude"
        claude_settings_dir.mkdir(parents=True, exist_ok=True)

        # Generate building settings file if building mode uses MiniMax
        if sdk_building == "claude-code/minimax":
            building_settings_path = claude_settings_dir / "building_settings.json"
            with open(building_settings_path, 'w') as f:
                json.dump(_build_minimax_settings("building"), f, indent=2)
            logger.info(f"Generated MiniMax building settings for environment {environment.id}")

        # Generate conversation settings file if conversation mode uses MiniMax
        if sdk_conversation == "claude-code/minimax":
            conversation_settings_path = claude_settings_dir / "conversation_settings.json"
            with open(conversation_settings_path, 'w') as f:
                json.dump(_build_minimax_settings("conversation"), f, indent=2)
            logger.info(f"Generated MiniMax conversation settings for environment {environment.id}")

    def _generate_opencode_config_files(
        self,
        instance_dir: Path,
        environment: AgentEnvironment,
        anthropic_api_key: str | None = None,
        openai_api_key: str | None = None,
        openai_compatible_api_key: str | None = None,
        openai_compatible_base_url: str | None = None,
        openai_compatible_model: str | None = None,
        google_api_key: str | None = None,
        model_default_conversation: str | None = None,
        model_default_building: str | None = None,
    ):
        """
        Generate OpenCode config files in the core .opencode folder.

        Creates per-mode config files that are read by the OpenCodeAdapter at
        runtime. Each file combines opencode.json settings with auth credentials
        so the adapter can load everything from a single file.

        Files are placed in /app/core/.opencode/ inside the container
        (host path: instance_dir/app/core/.opencode/).

        Note: Since core files are replaced during rebuild, this method must be
        called AFTER the core files are copied from template.

        Args:
            instance_dir: Environment instance directory
            environment: Environment model
            anthropic_api_key: Anthropic API key
            openai_api_key: OpenAI API key
            openai_compatible_api_key: OpenAI-compatible API key
            openai_compatible_base_url: OpenAI-compatible base URL
            openai_compatible_model: OpenAI-compatible model name
            google_api_key: Google API key
        """
        import json as _json

        sdk_conversation = environment.agent_sdk_conversation or "claude-code/anthropic"
        sdk_building = environment.agent_sdk_building or "claude-code/anthropic"

        # Create .opencode directory inside the instance core folder
        opencode_dir = instance_dir / "app" / "core" / ".opencode"
        opencode_dir.mkdir(parents=True, exist_ok=True)

        def _get_provider_from_sdk(sdk_value: str) -> str:
            """Extract the provider from an SDK value like 'opencode/anthropic'."""
            if "/" in sdk_value:
                return sdk_value.split("/", 1)[1]
            return "anthropic"  # default

        def _build_provider_config(provider: str, model: str, api_key: str | None) -> dict:
            """
            Build the provider section that registers the selected model
            and embeds the API key for authentication.

            OpenCode only recognizes models declared in its built-in list
            or explicitly registered in the provider config.  This ensures
            any model (including newer ones like gpt-5.4-nano) is accepted.

            The API key is written directly into the config so it's available
            immediately when opencode serve starts — no env-var indirection.
            Config files live inside the read-only core volume (0o600 perms).
            """
            # The provider-local model id. For built-in providers that is the
            # part after the provider prefix ("openai/gpt-5.4" → "gpt-5.4").
            # An openai_compatible model is the endpoint's own id, kept whole:
            # a slash in it belongs to the endpoint (OpenRouter's
            # "openai/gpt-5.6-luna"), not to OpenCode's provider prefix.
            if provider == "openai_compatible":
                model_id = model
            elif "/" in model:
                model_id = model.split("/", 1)[1]
            else:
                model_id = model

            # Map our provider names to OpenCode provider IDs.
            # OpenAI-compatible uses a custom provider definition with the
            # @ai-sdk/openai-compatible npm package, registered under a
            # custom key ("custom") rather than the built-in provider name.
            provider_id = {
                "anthropic": "anthropic",
                "openai": "openai",
                "openai_compatible": "custom",
                "google": "google",
            }.get(provider, provider)

            # `name` is display-only for OpenCode. For the internal `custom`
            # key it is the model as selected (e.g. "openai/gpt-5.6-luna",
            # the same as the key), which the adapter reports as the turn's
            # `model`.
            provider_entry: dict = {
                "models": {
                    model_id: {"name": model_id},
                },
            }

            # OpenAI-compatible endpoints are registered as custom providers
            # with the @ai-sdk/openai-compatible package and require baseURL
            # so OpenCode knows where to send requests. Native 2.x keys:
            # `package` (1.x `npm`) and `settings` (1.x `options`).
            if provider == "openai_compatible":
                provider_entry["package"] = "@ai-sdk/openai-compatible"
                provider_entry["name"] = "OpenAI Compatible"

            settings: dict = {}
            if api_key:
                settings["apiKey"] = api_key
            if provider == "openai_compatible" and openai_compatible_base_url:
                settings["baseURL"] = openai_compatible_base_url
            if settings:
                provider_entry["settings"] = settings

            return {provider_id: provider_entry}

        def _build_config(mode: str, sdk_value: str) -> dict:
            """Build a complete opencode config dict for a given mode."""
            provider = _get_provider_from_sdk(sdk_value)

            # Determine model via the central catalog: explicit override →
            # provider+mode catalog default. openai_compatible draws its model
            # from the credential config.
            env_override = (
                environment.model_override_building if mode == "building"
                else environment.model_override_conversation
            )
            # Admin-curated credential default (see admin_curated_model_list).
            # Precedence: env per-mode override → credential default → catalog
            # tier default. Injected as the override only when no env override.
            credential_default = (
                model_default_building if mode == "building"
                else model_default_conversation
            )
            model_override = env_override or credential_default
            model = resolve_model(
                engine="opencode",
                provider=provider,
                mode=mode,
                override=model_override,
                openai_compatible_model=openai_compatible_model,
            )

            # MCP bridge servers expose platform custom tools to OpenCode agents.
            # Server names must match Claude Code's MCP server names so both
            # adapters produce identical tool names (mcp__{server}__{tool}).
            # `codemode: false` keeps each tool a direct `<server>_<tool>` tool;
            # OpenCode 2 otherwise hides config servers behind its Code Mode
            # `execute` tool.
            mcp_bridge_servers: dict[str, dict] = {}
            # Knowledge is a building-mode toolset, as in Claude Code (the
            # mode -> toolset matrix in agent_environment_core.md).
            if mode == "building":
                mcp_bridge_servers["knowledge"] = {
                    "type": "local",
                    "command": [
                        "python3",
                        "/app/core/server/tools/mcp_bridge/knowledge_server.py",
                    ],
                    "codemode": False,
                }
            # Cinna Task Protocol tools (tasks_*) and the other `cinna`
            # toolsets, same server name as the Claude Code in-process server.
            mcp_bridge_servers["cinna"] = {
                "type": "local",
                "command": [
                    "python3",
                    "/app/core/server/tools/mcp_bridge/cinna_server.py",
                ],
                "codemode": False,
            }

            # Register the selected model with OpenCode so it's recognized.
            # OpenCode only knows about its built-in models; any model not in
            # its default list must be declared in the provider config section.
            api_key = {
                "anthropic": anthropic_api_key,
                "openai": openai_api_key,
                "openai_compatible": openai_compatible_api_key,
                "google": google_api_key,
            }.get(provider)
            provider_config = _build_provider_config(provider, model, api_key)

            # For custom providers, the top-level model is the provider key
            # plus the full endpoint id. OpenCode splits on the first "/", so
            # "custom/openai/gpt-5.6-luna" sends "openai/gpt-5.6-luna" to the
            # endpoint. E.g. "granite4:latest" → "custom/granite4:latest".
            if provider == "openai_compatible":
                config_model = f"custom/{model}"
            else:
                # OpenCode's top-level `model` field must be "provider/model".
                # Catalog defaults are already provider-qualified, but a user
                # model override is typically bare (the UI field offers bare
                # ids, e.g. "gpt-5.4-mini"). Add the provider prefix when it's
                # missing — otherwise OpenCode parses the bare id as the
                # provider with an empty model (e.g. "gpt-5.4-mini" →
                # "Model not found: gpt-5.4-mini/.").
                config_model = model if "/" in model else f"{provider}/{model}"

            # Native OpenCode 2.x config (no 1.x keys: `$schema`, `provider`,
            # `permission`, `tools`, `server` are gone; 2.x warns on `server`).
            config = {
                "model": config_model,
                # System prompt delivery: the adapter writes the generated prompt
                # to AGENTS.md in the per-mode runtime dir. The adapter runs
                # OpenCode with OPENCODE_DISABLE_PROJECT_CONFIG=1, so nothing in
                # /app/workspace (AGENTS.md, opencode.json, .opencode/) is read;
                # the prompt reaches the model only through this absolute path.
                # Path template is mirrored from the adapter (see the
                # OPENCODE_RUNTIME_DIR_TEMPLATE note above).
                "instructions": [
                    f"{OPENCODE_RUNTIME_DIR_TEMPLATE.format(mode=mode)}/"
                    f"{OPENCODE_AGENTS_MD_FILENAME}"
                ],
                "providers": provider_config,
                # Ordered ruleset, LAST match wins — so the catch-all allow
                # comes first and anything narrower after it.
                "permissions": [
                    {"action": "*", "resource": "*", "effect": "allow"},
                    # Agent skills are owner-authored or installed through the
                    # plugin pipeline, so invoking one never needs an approval
                    # round-trip.
                    {"action": "skill", "resource": "*", "effect": "allow"},
                    {"action": "external_directory", "resource": "/app/workspace/**", "effect": "allow"},
                    {"action": "external_directory", "resource": "/app/**", "effect": "allow"},
                    {"action": "external_directory", "resource": "/tmp/**", "effect": "allow"},
                ],
                # Hide OpenCode's own hosted (Zen) provider and its free models;
                # a bare 2.x otherwise defaults a session to one of them.
                "policies": [
                    {"action": "provider.use", "resource": "opencode", "effect": "deny"},
                ],
                "mcp": {"servers": mcp_bridge_servers},
                # The agent's own skills are projected into /root/.claude/skills
                # (skills_projection). With the compatibility plugin off,
                # OpenCode 2 no longer scans ~/.claude/skills on its own, so the
                # root is declared here. The adapter appends plugin skill dirs.
                "skills": [OPENCODE_SKILLS_ROOT],
                "update": "disable",
                # The compatibility plugin reads Claude/agents skill folders and
                # project files we do not want leaking into the agent.
                "plugins": ["-opencode.config.compatibility"],
            }

            return config

        # Generate per-mode config directories.
        # Each mode gets its own subdirectory with an opencode.json that the
        # adapter materializes into the mode's runtime dir and points its
        # `opencode acp` process at (OPENCODE_CONFIG). One process per mode,
        # so there is no config sharing or race.
        for mode_name, sdk_id in [("building", sdk_building), ("conversation", sdk_conversation)]:
            if not sdk_id.startswith("opencode"):
                continue

            mode_dir = opencode_dir / mode_name
            mode_dir.mkdir(parents=True, exist_ok=True)

            config = _build_config(mode_name, sdk_id)

            # Write opencode.json — the main config for this mode's server.
            # The API key sits in providers.<id>.settings.apiKey (2.x does no
            # {env:...} substitution), hence the 0o600 below.
            opencode_json_path = mode_dir / "opencode.json"
            with open(opencode_json_path, 'w') as f:
                _json.dump(config, f, indent=2)
            # Restrict permissions — config contains the API key
            opencode_json_path.chmod(0o600)

            logger.info(
                f"Generated OpenCode {mode_name} config for environment {environment.id} "
                f"(model={config.get('model')})"
            )

    def _write_claude_code_hook_settings(self, instance_dir: Path, environment: AgentEnvironment):
        """
        Write the Claude Code PreToolUse hook configuration for credential access detection.

        Creates or updates /root/.claude/settings.json inside the container
        (host path: instance_dir/claude_sessions/settings.json) to include the
        credential_guard_hook.py PreToolUse hook. This path is where the Claude
        CLI "user" setting source resolves settings from.

        The hook script is already present in the core directory (copied from
        app_core_base/core/hooks/credential_guard_hook.py). This method only
        writes the settings.json that activates it.

        If settings.json already exists (e.g., from a previous build), the
        hooks section is merged in without overwriting existing settings.

        Note: Claude Code hooks run on `Bash|Read|Write|Edit` tool calls. The hook
        script exits code 0 (allow) or 2 (block) based on the backend response.

        Args:
            instance_dir: Environment instance directory
            environment: Environment model
        """
        import json

        # Write to claude_sessions/ which is mounted as /root/.claude in the container.
        # The Claude CLI "user" setting source looks at ~/.claude/settings.json.
        claude_settings_dir = instance_dir / "claude_sessions"
        claude_settings_dir.mkdir(parents=True, exist_ok=True)
        settings_path = claude_settings_dir / "settings.json"

        # Load existing settings if present (e.g., MiniMax env config)
        existing_settings: dict = {}
        if settings_path.exists():
            try:
                with open(settings_path, 'r') as f:
                    existing_settings = json.load(f)
            except (json.JSONDecodeError, IOError):
                existing_settings = {}

        # Build hook entry
        credential_hook_entry = {
            "matcher": "Bash|Read|Write|Edit",
            "hooks": [
                {
                    "type": "command",
                    "command": "python3 /app/core/hooks/credential_guard_hook.py"
                }
            ]
        }

        # Deep merge: preserve existing hooks, append credential guard if not present
        existing_hooks = existing_settings.setdefault("hooks", {})
        existing_pre_tool = existing_hooks.setdefault("PreToolUse", [])

        # Avoid duplicating the hook if it's already registered
        already_registered = any(
            entry.get("matcher") == credential_hook_entry["matcher"]
            and any(
                h.get("command", "").endswith("credential_guard_hook.py")
                for h in entry.get("hooks", [])
            )
            for entry in existing_pre_tool
        )
        if not already_registered:
            existing_pre_tool.append(credential_hook_entry)

        merged = existing_settings

        with open(settings_path, 'w') as f:
            json.dump(merged, f, indent=2)

        logger.info(f"Wrote Claude Code hook settings for environment {environment.id}")

    def _allocate_port(self, db_session: Session | None = None) -> int:
        """Allocate an available port.

        The in-memory ``_allocated_ports`` set is per-process (one per worker)
        and resets on restart, so it is NOT an authoritative record of which
        ports are in use. When a DB session is available we seed the set with
        the ports already assigned to existing environments, so allocation
        cannot hand out a port that is already bound by another environment
        (e.g. one created by a different worker, or before the last restart).
        """
        if db_session is not None:
            for assigned in self._assigned_ports_from_db(db_session):
                self._allocated_ports.add(assigned)

        for port in range(self.port_range_start, self.port_range_end):
            if port not in self._allocated_ports:
                self._allocated_ports.add(port)
                return port

        raise Exception("No available ports")

    def _assigned_ports_from_db(self, db_session: Session) -> set[int]:
        """Return the set of ports currently assigned to environments in the DB."""
        assigned: set[int] = set()
        for env in db_session.exec(select(AgentEnvironment)).all():
            port = (env.config or {}).get("port")
            if isinstance(port, int):
                assigned.add(port)
        return assigned

    def _generate_auth_token(
        self, user_id: UUID, env_id: UUID, agent_id: UUID
    ) -> str:
        """
        Generate the scoped JWT authentication token for an agent container.

        The token is bound to exactly one ``(env_id, agent_id, owner_id)`` triple
        and is marked with ``token_type``/``aud == "agent_env"`` so that:

        - the generic ``get_current_user`` dependency **rejects** it (it can no
          longer impersonate the owner on ``CurrentUser`` routes — the
          load-bearing security fix), and
        - the scoped ``AgentEnvContextDep`` is the *only* dependency that
          authenticates it, resolving ``(environment, agent, owner)`` scoped to
          this one install.

        ``sub`` is kept as the owner id so the HMAC role (the token doubles as
        the ``session_context`` signing key) and owner resolution in the scoped
        dep still work. The TTL is bounded (``AGENT_ENV_TOKEN_EXPIRE_DAYS``,
        default 1 year, was effectively 10 years) — the token is rotated on
        every configure anyway, and the per-env ``auth_token_hash`` (rotated with
        it) is the real, immediate revocation anchor, so the TTL is only a
        backstop. 1 year avoids an expiry cliff for ``always_on`` environments
        that never idle-suspend.

        Args:
            user_id: UUID of the agent owner (``sub``)
            env_id: UUID of the environment the token is bound to
            agent_id: UUID of the agent the token is bound to

        Returns:
            JWT token string
        """
        access_token_expires = timedelta(days=settings.AGENT_ENV_TOKEN_EXPIRE_DAYS)
        return security.create_access_token(
            subject=str(user_id),
            expires_delta=access_token_expires,
            extra_claims={
                "token_type": "agent_env",
                "aud": "agent_env",
                "env_id": str(env_id),
                "agent_id": str(agent_id),
            },
        )

    async def copy_workspace_between_environments(
        self,
        source_env: AgentEnvironment,
        target_env: AgentEnvironment
    ) -> bool:
        """
        Copy workspace from source to target environment.

        Used when switching environments for the same agent to maintain workspace
        state. Both envs belong to the SAME install (same user, same agent), so
        this is a full workspace clone — it uses the ENV_MIGRATION profile from
        ``workspace_classification``:

        Copies every top-level ``app/workspace/`` entry EXCEPT the runtime dirs
        ``logs/`` + ``databases/``, the ``app-data/`` bind mount (which follows
        the volume, not the copy), and the ``__init__.py`` template marker. This
        means the bundle-owned set (``scripts/``, ``docs/``, ``knowledge/``,
        ``files/``, ``webapp/``, ``agent_api/``, ``plugins/``, the two
        ``workspace_*.txt`` files) PLUS ``credentials/`` + ``uploads/`` +
        ``artifacts/`` PLUS any
        custom top-level dir the agent created — the old static list missed
        custom dirs.

        ``plugins/`` is a straight copy here (no merge): env-switch is same-user
        same-agent and never cross-revision, so there are no foreign consumer
        plugins to preserve.

        Args:
            source_env: Source environment to copy from
            target_env: Target environment to copy to

        Returns:
            True if copied, False if the source has no instance folder.

        Raises:
            OSError: the copy is incomplete; it stops at the first top-level
                entry that fails.
        """
        from app.services.environments.workspace_classification import (
            WORKSPACE_ROOT_REL,
            iter_env_migration_toplevel,
            safe_copytree,
        )

        source_dir = self.instances_dir / str(source_env.id)
        target_dir = self.instances_dir / str(target_env.id)

        if not source_dir.exists():
            logger.warning(f"Source environment directory not found: {source_dir}")
            return False

        if not target_dir.exists():
            raise FileNotFoundError(f"Instance folder not found: {target_dir}")

        source_workspace = source_dir / WORKSPACE_ROOT_REL
        target_workspace = target_dir / WORKSPACE_ROOT_REL

        def _copy_sync():
            """Synchronous copy operation to run in thread pool."""
            # Top-level symlinks are skipped by iter_env_migration_toplevel and
            # nested ones by safe_copytree — the source workspace is
            # agent-controlled (denylist-bypass / host-exfil guard).
            for src in iter_env_migration_toplevel(source_workspace):
                dst = target_workspace / src.name
                if not (src.is_dir() or src.is_file()):
                    continue  # a socket, pipe or device
                if dst.is_dir() and not dst.is_symlink():
                    shutil.rmtree(dst)
                else:
                    # Also a symlink: copying must not write through it.
                    dst.unlink(missing_ok=True)
                if src.is_dir():
                    safe_copytree(src, dst)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                logger.info(f"Copied {src.name} to target environment")

        # Run blocking I/O operation in thread pool executor
        await asyncio.to_thread(_copy_sync)
        logger.info(f"Workspace copied from environment {source_env.id} to {target_env.id}")
        return True

    async def replace_bundle_content(
        self, environment: AgentEnvironment, snapshot_path: Path
    ) -> None:
        """Replace bundle-owned folders in ``environment`` with snapshot content.

        Called by ``InstallService.apply_update`` to land a new published
        revision on a foreign install. Delegates to
        ``workspace_copy.replace_bundle_content`` which copies/overwrites the
        new snapshot content **and** prunes stale bundle-owned top-level entries
        (D5). Preserves the denylist (``credentials/``, ``app-data/``,
        ``logs/``, ``databases/``, ``uploads/``, ``artifacts/``) and the consumer's own
        ``plugins/`` marketplace dirs. Runs the blocking I/O in a thread pool to
        keep the event loop free.
        """
        from app.services.environments.workspace_copy import (
            replace_bundle_content as _replace_bundle_content,
        )

        await asyncio.to_thread(
            _replace_bundle_content, snapshot_path, environment.id
        )
        logger.info(
            "Replaced bundle content in env %s from snapshot %s",
            environment.id, snapshot_path,
        )
