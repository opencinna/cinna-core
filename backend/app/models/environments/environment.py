import uuid
from datetime import datetime, UTC
from sqlmodel import SQLModel, Field, Column
from sqlalchemy import JSON, Text, DateTime, String
from sqlalchemy.dialects.postgresql import JSONB
import sqlalchemy as sa

# Values of AgentEnvironment.runtime_manifest_source.
RUNTIME_MANIFEST_SOURCE_LIVE = "live"
RUNTIME_MANIFEST_SOURCE_IMAGE = "image"


class AgentEnvironment(SQLModel, table=True):
    __tablename__ = "agent_environment"
    __table_args__ = (
        sa.Index(
            "ix_agent_environment_sync_active",
            "sync_active",
            postgresql_where=sa.text("sync_active = TRUE"),
        ),
        # Partial index for the scheduler's hot-path critical-state check and
        # any admin fleet query — only critical envs are indexed.
        sa.Index(
            "ix_agent_environment_critical_state",
            "critical_state",
            postgresql_where=sa.text("critical_state = true"),
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    agent_id: uuid.UUID = Field(foreign_key="agent.id", ondelete="CASCADE")
    env_name: str  # e.g., "python-env-basic"
    env_version: str = "1.0.0"  # e.g., "1.0.0"
    instance_name: str = "Instance"  # e.g., "Production", "Testing"
    type: str = "docker"  # "docker" | "remote_ssh" | "remote_http" | "kubernetes"
    status: str = "stopped"  # "stopped" | "creating" | "building" | "starting" | "running" | "rebuilding" | "suspended" | "activating" | "error" | "deprecated"
    is_active: bool = Field(default=False)
    status_message: str | None = None  # Detailed status message for UI (e.g., "Building Docker image...")
    # When this environment's lifecycle state last MOVED — either a status
    # change or a progress step within the current status ("Building template
    # image...", "Installing custom packages..."). It is therefore a liveness
    # heartbeat, not just a start timestamp: a slow-but-alive build keeps
    # re-stamping it, while an operation whose process died stops writing
    # entirely. The ONLY honest staleness signal for a transitional status:
    # ``updated_at`` has no ``onupdate`` and the lifecycle never bumps it,
    # ``last_activity_at`` is bumped by usage-intent, and ``last_health_check``
    # is written only on success. Stamped exclusively by
    # ``environment_lifecycle._set_status`` / ``_touch_progress`` — never assign
    # ``status`` or ``status_message`` directly.
    # Consumed by the system status-repair scheduler to find rows abandoned in a
    # transitional state (a backend restart cancels the fire-and-forget lifecycle
    # task via ``CancelledError``, which every ``except Exception`` fallback
    # misses, so the row keeps the transitional status forever).
    status_changed_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    # Critical state — the container is running but a post-start/post-rebuild
    # provisioning step failed (e.g. custom package install, credential sync).
    # Coexists with status="running" (a separate axis from the lifecycle/container
    # status) so sessions/chat/terminals keep working while the env-card surfaces
    # an amber "Action required" warning. Raised/cleared only by the lifecycle.
    critical_state: bool = Field(
        default=False,
        sa_column=Column(sa.Boolean, nullable=False, server_default=sa.false()),
    )
    critical_cause: str | None = Field(
        default=None, sa_column=Column(sa.String(64), nullable=True)
    )  # "package_install_failed" | "system_package_install_failed" | "setup_script_failed"
    # | "credential_sync_failed" | "file_sync_failed" | "provisioning_failed"
    critical_since: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )  # When critical state was entered (onset; stamped only on the False→True transition)
    config: dict = Field(default_factory=dict, sa_column=Column(JSON))
    # SHA-256 hex of the current env auth token (AGENT_AUTH_TOKEN). Set on every
    # configure (create/start/restart/rebuild). AgentEnvContextDep verifies the
    # presented token's sha256 against this column — mutating it (to a new hash
    # or NULL) instantly revokes all previously-issued tokens for this env. The
    # raw token still lives in config["auth_token"] because the inbound-bearer
    # and HMAC-signing roles read it back verbatim; this hash is the authoritative
    # verification + revocation anchor. NULL ⇒ never rotated (grace-window
    # fallback compares against config["auth_token"] verbatim). Internal only —
    # never serialized to clients.
    auth_token_hash: str | None = Field(default=None, index=True, max_length=64)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_health_check: datetime | None = None
    last_activity_at: datetime | None = None  # Last time environment was actively used (message sent, session opened, etc.)
    # SDK selection for agent (immutable after creation)
    agent_sdk_conversation: str | None = None  # "claude-code/anthropic" | "claude-code/minimax" | "opencode/anthropic"
    agent_sdk_building: str | None = None  # "claude-code/anthropic" | "claude-code/minimax" | "opencode/anthropic"
    # Model override per mode (optional; if None, adapter uses its own default)
    model_override_conversation: str | None = None  # e.g., "gpt-4o-mini", "claude-haiku-4-5"
    model_override_building: str | None = None  # e.g., "claude-opus-4", "gpt-4o"
    # AI credential linking (if False, use explicitly linked credentials)
    use_default_ai_credentials: bool = Field(default=True)
    conversation_ai_credential_id: uuid.UUID | None = Field(
        default=None, foreign_key="ai_credential.id", ondelete="SET NULL"
    )
    building_ai_credential_id: uuid.UUID | None = Field(
        default=None, foreign_key="ai_credential.id", ondelete="SET NULL"
    )
    # Agent self-reported status snapshot (from app-data/storage/STATUS.md in workspace)
    status_file_raw: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    status_file_severity: str | None = Field(default=None, sa_column=Column(sa.String(16), nullable=True))
    status_file_summary: str | None = Field(default=None, sa_column=Column(sa.String(512), nullable=True))
    status_file_reported_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    status_file_reported_at_source: str | None = Field(default=None, sa_column=Column(sa.String(16), nullable=True))
    status_file_fetched_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    status_file_prev_severity: str | None = Field(default=None, sa_column=Column(sa.String(16), nullable=True))
    status_file_severity_changed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    # CLI commands cache (from docs/CLI_COMMANDS.yaml in workspace)
    cli_commands_raw: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    cli_commands_parsed: list | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    cli_commands_fetched_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    cli_commands_error: str | None = Field(default=None, sa_column=Column(sa.String(256), nullable=True))
    # Agent Details cache (docs/AGENT_DETAILS.html / .md in workspace). Stores
    # the RESOLVED winner of the two files (format + raw text) plus the C1
    # warning codes; the C4 HTML normalisation runs at serve time, so a rule
    # change needs no refetch. Both NULL = no usable custom file known.
    # Refreshed by ``AgentDetailsCacheService``; read without starting the env.
    agent_details_format: str | None = Field(default=None, sa_column=Column(sa.String(16), nullable=True))
    agent_details_content: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    agent_details_warnings: list | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    agent_details_fetched_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    agent_details_error: str | None = Field(default=None, sa_column=Column(sa.String(256), nullable=True))
    # Agent skills index cache (from workspace ``skills/`` + plugin skills, as
    # reported by env-core ``GET /config/skills``). Mirrors the CLI-commands
    # cache above: env-authoritative, pull-only, refreshed by
    # ``AgentSkillsService``. ``skills_hash`` is the workspace tree hash and is
    # what the refresh short-circuits on, so an unchanged tree costs one HTTP
    # call and no writes.
    skills_parsed: list | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    skills_hash: str | None = Field(default=None, sa_column=Column(sa.String(64), nullable=True))
    skills_fetched_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    skills_error: str | None = Field(default=None, sa_column=Column(sa.String(256), nullable=True))
    # Agent REST API (cinna_api) spec + policy cache. Mirrors the CLI commands
    # cache: the harvested OpenAPI spec and the parsed policy.yaml are cached on
    # the env row so consumers, the spec viewer, and client generation can read
    # the contract without cold-starting a suspended producer or spawning the
    # serving child. Refreshed on the env-core reload notification.
    agent_api_spec_parsed: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    agent_api_spec_fetched_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    agent_api_spec_error: str | None = Field(default=None, sa_column=Column(sa.String(512), nullable=True))
    agent_api_policy_cache: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # Prompt-sync reconcile baselines — the per-environment common-ancestor
    # hash for each bidirectional prompt (the git-merge-base for the three-way
    # reconcile). SHA-256 hex of the last-reconciled normalised content.
    # ``None`` = never reconciled (seeding rule applies; DB wins if non-empty).
    workflow_prompt_synced_hash: str | None = Field(default=None, sa_column=Column(sa.String(64), nullable=True))
    entrypoint_prompt_synced_hash: str | None = Field(default=None, sa_column=Column(sa.String(64), nullable=True))
    refiner_prompt_synced_hash: str | None = Field(default=None, sa_column=Column(sa.String(64), nullable=True))
    # Cinna Task Protocol version of the env-core (``tasks_report`` available
    # from 1). Set when the core files are laid down (create, rebuild) and
    # confirmed by each stream's ``done`` event. 0 = an environment built
    # before the protocol, which keeps session-end auto-completion.
    task_protocol_version: int = Field(
        default=0, sa_column=Column(sa.Integer, nullable=False, server_default="0")
    )
    # CLI live sync tracking
    last_sync_activity_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    sync_active: bool = Field(default=False)
    # Admin-managed build tracking (system-managed, not user-settable)
    last_build_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    current_image_tag: str | None = Field(default=None, sa_column=Column(String(255), nullable=True, index=True))
    # Engine/runtime versions the running env reported (system-managed, never
    # user-settable). Read from env-core ``GET /runtime/manifest`` after every
    # successful start/activate/rebuild bring-up by
    # ``EnvironmentLifecycleManager._record_runtime_manifest``: engine versions
    # come from the live binaries (``live``), falling back to the baked image
    # manifest; ``image_version`` is the manifest's (the Dockerfile's
    # ``LABEL env.version``). When the env moves to an image with no env-core
    # running (a stopped rebuild; a start/activate after an image switch, before
    # the live read) ``_record_image_manifest`` records the image's version
    # LABELs instead. NULL = unknown — built before versioning, or never read.
    # A failed read leaves the stored values alone.
    image_version: str | None = Field(default=None, sa_column=Column(String(32), nullable=True, index=True))
    opencode_version: str | None = Field(default=None, sa_column=Column(String(32), nullable=True, index=True))
    claude_code_version: str | None = Field(default=None, sa_column=Column(String(32), nullable=True, index=True))
    claude_agent_sdk_version: str | None = Field(default=None, sa_column=Column(String(32), nullable=True))
    runtime_manifest: dict | None = Field(default=None, sa_column=Column(JSONB, nullable=True))
    runtime_manifest_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    # Where the stored versions came from: RUNTIME_MANIFEST_SOURCE_LIVE (env-core
    # answered after a bring-up) or RUNTIME_MANIFEST_SOURCE_IMAGE (the image's
    # version LABELs, read without a container — e.g. a stopped rebuild).
    # NULL = never recorded, or recorded live before this column existed.
    runtime_manifest_source: str | None = Field(default=None, sa_column=Column(String(16), nullable=True))
    # Env-core version (``app_core_base/core/VERSION``) copied into the env's
    # workspace, recorded at core copy and confirmed live from
    # ``/runtime/manifest``. NULL = unknown (copied before versioning).
    env_core_version: str | None = Field(default=None, sa_column=Column(String(32), nullable=True))
    # Short content hash of the template env-core at copy time. A hash change
    # without a VERSION change is a drift signal (audit ``meta.core_version_drift``).
    env_core_hash: str | None = Field(default=None, sa_column=Column(String(12), nullable=True))


# Pydantic Schemas
class AgentEnvironmentCreate(SQLModel):
    env_name: str
    env_version: str = "1.0.0"
    instance_name: str = "Instance"
    type: str = "docker"  # "docker" | "remote_ssh" | "remote_http"
    config: dict = {}
    agent_sdk_conversation: str | None = None  # "claude-code/anthropic" | "claude-code/minimax" | "opencode/anthropic"
    agent_sdk_building: str | None = None  # "claude-code/anthropic" | "claude-code/minimax" | "opencode/anthropic"
    # Model override per mode (optional)
    model_override_conversation: str | None = None
    model_override_building: str | None = None
    # AI credential linking
    use_default_ai_credentials: bool = True
    conversation_ai_credential_id: uuid.UUID | None = None
    building_ai_credential_id: uuid.UUID | None = None


class AgentEnvironmentUpdate(SQLModel):
    instance_name: str | None = None
    config: dict | None = None


class AgentEnvironmentReconfigure(SQLModel):
    """Dynamic per-mode reconfiguration payload (SDK / credential / model).

    Mirrors the credential-bearing subset of ``AgentEnvironmentCreate``. Sent by
    the Environments tab when a developer edits a mode badge and rebuilds. Both
    modes are always supplied (the UI seeds the untouched mode from the current
    env), so ``None`` SDK fields mean "keep the env's current value".
    """
    agent_sdk_conversation: str | None = None
    agent_sdk_building: str | None = None
    model_override_conversation: str | None = None
    model_override_building: str | None = None
    use_default_ai_credentials: bool = True
    conversation_ai_credential_id: uuid.UUID | None = None
    building_ai_credential_id: uuid.UUID | None = None
    # When True (default) a rebuild is kicked off immediately after persisting.
    rebuild: bool = True


# ---------------------------------------------------------------------------
# Model health (computed, transient — never persisted)
# ---------------------------------------------------------------------------

class ModelHealthMode(SQLModel):
    """Per-mode model-health entry.

    Computed from the central model catalog + the linked credential's
    discovered-model cache. Purely a read-time signal; never stored.
    """
    mode: str                       # "conversation" | "building"
    model: str                      # effective resolved model (override or catalog default)
    status: str                     # "ok" | "retired_override" | "unknown_model" | "unverified"
    cause: str | None = None        # "stale_default" | "frozen_override" | None
    suggested_model: str | None = None  # tier-appropriate catalog default (when known)
    cta: str | None = None          # plain-language remediation copy for the UI


class ModelHealthPublic(SQLModel):
    """Roll-up of per-mode model health for an environment."""
    has_warning: bool = False
    modes: list[ModelHealthMode] = []


class AgentEnvironmentPublic(SQLModel):
    id: uuid.UUID
    agent_id: uuid.UUID
    env_name: str
    env_version: str
    instance_name: str
    type: str
    status: str
    status_message: str | None
    is_active: bool
    # Critical state (persisted columns — auto-populate from model_validate, no
    # transient attachment needed unlike model_health). True ⇒ container running
    # but env degraded; the frontend renders an amber "Action required" block.
    critical_state: bool = False
    critical_cause: str | None = None
    critical_since: datetime | None = None
    created_at: datetime
    updated_at: datetime
    last_health_check: datetime | None
    last_activity_at: datetime | None
    agent_sdk_conversation: str | None
    agent_sdk_building: str | None
    # Model override per mode (optional)
    model_override_conversation: str | None
    model_override_building: str | None
    # AI credential linking
    use_default_ai_credentials: bool
    conversation_ai_credential_id: uuid.UUID | None
    building_ai_credential_id: uuid.UUID | None
    # Env-core version recorded at core copy / confirmed by the live manifest
    # (read-only; plan D16).
    env_core_version: str | None = None
    # Computed, transient (never persisted) model-health signal. Mirrors the
    # refresh_command_warning precedent on AgentStatusPublic: populated by the
    # route/service builders for list/detail responses; null when not computed.
    model_health: ModelHealthPublic | None = None


class AgentEnvironmentsPublic(SQLModel):
    data: list[AgentEnvironmentPublic]
    count: int


class UsageIntentResponse(SQLModel):
    """Response for a usage-intent signal (REST + WebSocket share this shape).

    ``status`` is ``"activating"`` when a suspended environment's activation was
    triggered in the background, or ``"ok"`` when no action was needed.
    ``environment_id`` is the *resolved* environment id, which may differ from
    the requested one when the request targeted a non-active environment and was
    redirected to the agent's active environment.
    """
    status: str
    message: str
    environment_id: uuid.UUID


# ---------------------------------------------------------------------------
# Admin-only response schemas (no database tables)
# ---------------------------------------------------------------------------

class AdminAgentEnvironmentPublic(AgentEnvironmentPublic):
    """Enriched environment row for the admin console.

    Inherits every field of ``AgentEnvironmentPublic`` and adds admin-only
    enrichment derived from joins (owner, agent) and live computation
    (expected tag, staleness, in-use flag).
    """
    # Admin-specific enrichment
    agent_name: str
    owner_id: uuid.UUID
    owner_email: str
    owner_username: str | None
    owner_workspace_id: uuid.UUID | None
    current_image_tag: str | None
    expected_image_tag: str | None  # None when template directory is missing
    template_hash_current: str | None  # 12-char hash extracted from current_image_tag
    template_hash_expected: str | None  # 12-char hash from TemplateImageService
    is_stale: bool
    in_use: bool
    active_sessions_count: int
    last_build_at: datetime | None
    sync_active: bool
    # Cheap model-health roll-up flag (computed per row in list_environments).
    # True when any mode resolves to a retired/unavailable model. Distinct from
    # is_stale (image-tag staleness → rebuild); this is a config-health signal
    # → reconfigure/restart.
    model_health_warning: bool = False

    # ── Engine/runtime versions (E7) ───────────────────────────────────
    # Recorded values come from the env row (NULL = unknown); expected values
    # are parsed from the template's Dockerfile (None when the template or the
    # LABEL/ARG is missing). ``versions_current`` is True only when image,
    # OpenCode and Claude Code versions are all known and equal their expected
    # values — a NULL never counts as current. A different axis from
    # ``is_stale`` (template hash), which stays unchanged.
    image_version: str | None = None
    expected_image_version: str | None = None
    opencode_version: str | None = None
    expected_opencode_version: str | None = None
    claude_code_version: str | None = None
    expected_claude_code_version: str | None = None
    claude_agent_sdk_version: str | None = None
    runtime_manifest_at: datetime | None = None
    # "live" | "image" | None — see AgentEnvironment.runtime_manifest_source.
    runtime_manifest_source: str | None = None
    versions_current: bool = False

    # ── Bundle install enrichment (from Agent + AgentBundle) ──────────
    # Reverse-DNS bundle identifier of the agent behind this environment.
    # Populated only when the agent is actually linked to a bundle
    # (``Agent.bundle_uuid IS NOT NULL``) — standalone agents carry an
    # internal ``bundle_id`` too, but it names nothing the admin can act on,
    # so it renders as "no bundle" here.
    bundle_id: str | None = None
    is_publisher_install: bool = False
    update_mode: str | None = None
    installed_revision_number: int | None = None
    installed_revision_version: str | None = None
    latest_revision_number: int | None = None
    latest_revision_version: str | None = None
    # True when this environment's agent is a *consumer* install running an
    # older revision than the bundle's latest. Always False for publisher
    # installs and non-bundle agents. A different axis from ``is_stale``
    # (Docker image-tag staleness → rebuild); this is bundle content →
    # apply-update.
    update_available: bool = False


class AdminTemplateInfoPublic(SQLModel):
    """Per-template summary for the admin console."""
    env_name: str
    expected_image_tag: str | None
    expected_hash: str | None
    total_envs: int
    stale_envs: int
    # Expected versions parsed from the template's Dockerfile (None = absent).
    image_version: str | None = None
    opencode_version: str | None = None
    claude_code_version: str | None = None
    claude_agent_sdk_version: str | None = None
    # Envs of this template whose recorded versions are not all current.
    outdated_envs: int = 0


class AdminVersionFacetsPublic(SQLModel):
    """Distinct recorded versions over the whole fleet (before filtering).

    NULL is reported as the literal ``"unknown"``. Each list is sorted newest
    first by semver, with ``"unknown"`` always last.
    """
    image_versions: list[str] = []
    opencode_versions: list[str] = []
    claude_code_versions: list[str] = []


class AdminAgentEnvironmentsPublic(SQLModel):
    """Paginated list response for the admin environments console."""
    data: list[AdminAgentEnvironmentPublic]
    count: int
    stale_count: int
    in_use_count: int
    # Rows with versions_current=False in the filtered, unpaginated set.
    outdated_count: int = 0
    templates: list[AdminTemplateInfoPublic]
    version_facets: AdminVersionFacetsPublic = Field(default_factory=AdminVersionFacetsPublic)


class AdminBulkSkipped(SQLModel):
    """A single environment that was skipped during a bulk rebuild."""
    environment_id: uuid.UUID
    reason: str  # "not_found" | "status_not_allowed"


class AdminBulkRebuildRequest(SQLModel):
    """Request body for bulk rebuild endpoint."""
    # Schema-level cap on batch size is defense-in-depth; the route also enforces
    # settings.ADMIN_ENV_MAX_BULK_SIZE at runtime (which may be lower).
    environment_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=200)


class AdminBulkRebuildResponse(SQLModel):
    """Response from the bulk rebuild endpoint."""
    queued_environment_ids: list[uuid.UUID]
    skipped: list[AdminBulkSkipped]
    # Audit batch shared by every queued rebuild (filter the audit log by it);
    # None when nothing was queued.
    batch_id: uuid.UUID | None = None
