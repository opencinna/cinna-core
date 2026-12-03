"""Vocabulary of the agent-environment audit log.

Every value is a plain string stored as-is; these constants are the single
source for writers (``writer.py``), the noise rule and the catalog endpoint.
"""

from typing import Any

# ── Row kinds ────────────────────────────────────────────────────────────────
KIND_OPERATION = "operation"
KIND_STEP = "step"
KIND_READ = "read"
KIND_EVENT = "event"
KINDS: tuple[str, ...] = (KIND_OPERATION, KIND_STEP, KIND_READ, KIND_EVENT)

# ── Scope ────────────────────────────────────────────────────────────────────
SCOPE_ENVIRONMENT = "environment"
SCOPE_PLATFORM = "platform"

# ── Statuses ─────────────────────────────────────────────────────────────────
STATUS_SUCCESS = "success"
STATUS_ERROR = "error"
STATUS_SKIPPED = "skipped"
STATUS_IN_PROGRESS = "in_progress"
STATUS_INTERRUPTED = "interrupted"
STATUSES: tuple[str, ...] = (
    STATUS_SUCCESS,
    STATUS_ERROR,
    STATUS_SKIPPED,
    STATUS_IN_PROGRESS,
    STATUS_INTERRUPTED,
)

# ── Actor types ──────────────────────────────────────────────────────────────
ACTOR_USER = "user"  # the env owner
ACTOR_ADMIN = "admin"  # a superuser acting on someone else's env
ACTOR_SYSTEM = "system"  # platform internals: cleanup, build discard, plugin sync
ACTOR_SCHEDULER = "scheduler"  # APScheduler jobs
ACTOR_CLI = "cli"  # cinna CLI token
ACTOR_AGENT = "agent"  # an agent acting via agent API / handover
ACTOR_EXTERNAL = "external"  # webhook, A2A, email, guest/webapp
ACTOR_UNKNOWN = "unknown"
ACTOR_TYPES: tuple[str, ...] = (
    ACTOR_USER,
    ACTOR_ADMIN,
    ACTOR_SYSTEM,
    ACTOR_SCHEDULER,
    ACTOR_CLI,
    ACTOR_AGENT,
    ACTOR_EXTERNAL,
    ACTOR_UNKNOWN,
)

# ── Triggers ─────────────────────────────────────────────────────────────────
TRIGGER_OWNER_UI = "owner_ui"
TRIGGER_ADMIN_UI = "admin_ui"
TRIGGER_ADMIN_REBUILD = "admin_rebuild"
TRIGGER_ADMIN_BULK_REBUILD = "admin_bulk_rebuild"
TRIGGER_AGENT_CREATE = "agent_create"
TRIGGER_ENV_SWITCH = "env_switch"
TRIGGER_ENV_RECONFIGURE = "env_reconfigure"
TRIGGER_AGENT_DELETE = "agent_delete"
TRIGGER_USER_CLEANUP = "user_cleanup"
TRIGGER_BUILD_DISCARD = "build_discard"
TRIGGER_BUNDLE_INSTALL = "bundle_install"
TRIGGER_BUNDLE_UPDATE = "bundle_update"
TRIGGER_BUNDLE_AUTO_UPDATE = "bundle_auto_update"
TRIGGER_BUNDLE_GIT_APPLY = "bundle_git_apply"
TRIGGER_PLUGIN_SYNC = "plugin_sync"
TRIGGER_AI_CREDENTIAL_CHANGE = "ai_credential_change"
TRIGGER_SESSION_AUTOWAKE = "session_autowake"
TRIGGER_USAGE_INTENT = "usage_intent"
TRIGGER_AGENT_API_WAKE = "agent_api_wake"
TRIGGER_WEBAPP_WAKE = "webapp_wake"
TRIGGER_STATUS_REFRESH = "status_refresh"
TRIGGER_CRON_RUN = "cron_run"
TRIGGER_CRON_SKIPPED = "cron_skipped"
TRIGGER_WEBHOOK = "webhook"
TRIGGER_SUSPENSION_IDLE = "suspension_idle"
TRIGGER_CLI_SYNC_IDLE = "cli_sync_idle"
TRIGGER_CLI_WAKE = "cli_wake"
TRIGGER_CLI_RESTART = "cli_restart"
TRIGGER_CLI_REBUILD = "cli_rebuild"
TRIGGER_CLI_EXEC = "cli_exec"
TRIGGER_CHAT_COMMAND = "chat_command"
TRIGGER_CONSOLE = "console"
TRIGGER_UNKNOWN = "unknown"
TRIGGERS: tuple[str, ...] = (
    TRIGGER_OWNER_UI,
    TRIGGER_ADMIN_UI,
    TRIGGER_ADMIN_REBUILD,
    TRIGGER_ADMIN_BULK_REBUILD,
    TRIGGER_AGENT_CREATE,
    TRIGGER_ENV_SWITCH,
    TRIGGER_ENV_RECONFIGURE,
    TRIGGER_AGENT_DELETE,
    TRIGGER_USER_CLEANUP,
    TRIGGER_BUILD_DISCARD,
    TRIGGER_BUNDLE_INSTALL,
    TRIGGER_BUNDLE_UPDATE,
    TRIGGER_BUNDLE_AUTO_UPDATE,
    TRIGGER_BUNDLE_GIT_APPLY,
    TRIGGER_PLUGIN_SYNC,
    TRIGGER_AI_CREDENTIAL_CHANGE,
    TRIGGER_SESSION_AUTOWAKE,
    TRIGGER_USAGE_INTENT,
    TRIGGER_AGENT_API_WAKE,
    TRIGGER_WEBAPP_WAKE,
    TRIGGER_STATUS_REFRESH,
    TRIGGER_CRON_RUN,
    TRIGGER_CRON_SKIPPED,
    TRIGGER_WEBHOOK,
    TRIGGER_SUSPENSION_IDLE,
    TRIGGER_CLI_SYNC_IDLE,
    TRIGGER_CLI_WAKE,
    TRIGGER_CLI_RESTART,
    TRIGGER_CLI_REBUILD,
    TRIGGER_CLI_EXEC,
    TRIGGER_CHAT_COMMAND,
    TRIGGER_CONSOLE,
    TRIGGER_UNKNOWN,
)

# ── Actions ──────────────────────────────────────────────────────────────────
ACTION_CREATE = "create"
ACTION_START = "start"
ACTION_STOP = "stop"
ACTION_SUSPEND = "suspend"
ACTION_WAKE = "wake"
ACTION_RESTART = "restart"
ACTION_REBUILD = "rebuild"
ACTION_DELETE = "delete"
ACTION_DISCARD = "discard"
LIFECYCLE_ACTIONS: tuple[str, ...] = (
    ACTION_CREATE,
    ACTION_START,
    ACTION_STOP,
    ACTION_SUSPEND,
    ACTION_WAKE,
    ACTION_RESTART,
    ACTION_REBUILD,
    ACTION_DELETE,
    ACTION_DISCARD,
)

# Step actions (kept verbatim from the pre-audit action log; "rebuild" is
# also a lifecycle action).
ACTION_SETUP_AFTER_REBUILD = "setup_after_rebuild"
ACTION_PACKAGE_INSTALL = "package_install"
ACTION_SYSTEM_PACKAGE_INSTALL = "system_package_install"
ACTION_WORKSPACE_SETUP_SCRIPT = "workspace_setup_script"
ACTION_WORKSPACE_SETUP = "workspace_setup"
ACTION_CREDENTIAL_SYNC = "credential_sync"
ACTION_FILE_SYNC = "file_sync"
ACTION_PROVISIONING = "provisioning"
ACTION_CRON_SKIPPED = "cron_skipped"
STEP_ACTIONS: tuple[str, ...] = (
    ACTION_REBUILD,
    ACTION_SETUP_AFTER_REBUILD,
    ACTION_PACKAGE_INSTALL,
    ACTION_SYSTEM_PACKAGE_INSTALL,
    ACTION_WORKSPACE_SETUP_SCRIPT,
    ACTION_WORKSPACE_SETUP,
    ACTION_CREDENTIAL_SYNC,
    ACTION_FILE_SYNC,
    ACTION_PROVISIONING,
    ACTION_CRON_SKIPPED,
)

# Audited reads.
ACTION_TERMINAL_SESSION = "terminal_session"
ACTION_LOGS_FOLLOW = "logs_follow"
ACTION_LOGS_SNAPSHOT = "logs_snapshot"
ACTION_CLI_EXEC = "cli_exec"
ACTION_RUN_COMMAND = "run_command"
READ_ACTIONS: tuple[str, ...] = (
    ACTION_TERMINAL_SESSION,
    ACTION_LOGS_FOLLOW,
    ACTION_LOGS_SNAPSHOT,
    ACTION_CLI_EXEC,
    ACTION_RUN_COMMAND,
)

# Every distinct action, ordered lifecycle → steps → reads (for filter lists).
ACTIONS: tuple[str, ...] = tuple(
    dict.fromkeys(LIFECYCLE_ACTIONS + STEP_ACTIONS + READ_ACTIONS)
)

# ── Noise rule (§3.4) ────────────────────────────────────────────────────────
# Routine power-state actions are noise unless a human asked for them directly.
_NOISY_ACTIONS = frozenset({ACTION_START, ACTION_STOP, ACTION_SUSPEND, ACTION_WAKE})
_EXPLICIT_TRIGGERS = frozenset(
    {TRIGGER_OWNER_UI, TRIGGER_ADMIN_UI, TRIGGER_CLI_RESTART, TRIGGER_CLI_WAKE}
)
_NEVER_NOISE_STATUSES = frozenset({STATUS_ERROR, STATUS_INTERRUPTED})


def is_noise(kind: str, action: str, trigger: str, status: str) -> bool:
    """Whether a row is hidden from the default admin list.

    Reads are noise; so are start/stop/suspend/wake not triggered explicitly
    from the owner/admin UI or the CLI. Errors and interruptions never are.
    """
    if status in _NEVER_NOISE_STATUSES:
        return False
    if kind == KIND_READ:
        return True
    return action in _NOISY_ACTIONS and trigger not in _EXPLICIT_TRIGGERS


# ── Versions snapshot (§3.5) ─────────────────────────────────────────────────
def snapshot_versions(env: Any) -> dict[str, Any]:
    """The env's recorded image/engine/core versions, as stored on the row.

    ``env`` is an ``AgentEnvironment`` (typed loosely so a detached or stub
    object works); missing attributes read as ``None``.
    """

    def _get(name: str) -> Any:
        return getattr(env, name, None)

    return {
        "image_tag": _get("current_image_tag"),
        "image_version": _get("image_version"),
        "env_version": _get("env_version"),
        "env_core": _get("env_core_version"),
        "env_core_hash": _get("env_core_hash"),
        "opencode": _get("opencode_version"),
        "claude_code": _get("claude_code_version"),
        "claude_agent_sdk": _get("claude_agent_sdk_version"),
        "source": _get("runtime_manifest_source"),
    }
