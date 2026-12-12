"""
OpenCode SDK Adapter (OpenCode 2 over ACP)

Drives ``opencode acp`` — one process per mode — over JSON-RPC 2.0 on stdio
(``acp_client.py``). Event translation is delegated to
OpenCodeEventTransformer.

Supported providers (determined at runtime from the linked credential):
- opencode/anthropic, opencode/openai, opencode/openai_compatible,
  opencode/google, opencode (default → Anthropic)

The credential's API key and endpoint are baked by the backend into the
per-mode config files at /app/core/.opencode/{mode}/opencode.json (native
OpenCode 2.x shape). At process start the adapter materializes that file into
the writable runtime dir /tmp/.opencode_{mode}/ with the active plugins' MCP
servers and skill dirs merged in, and points the process at it.

Process (one per mode, started lazily, kept across turns):
    env: OPENCODE_CONFIG, OPENCODE_CONFIG_DIR, OPENCODE_DB,
         OPENCODE_DISABLE_PROJECT_CONFIG=1, CINNA_SESSION_CONTEXT_PATH,
         CINNA_OPENCODE_MODE
    initialize (declares elicitation.form) → session/new | session/load
    (cwd /app/workspace) → session/prompt → session/update notifications …
    → prompt result {stopReason, usage}

Sessions (plan §1, E3):
    no session_id                         → session/new
    session_id, session_protocol != "acp" → session/new + SYSTEM
        engine_session_reset (reason "pre_acp_session"); a 1.x id is never
        loaded
    session_id, session_protocol == "acp" → session/load (its replay is
        dropped); any load error → session/new + reset (reason "load_failed")
    Every event with a session_id carries metadata.session_protocol = "acp".

Questions: OpenCode's question tool asks via an inbound ``elicitation/create``.
The adapter emits the askuserquestion TOOL_USE + DONE, ends the backend turn
and keeps the request (and the prompt) open; the next message for that session
answers it (``{action: "accept", content: {q0: …}}``) and the same prompt
resumes. A process restart loses the open request; the answer then goes out as
a plain prompt.

Denies: a config deny fails the tool call and the turn continues. A
permission *ask* (not produced by core's config, but possible from engine
defaults) is rejected — there is no one to answer it headless — which ends the
prompt ``cancelled``; core then re-prompts at most
OPENCODE_DENY_REPROMPT_LIMIT times so the agent continues without the tool.

Session context (written before each message for MCP bridge servers):
    /tmp/.opencode_{mode}/session_context.json
"""

import asyncio
import json
import logging
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from .acp_client import AcpClient, AcpError, AcpProcessExited
from .base import (
    BaseSDKAdapter,
    SDKEvent,
    SDKEventType,
    SDKConfig,
    AdapterRegistry,
)
from .opencode_event_transformer import (
    OpenCodeEventTransformer,
    OPENCODE_QUESTION_REQUEST_ID_KEY,
)
from .tool_name_registry import (
    CINNA_API_REQUEST_TOOL_NAMES_CLAUDE,
    CINNA_ARTIFACT_TOOL_NAMES_CLAUDE,
    CINNA_CAPABILITY_TOOL_NAMES_CLAUDE,
    CINNA_DASHBOARD_TOOL_NAMES_CLAUDE,
    CINNA_MESSAGE_TOOL_NAMES_CLAUDE,
    CINNA_TASK_TOOL_NAMES_CLAUDE,
    OPENCODE_BUILTIN_TOOLS,
)
from .usage_metadata import (
    ENGINE_OPENCODE,
    add_usage,
    build_turn_metadata,
    usage_from_acp,
)
from .. import runtime_manifest
from ..prompt_generator import PromptGenerator
from ..active_session_manager import active_session_manager
from ..agent_env_service import AgentEnvService
from ..tools.cinna_api_requests_protocol import api_requests_schema_path, serves_agent_api
from ..tools.cinna_capabilities_protocol import capabilities_schema_path
from ..tools.cinna_dashboards_protocol import (
    dashboards_schema_path,
    verified_dashboard_id,
    verified_session_context,
)
from ..tools.cinna_messages_protocol import messages_schema_path

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

OPENCODE_CONFIG_DIR = Path("/app/core/.opencode")

# The opencode_sessions volume (general-env/docker-compose.template.yml). A
# missing parent directory kills the engine silently, so it is created first.
OPENCODE_DB_PATH = Path(os.getenv("OPENCODE_DB_PATH", "/root/.local/share/opencode/opencode.db"))

# How long to wait for a terminated engine to exit before killing it
OPENCODE_STOP_TIMEOUT = 10

# The adapter speaks OpenCode 2's ACP only; an older engine (an image built
# before the upgrade, running this core) is refused at spawn with this text.
OPENCODE_MIN_MAJOR = 2
OPENCODE_UNSUPPORTED_MESSAGE = (
    "This environment runs an image from before OpenCode 2. "
    "Rebuild it from Admin → Agent Environments."
)


class OpenCodeVersionUnsupported(RuntimeError):
    """The engine's `agentInfo.version` major is below OPENCODE_MIN_MAJOR."""


def _version_major(version: Optional[str]) -> Optional[int]:
    """Leading integer of a version string ("2.2.5" -> 2); None when unreadable."""
    if not isinstance(version, str):
        return None
    head = version.strip().lstrip("vV").split(".", 1)[0]
    return int(head) if head.isdigit() else None


# How long `initialize` / `session/new` / `session/load` may take
OPENCODE_STARTUP_TIMEOUT = 60
OPENCODE_SESSION_TIMEOUT = 60

# How long to wait without any session update before timing the turn out.
OPENCODE_PROGRESS_TIMEOUT = 120  # seconds

# After `session/cancel`, how long to wait for the prompt to answer `cancelled`
OPENCODE_CANCEL_GRACE = 10  # seconds

# Early exits retried per spawn: several `acp` processes starting together on a
# fresh database race in its bootstrap (rc 1, "Standalone server exited before
# reporting readiness"). Spawns are also serialised (see _spawn_lock).
OPENCODE_SPAWN_RETRIES = 3
# A question parked this long is taken as left in an abandoned chat.
ABANDONED_QUESTION_SECONDS = 30 * 60.0

# A config server's tools/list lands just before `session/new` answers, but a
# prompt sent at once can still miss the server's tools (probed on 2.2.5);
# 300 ms after the first session of a process was always enough.
OPENCODE_MCP_SETTLE_S = 0.3

OPENCODE_DENY_REPROMPT_LIMIT = 3
OPENCODE_DENY_REPROMPT_TEXT = (
    "The tool call was denied. This was not a request to stop; continue without it."
)

# The marker the backend stores next to external_session_id
# (session_metadata["external_session_protocol"]) for a 2.x session.
SESSION_PROTOCOL_ACP = "acp"
ENGINE_SESSION_RESET_SUBTYPE = "engine_session_reset"

# Per-mode opencode runtime dir (writable, unlike the read-only core config
# volume). Holds the materialized opencode.json, the per-request AGENTS.md, and
# session_context.json. `{mode}` is formatted in.
#
# COUPLING (host ⇄ container): the host-side config generator in
# ``app/services/environments/environment_lifecycle.py`` bakes the absolute
# AGENTS.md path under this dir into opencode.json's ``instructions`` so the
# system prompt loads (the process runs with OPENCODE_DISABLE_PROJECT_CONFIG=1,
# so nothing under /app/workspace is read). That module runs on the host and
# cannot import this one, so it MIRRORS these two constants — keep them in sync.
OPENCODE_RUNTIME_DIR_TEMPLATE = "/tmp/.opencode_{mode}"
OPENCODE_AGENTS_MD_FILENAME = "AGENTS.md"

# The agent's own skills are projected here (skills_projection); OpenCode 2 only
# scans what `skills` lists. Mirrored by OPENCODE_SKILLS_ROOT on the host side.
OPENCODE_SKILLS_ROOT = "/root/.claude/skills"

# Per-OpenCode-session copies of session_context.json, keyed by session id
# (resolved by the cinna bridge from the id the session plugin stamps on a call).
SESSION_CONTEXT_DIRNAME = "session_context"

# No session plugin: OpenCode 2 sends the calling session id with every MCP
# tools/call (`_meta["ai.opencode/sessionID"]`), which the cinna bridge reads.
# 1.x's cinna_session_plugin.js would not load under 2.x (a plugin must be a
# directory exporting a default definition).

# Native config entries every runtime config carries (see _native_config).
_COMPATIBILITY_PLUGIN_OFF = "-opencode.config.compatibility"
_ZEN_PROVIDER_DENY = {"action": "provider.use", "resource": "opencode", "effect": "deny"}

# 1.x permission names → 2.x action names
_LEGACY_PERMISSION_ACTIONS = {"bash": "shell", "write": "edit", "patch": "edit", "task": "subagent"}

# Serialises engine spawns across both modes (one process, one event loop):
# concurrent first starts on a fresh database lose one start in two.
_spawn_lock: Optional[asyncio.Lock] = None


def _get_spawn_lock() -> asyncio.Lock:
    global _spawn_lock
    if _spawn_lock is None:
        _spawn_lock = asyncio.Lock()
    return _spawn_lock


def _is_safe_session_id(session_id: Optional[str]) -> bool:
    """An OpenCode session id usable as a file name (``ses_…``: letters, digits, ``_``, ``-``)."""
    return bool(session_id) and all((ch.isascii() and ch.isalnum()) or ch in "_-" for ch in session_id) and len(session_id) <= 128


def _prune_session_contexts(runtime_dir: Path) -> int:
    """Remove every per-session context file under ``runtime_dir``; returns how many.

    Called when this mode's engine starts: no turn of this mode is in flight
    then, and every message rewrites its session's file before it is sent, so
    none of the old files is still needed.
    """
    removed = 0
    directory = runtime_dir / SESSION_CONTEXT_DIRNAME
    if not directory.is_dir():
        return 0
    for path in directory.glob("*.json"):
        try:
            path.unlink()
            removed += 1
        except OSError as exc:
            logger.warning("Could not remove %s: %s", path.name, exc)
    return removed


# ---------------------------------------------------------------------------
# Config helpers (native 2.x shape)
# ---------------------------------------------------------------------------

def native_mcp_server(entry: dict) -> dict:
    """A 1.x-style MCP entry (``enabled``) → native 2.x (``disabled``), Code Mode off."""
    server = dict(entry)
    if "enabled" in server:
        server["disabled"] = not bool(server.pop("enabled"))
    server["codemode"] = False
    return server


def _legacy_permissions(permission: Any) -> list[dict]:
    """1.x ``permission`` map → 2.x ordered ``permissions`` list (catch-all first)."""
    if isinstance(permission, str):
        return [{"action": "*", "resource": "*", "effect": permission}]
    if not isinstance(permission, dict):
        return []
    rules: list[dict] = []
    if isinstance(permission.get("*"), str):
        rules.append({"action": "*", "resource": "*", "effect": permission["*"]})
    for name, value in permission.items():
        if name == "*":
            continue
        action = _LEGACY_PERMISSION_ACTIONS.get(name, name)
        if isinstance(value, str):
            rules.append({"action": action, "resource": "*", "effect": value})
        elif isinstance(value, dict):
            for resource, effect in value.items():
                if isinstance(effect, str):
                    rules.append({"action": action, "resource": str(resource), "effect": effect})
    return rules


def _legacy_providers(provider: Any) -> dict:
    """1.x ``provider`` map → 2.x ``providers`` (``npm``→``package``, ``options``→``settings``)."""
    if not isinstance(provider, dict):
        return {}
    providers: dict = {}
    for provider_id, entry in provider.items():
        if not isinstance(entry, dict):
            continue
        native = dict(entry)
        if "npm" in native:
            native["package"] = native.pop("npm")
        if "options" in native:
            native["settings"] = native.pop("options")
        providers[provider_id] = native
    return providers


def _native_config(config: dict) -> dict:
    """Bring a base config to the native 2.x shape core relies on.

    The backend writes native 2.x; this also upgrades a config written for
    OpenCode 1.x (an environment whose config was not regenerated), so the
    process never runs with the compatibility plugin, Zen models or Code Mode
    on. Idempotent on a native config.
    """
    config = dict(config)
    for legacy_key in ("$schema", "server", "tools"):
        config.pop(legacy_key, None)
    if "permission" in config:
        legacy_rules = _legacy_permissions(config.pop("permission"))
        config.setdefault("permissions", legacy_rules)
    if "provider" in config:
        legacy_providers = _legacy_providers(config.pop("provider"))
        providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}
        config["providers"] = {**legacy_providers, **providers}

    mcp = config.get("mcp")
    if isinstance(mcp, dict):
        servers = mcp.get("servers") if isinstance(mcp.get("servers"), dict) else {
            key: value for key, value in mcp.items() if isinstance(value, dict)
        }
        config["mcp"] = {
            **{k: v for k, v in mcp.items() if k != "servers" and not isinstance(v, dict)},
            "servers": {name: native_mcp_server(entry) for name, entry in servers.items()},
        }
    else:
        config["mcp"] = {"servers": {}}

    skills = config.get("skills")
    if isinstance(skills, dict):
        paths = skills.get("paths")
        skills = [p for p in paths if isinstance(p, str)] if isinstance(paths, list) else []
    elif not isinstance(skills, list):
        skills = []
    if OPENCODE_SKILLS_ROOT not in skills:
        skills = [OPENCODE_SKILLS_ROOT, *skills]
    config["skills"] = skills

    plugins = config.get("plugins")
    plugins = [p for p in plugins if isinstance(p, str)] if isinstance(plugins, list) else []
    legacy_plugins = config.pop("plugin", None)
    if isinstance(legacy_plugins, list):
        plugins.extend(p for p in legacy_plugins if isinstance(p, str) and p not in plugins)
    if _COMPATIBILITY_PLUGIN_OFF not in plugins:
        plugins.insert(0, _COMPATIBILITY_PLUGIN_OFF)
    config["plugins"] = plugins

    policies = config.get("policies")
    policies = list(policies) if isinstance(policies, list) else []
    if _ZEN_PROVIDER_DENY not in policies:
        policies.append(dict(_ZEN_PROVIDER_DENY))
    config["policies"] = policies
    config.pop("disabled_providers", None)

    config.setdefault("update", "disable")
    return config


def configured_model(config: dict) -> Optional[str]:
    """The config's top-level model as ``provider/model`` (2.x may write a dict)."""
    model = config.get("model")
    if isinstance(model, str) and model:
        return model
    if isinstance(model, dict):
        provider_id, model_id = model.get("providerID"), model.get("model")
        if provider_id and model_id:
            return f"{provider_id}/{model_id}"
    return None


# Core's provider key for an OpenAI-compatible credential (the backend's
# _build_provider_config). Internal: never part of the model a user selected.
CUSTOM_PROVIDER_ID = "custom"


def reported_model(config: dict) -> Optional[str]:
    """The model a turn's metadata names: the one selected for the agent.

    Built-in providers report the config model (``openai/gpt-5.6-luna``).
    The ``custom`` provider is core's internal key, so it reports the selected
    id the backend keeps as the registered model's ``name``, falling back to
    the bare model id.
    """
    model = configured_model(config)
    if not model:
        return None
    provider_id, _, model_id = model.partition("/")
    if provider_id != CUSTOM_PROVIDER_ID:
        return model
    providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}
    custom = providers.get(CUSTOM_PROVIDER_ID) if isinstance(providers.get(CUSTOM_PROVIDER_ID), dict) else {}
    models = custom.get("models") if isinstance(custom.get("models"), dict) else {}
    entry = models.get(model_id) if isinstance(models.get(model_id), dict) else {}
    name = entry.get("name")
    return name if isinstance(name, str) and name else (model_id or None)


# ---------------------------------------------------------------------------
# Question answers
# ---------------------------------------------------------------------------

def build_question_answer(
    message: str,
    questions: list[dict],
    session_state: Optional[dict] = None,
) -> dict:
    """Map the user's reply onto the elicitation form's fields.

    ``questions`` come from OpenCodeEventTransformer.question_events (each has
    its form ``field``: ``q0``, ``q1``…, with a free-text ``<field>_custom``).

    Sources, in order:
    1. ``session_state["question_answers"]``: per-question lists of labels.
    2. The chat text the answer modal sends — one block per question joined by
       a blank line: ``<question>\\nAnswer: <label>`` (or ``Custom answer: …``),
       multi-select ``<question>\\nAnswers:\\n- <label>…``.
    3. Anything else: the whole text as the first question's free-text answer.
    """
    content: dict = {}
    if not questions:
        return content

    def _assign(question: dict, picked: list[str], custom: list[str]) -> None:
        field_name = question["field"]
        labels = {o.get("label") for o in question.get("options") or []}
        chosen = [p for p in picked if p in labels]
        custom = custom + [p for p in picked if p not in labels]
        if chosen:
            content[field_name] = chosen if question.get("multiSelect") else chosen[0]
        if custom:
            content[f"{field_name}_custom"] = "\n".join(c for c in custom if c)

    structured = (session_state or {}).get("question_answers") if isinstance(session_state, dict) else None
    if isinstance(structured, list) and structured and all(isinstance(a, list) for a in structured):
        for question, answer in zip(questions, structured):
            _assign(question, [str(item) for item in answer], [])
        return content

    by_text = {q.get("question", "").strip(): q for q in questions}
    matched = False
    for block in message.split("\n\n"):
        lines = [line.rstrip() for line in block.strip().splitlines()]
        if len(lines) < 2 or lines[0].strip() not in by_text:
            continue
        question = by_text[lines[0].strip()]
        picked: list[str] = []
        custom: list[str] = []
        if lines[1].startswith("Answer:"):
            value = lines[1][len("Answer:"):].strip()
            if value.startswith("Custom answer:"):
                custom.append(value[len("Custom answer:"):].strip())
            elif value:
                picked.append(value)
        elif lines[1].startswith("Answers:"):
            for line in lines[2:]:
                item = line.lstrip("- ").strip()
                if item.startswith("Custom answer:"):
                    custom.append(item[len("Custom answer:"):].strip())
                elif item:
                    picked.append(item)
        if picked or custom:
            _assign(question, picked, custom)
            matched = True
    if matched:
        return content

    text = message.strip()
    if text:
        _assign(questions[0], [text], [])
    return content


# ---------------------------------------------------------------------------
# Prompt runs
# ---------------------------------------------------------------------------

@dataclass
class _PromptRun:
    """One prompt of one session, possibly spanning backend turns (a question)."""

    session_id: str
    client: AcpClient
    generation: int
    cost_baseline: Optional[float]
    # One per run: concurrent sessions of a mode must not share text buffers
    transformer: OpenCodeEventTransformer
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    future: Optional[asyncio.Future] = None
    usage: Optional[dict] = None
    cancel_requested: bool = False
    cancel_requested_at: float = 0.0
    rejected: bool = False
    reprompts: int = 0
    streaming: bool = False
    # (JSON-RPC request id, normalized questions) of an open elicitation
    pending_question: Optional[tuple[Any, list[dict]]] = None
    question_at: float = 0.0  # time.monotonic() when it was parked


def _question_holds_restart(run: "_PromptRun") -> bool:
    """A parked question holds a restart back, unless it is long abandoned."""
    return run.pending_question is not None and (
        time.monotonic() - run.question_at < ABANDONED_QUESTION_SECONDS
    )


def _turn_cost(baseline: Optional[float], current: Optional[float]) -> Optional[float]:
    """Growth of the session's cumulative cost; ``None`` when it cannot be known."""
    if baseline is None or current is None or current <= 0:
        return None
    growth = current - baseline
    if growth <= 0:
        # Fell (another process's reading) or did not move (no model request
        # was reported, e.g. a cancel mid-stream): unknown, not free.
        return None
    return round(growth, 10)


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------

@AdapterRegistry.register
class OpenCodeAdapter(BaseSDKAdapter):
    """
    OpenCode adapter — drives one ``opencode acp`` process per mode.

    Each mode (building / conversation) gets its own adapter instance (via
    SDKManager caching) with its own process and runtime dir.
    """

    _turns_under_way = 0

    ADAPTER_TYPE = "opencode"
    SUPPORTED_PROVIDERS = [
        "anthropic", "openai", "openai_compatible",
        "google", "default",
    ]

    def __init__(self, config: SDKConfig):
        super().__init__(config)

        # Agent env service for plugin management (mirrors ClaudeCodeAdapter)
        self.agent_env_service = AgentEnvService(self.workspace_dir)

        self.prompt_generator = PromptGenerator(
            self.workspace_dir,
            supports_skills=self.SUPPORTS_SKILLS,
            active_plugins_for_mode=self.agent_env_service.get_active_plugins_for_mode,
        )

        self._client: Optional[AcpClient] = None
        self._generation = 0
        self._start_lock = asyncio.Lock()
        self._agent_version: Optional[str] = None
        self._configured_model: Optional[str] = None
        # Sessions created or loaded in the current process (no reload needed)
        self._live_sessions: set[str] = set()
        # Sessions whose session/load is in flight: their replay is dropped
        self._loading: set[str] = set()
        # Whether the MCP settle after the first session of a process was paid
        self._settled = False
        # Latest cumulative usage_update cost.amount per session (this process)
        self._cost_latest: dict[str, float] = {}
        # Prompt runs by session id (streaming, or parked on a question)
        self._runs: dict[str, _PromptRun] = {}
        # Set when the skills projection changed while a turn was running; the
        # process restarts at the next turn start that finds it idle.
        self._restart_wanted = False
        # Turns that have started and not ended, from before the engine starts.
        self._turns_under_way = 0

        self._mode: Optional[str] = None
        self._runtime_dir: Optional[Path] = None

        # Plugin capabilities OpenCode can't map (skills/agents/hooks), collected
        # at process start for non-blocking reporting at session start. List of
        # {plugin_name, marketplace_name, capability, message}.
        self._plugin_unsupported: list[dict] = []

        self._event_transformer = OpenCodeEventTransformer(self.workspace_dir)

        # Strong references to fire-and-forget background tasks
        self._background_tasks: set[asyncio.Task] = set()

    def _resolve_mode(self, mode: str) -> None:
        """Resolve the per-mode runtime dir on first use (one adapter per mode)."""
        if self._mode == mode:
            return
        self._mode = mode
        self._runtime_dir = Path(OPENCODE_RUNTIME_DIR_TEMPLATE.format(mode=mode))

    # ------------------------------------------------------------------
    # Process management
    # ------------------------------------------------------------------

    def _process_env(self) -> dict[str, str]:
        return {
            **os.environ,
            "OPENCODE_CONFIG": str(self._runtime_dir / "opencode.json"),
            "OPENCODE_CONFIG_DIR": str(self._runtime_dir),
            "OPENCODE_DB": str(OPENCODE_DB_PATH),
            # Nothing under /app/workspace (AGENTS.md, opencode.json, .opencode/)
            # is read; the system prompt arrives through `instructions`.
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            # MCP bridge servers inherit these: they read session_context.json
            # by absolute path, and the cinna bridge serves the dashboard tile
            # tools in conversation only.
            "CINNA_SESSION_CONTEXT_PATH": str(self._runtime_dir / "session_context.json"),
            "CINNA_OPENCODE_MODE": self._mode or "",
        }

    def _prepare_runtime_dir(self) -> None:
        """Runtime dir, static config links, materialized opencode.json, DB parent."""
        self._runtime_dir.mkdir(parents=True, exist_ok=True)
        _prune_session_contexts(self._runtime_dir)
        mode_config_dir = OPENCODE_CONFIG_DIR / self._mode
        if mode_config_dir.is_dir():
            for config_file in mode_config_dir.iterdir():
                if not config_file.is_file() or config_file.name == "opencode.json":
                    continue
                link = self._runtime_dir / config_file.name
                if not link.exists():
                    link.symlink_to(config_file)
        self._plugin_unsupported = self._materialize_opencode_config(mode_config_dir)
        OPENCODE_DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    async def _spawn(self) -> None:
        """Start this mode's engine and complete `initialize` (caller holds _start_lock)."""
        # A request for a restart made from here on is for the next start.
        self._restart_wanted = False
        await asyncio.to_thread(self._prepare_runtime_dir)
        env = self._process_env()
        self._generation += 1
        generation = self._generation
        last_error: Optional[BaseException] = None

        async with _get_spawn_lock():
            for attempt in range(OPENCODE_SPAWN_RETRIES + 1):
                client = AcpClient(
                    ["opencode", "acp"],
                    env=env,
                    cwd=str(self._runtime_dir),
                    on_notification=lambda method, params, g=generation: self._on_notification(g, method, params),
                    on_request=lambda rid, method, params, g=generation: self._on_request(g, rid, method, params),
                    name=f"opencode acp ({self._mode})",
                )
                await client.start()
                try:
                    init = await client.request(
                        "initialize",
                        {
                            "protocolVersion": 1,
                            "clientCapabilities": {"elicitation": {"form": {}}},
                            "clientInfo": {"name": "cinna-core", "version": "2"},
                        },
                        timeout=OPENCODE_STARTUP_TIMEOUT,
                    )
                except AcpProcessExited as exc:
                    last_error = exc
                    logger.warning(
                        "opencode acp (%s) exited during start, attempt %d/%d: %s",
                        self._mode, attempt + 1, OPENCODE_SPAWN_RETRIES + 1, exc,
                    )
                    await client.stop(OPENCODE_STOP_TIMEOUT)
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                except (AcpError, asyncio.TimeoutError) as exc:
                    await client.stop(OPENCODE_STOP_TIMEOUT)
                    raise RuntimeError(f"opencode acp initialize failed: {exc}") from exc
                break
            else:
                raise RuntimeError(f"opencode acp did not start: {last_error}")

        agent_info = (init or {}).get("agentInfo") or {}
        self._agent_version = agent_info.get("version") if isinstance(agent_info, dict) else None
        major = _version_major(self._agent_version)
        if major is not None and major < OPENCODE_MIN_MAJOR:
            logger.error(
                "opencode acp (%s) reports version %s; this core needs %d.x or later",
                self._mode, self._agent_version, OPENCODE_MIN_MAJOR,
            )
            await client.stop(OPENCODE_STOP_TIMEOUT)
            raise OpenCodeVersionUnsupported(OPENCODE_UNSUPPORTED_MESSAGE)
        self._client = client
        self._settled = False
        self._live_sessions.clear()
        self._loading.clear()
        self._cost_latest.clear()
        self._event_transformer.event_logger.log_send(
            "initialize", {"mode": self._mode, "agent_version": self._agent_version}
        )
        logger.info(
            "opencode acp ready for mode=%s (pid=%s, version=%s)",
            self._mode, client.pid, self._agent_version,
        )
        self._spawn_background(self._watch_process(client, generation))

    async def _watch_process(self, client: AcpClient, generation: int) -> None:
        await client.wait_closed()
        if generation != self._generation:
            return
        logger.warning(
            "opencode acp (%s) exited (rc=%s)", self._mode, client.returncode,
        )
        self._drop_parked_runs(generation)

    def _drop_parked_runs(self, generation: Optional[int] = None) -> None:
        """Forget runs nobody streams (a question parked on a process that is gone)."""
        for sid, run in list(self._runs.items()):
            if (generation is None or run.generation == generation) and not run.streaming:
                self._runs.pop(sid, None)

    async def _ensure_process(self) -> bool:
        """Start the engine when it is not running; True when this call started it."""
        async with self._start_lock:
            if self._client is not None and self._client.alive:
                return False
            if self._client is not None:
                logger.warning(
                    "opencode acp (%s) is gone (rc=%s), restarting",
                    self._mode, self._client.returncode,
                )
                self._client = None
                self._drop_parked_runs()
            await self._spawn()
            return True

    async def stop(self) -> bool:
        """Terminate this mode's engine so it relaunches lazily.

        The engine reads its plugin-derived config once at start (plugin MCP
        servers, ``skills`` paths, slash commands), so a plugin change takes
        effect after a relaunch. ``routes.install_plugins`` calls this via
        ``sdk_manager.stop_opencode_servers()``.

        Returns True when a live process was actually stopped.
        """
        async with self._start_lock:
            client = self._client
            self._client = None
            self._generation += 1
            self._live_sessions.clear()
            self._drop_parked_runs()
            if client is None or not client.alive:
                return False
            logger.info("Stopping opencode acp for mode=%s (pid=%s)", self._mode, client.pid)
            await client.stop(OPENCODE_STOP_TIMEOUT)
            return True

    def restart_when_idle(self) -> None:
        """Relaunch the engine at the next message that finds no turn running."""
        self._restart_wanted = True

    async def _restart_if_wanted(self, answering_question: bool = False) -> None:
        """Apply a pending restart when no other turn of this mode runs.

        Not at the message that answers a parked question, nor while one is
        parked: a restart would drop it. The calling turn counts as one.
        """
        if not self._restart_wanted or answering_question:
            return
        if self._turns_under_way > 1 or any(
            run.streaming or _question_holds_restart(run)
            for run in self._runs.values()
        ):
            return
        self._restart_wanted = False
        if await self.stop():
            logger.info("Stopped opencode acp (%s), to start afresh", self._mode)

    def _spawn_background(self, coro) -> asyncio.Task:
        """Fire-and-forget with a strong reference until the task completes."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    # ------------------------------------------------------------------
    # Inbound traffic
    # ------------------------------------------------------------------

    def _on_notification(self, generation: int, method: str, params: dict) -> None:
        if generation != self._generation or method != "session/update":
            return
        session_id = params.get("sessionId")
        update = params.get("update")
        if not isinstance(session_id, str) or not isinstance(update, dict):
            return
        if session_id in self._loading:
            return  # session/load replay: the conversation is already in the backend
        if update.get("sessionUpdate") == "usage_update":
            cost = update.get("cost")
            amount = cost.get("amount") if isinstance(cost, dict) else None
            if isinstance(amount, (int, float)) and not isinstance(amount, bool):
                self._cost_latest[session_id] = float(amount)
        run = self._runs.get(session_id)
        if run is not None and run.generation == generation:
            run.queue.put_nowait(("update", update))

    def _on_request(self, generation: int, request_id: Any, method: str, params: dict) -> bool:
        if method not in ("elicitation/create", "session/request_permission"):
            return False  # fs/*, terminal/* … → -32601; OpenCode then acts itself
        session_id = params.get("sessionId")
        run = self._runs.get(session_id) if isinstance(session_id, str) else None
        if generation == self._generation and run is not None and run.generation == generation:
            kind = "elicitation" if method == "elicitation/create" else "permission"
            run.queue.put_nowait((kind, request_id, params))
            return True
        # Nobody to ask: decline the question / reject the ask.
        client = self._client
        if client is None:
            return False
        if method == "elicitation/create":
            self._spawn_background(client.respond(request_id, {"action": "decline"}))
        else:
            self._spawn_background(client.respond(request_id, self._reject_outcome(params)))
        return True

    @staticmethod
    def _reject_outcome(params: dict) -> dict:
        option_id = "reject"
        for option in params.get("options") or []:
            if isinstance(option, dict) and option.get("kind") == "reject_once" and option.get("optionId"):
                option_id = option["optionId"]
                break
        return {"outcome": {"outcome": "selected", "optionId": option_id}}

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    async def _settle_once(self) -> None:
        if not self._settled:
            self._settled = True
            await asyncio.sleep(OPENCODE_MCP_SETTLE_S)

    async def _new_session(self) -> str:
        result = await self._client.request(
            "session/new",
            {"cwd": self.workspace_dir, "mcpServers": []},
            timeout=OPENCODE_SESSION_TIMEOUT,
        )
        session_id = (result or {}).get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise RuntimeError(f"session/new returned no session id: {result}")
        self._live_sessions.add(session_id)
        # A session born in this process starts at cost 0.
        self._cost_latest.setdefault(session_id, 0.0)
        self._event_transformer.event_logger.log_send("session_new", {"session_id": session_id})
        await self._settle_once()
        logger.info("Created OpenCode session %s (mode=%s)", session_id, self._mode)
        return session_id

    async def _load_session(self, session_id: str) -> None:
        self._loading.add(session_id)
        try:
            await self._client.request(
                "session/load",
                {"sessionId": session_id, "cwd": self.workspace_dir, "mcpServers": []},
                timeout=OPENCODE_SESSION_TIMEOUT,
            )
        finally:
            self._loading.discard(session_id)
        self._live_sessions.add(session_id)
        self._event_transformer.event_logger.log_send("session_load", {"session_id": session_id})
        await self._settle_once()
        logger.info("Loaded OpenCode session %s (mode=%s)", session_id, self._mode)

    async def _open_session(
        self,
        session_id: Optional[str],
        session_protocol: Optional[str],
    ) -> tuple[str, SDKEvent]:
        """Create / load the turn's session per plan §1; returns (id, first event)."""
        if not session_id:
            self._event_transformer.event_logger.rotate()
            new_id = await self._new_session()
            return new_id, SDKEvent(type=SDKEventType.SESSION_CREATED, session_id=new_id)

        reason: Optional[str] = None
        if session_protocol != SESSION_PROTOCOL_ACP:
            # Created under OpenCode 1.x: never loaded (2.x rewrites 1.x ids in
            # place, so the id alone cannot tell the two apart).
            reason = "pre_acp_session"
        elif session_id not in self._live_sessions:
            try:
                await self._load_session(session_id)
            except AcpError as exc:
                logger.warning(
                    "session/load of %s failed (%s: %s); starting a new session",
                    session_id, exc.code, exc.message,
                )
                reason = "load_failed"
            except asyncio.TimeoutError:
                logger.warning("session/load of %s timed out; starting a new session", session_id)
                reason = "load_failed"

        if reason is None:
            logger.info("Resuming OpenCode session %s", session_id)
            return session_id, SDKEvent(type=SDKEventType.SESSION_RESUMED, session_id=session_id)

        new_id = await self._new_session()
        logger.info(
            "OpenCode session %s replaced by %s (reason=%s)", session_id, new_id, reason,
        )
        return new_id, SDKEvent(
            type=SDKEventType.SYSTEM,
            subtype=ENGINE_SESSION_RESET_SUBTYPE,
            session_id=new_id,
            content="",
            metadata={
                "session_protocol": SESSION_PROTOCOL_ACP,
                "previous_session_id": session_id,
                "reason": reason,
            },
        )

    # ------------------------------------------------------------------
    # System prompt, session context, config
    # ------------------------------------------------------------------

    async def _write_agents_md(self, system_prompt: str) -> None:
        """Write the system prompt to AGENTS.md in the runtime directory."""
        agents_md_path = self._runtime_dir / OPENCODE_AGENTS_MD_FILENAME
        self._runtime_dir.mkdir(parents=True, exist_ok=True)
        agents_md_path.write_text(system_prompt, encoding="utf-8")
        logger.info("Wrote AGENTS.md (%d chars)", len(system_prompt))
        self._event_transformer.event_logger.log_send(
            "write_agents_md", {"chars": len(system_prompt)}
        )

    async def _write_session_context(
        self,
        opencode_session_id: str,
        backend_session_id: Optional[str],
        session_state: Optional[dict] = None,
    ) -> None:
        """
        Write session context for MCP bridge servers.

        The MCP bridge servers (knowledge_server.py, cinna_server.py)
        read this file at tool-call time to obtain the
        current backend_session_id without needing to be passed it at startup.
        ``dashboard_id`` is the chat's dashboard from the HMAC-verified session
        context ("" when unverified or absent); the backend re-checks it on
        every dashboard tool call. ``messages_send`` is that context's flag
        (False when unverified); the bridge reads it only when it runs without
        ``CINNA_OPENCODE_MODE``, and the backend re-checks every call.
        """
        verified = verified_session_context(session_state) or {}
        context = {
            "opencode_session_id": opencode_session_id,
            "backend_session_id": backend_session_id or "",
            "dashboard_id": verified_dashboard_id(session_state) or "",
            "messages_send": verified.get("messages_send") is True,
        }
        context_path = self._runtime_dir / "session_context.json"
        self._runtime_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(context, indent=2)
        context_path.write_text(payload, encoding="utf-8")
        # The same context under this session's id, so a call stamped by the
        # cinna session plugin reaches its own chat even while another
        # conversation has overwritten the shared file.
        if _is_safe_session_id(opencode_session_id):
            per_session_dir = self._runtime_dir / SESSION_CONTEXT_DIRNAME
            per_session_dir.mkdir(parents=True, exist_ok=True)
            (per_session_dir / f"{opencode_session_id}.json").write_text(payload, encoding="utf-8")
        logger.debug(
            "Wrote session_context.json (opencode=%s, backend=%s)",
            opencode_session_id,
            backend_session_id,
        )


    def _materialize_opencode_config(self, mode_config_dir: Path) -> list[dict]:
        """Write the runtime opencode.json: the base config in native 2.x shape
        with the active plugins' and MCP providers' servers merged in.

        The base config is the read-only per-mode ``opencode.json`` written by
        the backend (model, providers, permissions, the knowledge/cinna MCP
        bridges). Merged in: each active plugin's *declared* MCP servers and the
        credential-derived MCP-provider servers under ``mcp.servers`` (all with
        ``codemode: false``, so their tools stay direct ``<server>_<tool>``
        tools), each plugin's ``skills/`` dir in ``skills``, and the plugins'
        ``commands/*.md`` copied into the runtime command dir.

        The agent's OWN skills (and the platform skill ``cinna-tasks``) are
        projected into ``/root/.claude/skills`` before every message (see
        skills_projection); that root is listed in ``skills`` once.

        Returns the list of unsupported-capability reports (skills/agents/hooks)
        for non-blocking surfacing at session start.
        """
        base_config_path = mode_config_dir / "opencode.json"
        try:
            if base_config_path.is_file():
                config = json.loads(base_config_path.read_text(encoding="utf-8"))
            else:
                logger.warning("No base opencode.json at %s", base_config_path)
                config = {}
        except (OSError, json.JSONDecodeError) as e:
            logger.error("Failed to read base opencode.json: %s", e)
            config = {}
        config = _native_config(config if isinstance(config, dict) else {})
        servers: dict = config["mcp"]["servers"]

        try:
            artifacts = self.agent_env_service.get_opencode_plugin_artifacts(self._mode)
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not build plugin artifacts: %s", e)
            artifacts = {"mcp_servers": {}, "command_files": [], "skill_dirs": [], "unsupported": []}

        # 1) Plugin MCP servers (keys namespaced plugin_<mkt>_<plugin>_<server>;
        #    a server under a reserved name — tool_name_registry.
        #    RESERVED_MCP_SERVER_NAMES — was already dropped by the reader)
        plugin_mcp = artifacts.get("mcp_servers") or {}
        for name, entry in plugin_mcp.items():
            if isinstance(entry, dict):
                servers[name] = native_mcp_server(entry)

        # 1b) Credential-derived MCP-provider servers (cinna_mcp_<credential_id>)
        try:
            user_mcp = self.agent_env_service.get_user_mcp_servers_for_mode(
                self._mode, engine="opencode"
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not build user MCP servers: %s", e)
            user_mcp = {}
        for name, entry in (user_mcp or {}).items():
            if isinstance(entry, dict):
                servers[name] = native_mcp_server(entry)
        if user_mcp:
            logger.info("OpenCode %s: merged %d MCP-provider server(s)", self._mode, len(user_mcp))

        # 2) Plugin skills dirs (absolute, order-preserving, deduped)
        plugin_skill_dirs = artifacts.get("skill_dirs") or []
        for skills_dir in plugin_skill_dirs:
            path_str = str(skills_dir)
            if path_str not in config["skills"]:
                config["skills"].append(path_str)
        if plugin_skill_dirs:
            logger.info(
                "OpenCode %s: registered %d plugin skills path(s)",
                self._mode, len(plugin_skill_dirs),
            )

        # 3) Plugin command markdown into the runtime command dir
        self._copy_plugin_commands(artifacts.get("command_files") or [])

        unsupported = artifacts.get("unsupported") or []
        self._configured_model = reported_model(config)

        runtime_config = self._runtime_dir / "opencode.json"
        try:
            if runtime_config.is_symlink() or runtime_config.exists():
                runtime_config.unlink()
            runtime_config.write_text(json.dumps(config, indent=2), encoding="utf-8")
            try:
                os.chmod(runtime_config, 0o600)
            except OSError:
                pass
        except OSError as e:
            logger.error("Failed to write runtime opencode.json: %s", e)

        if plugin_mcp or unsupported:
            logger.info(
                "OpenCode %s plugins: %d MCP server(s), %d command file(s), "
                "%d unsupported capability report(s)",
                self._mode, len(plugin_mcp),
                len(artifacts.get("command_files") or []), len(unsupported),
            )
        return unsupported

    def _active_plugin_mcp_keys(self) -> list[str]:
        """Plugin MCP server keys in the runtime opencode.json (``plugin_*``)."""
        if not self._runtime_dir:
            return []
        runtime_config = self._runtime_dir / "opencode.json"
        try:
            data = json.loads(runtime_config.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        servers = (data.get("mcp") or {}).get("servers") if isinstance(data.get("mcp"), dict) else None
        if not isinstance(servers, dict):
            return []
        return [k for k in servers if isinstance(k, str) and k.startswith("plugin_")]

    def _copy_plugin_commands(self, command_files: list) -> None:
        """Reconcile plugin command ``*.md`` files in the runtime ``command/`` dir.

        OpenCode loads slash commands from ``<config_dir>/command/``. This dir is
        entirely plugin-managed for the runtime, so it is CLEARED first (removing
        commands left over from a prior server generation — e.g. a plugin that was
        uninstalled then the server restarted within the same container) and then
        repopulated from the current active plugins. Writes are confined to the
        runtime command dir; a name collision keeps the first file and skips later
        ones (logged) so two plugins can't silently shadow each other.
        """
        command_dir = self._runtime_dir / "command"

        # Clear any stale plugin commands from a previous generation. Confined to
        # the runtime command dir; only *.md files are removed (defensive).
        if command_dir.exists():
            try:
                for stale in command_dir.glob("*.md"):
                    if stale.is_file():
                        stale.unlink()
            except OSError as e:
                logger.warning("Failed to clear stale command dir: %s", e)

        if not command_files:
            return

        try:
            command_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.error("Failed to create command dir %s: %s", command_dir, e)
            return

        seen: set[str] = set()
        for src in command_files:
            try:
                src_path = Path(src)
                name = src_path.name
                if name in seen:
                    logger.warning(
                        "Skipping duplicate plugin command file: %s", name
                    )
                    continue
                dest = command_dir / name
                # Defence: confirm dest stays within the command dir.
                if dest.resolve().parent != command_dir.resolve():
                    logger.warning("Rejected unsafe command file name: %s", name)
                    continue
                shutil.copy2(src_path, dest)
                seen.add(name)
            except OSError as e:
                logger.warning("Failed to copy plugin command %s: %s", src, e)


    # ------------------------------------------------------------------
    # Turn metadata
    # ------------------------------------------------------------------

    def _turn_metadata(
        self,
        started_at: float,
        usage: Optional[dict] = None,
        cost_usd: Optional[float] = None,
    ) -> dict:
        return build_turn_metadata(
            engine=ENGINE_OPENCODE,
            usage=usage,
            cost_usd=cost_usd,
            model=self._configured_model,
            engine_version=runtime_manifest.manifest_value("opencode") or self._agent_version,
            image_version=runtime_manifest.image_version(),
            duration_ms=int((time.monotonic() - started_at) * 1000),
            num_turns=None,
        )

    def _consume_run_metadata(self, run: "_PromptRun", started_at: float) -> dict:
        """Terminal metadata of a run's turn; takes the usage and cost it reports.

        The run's gathered usage and its cost growth since the baseline go on
        this turn's terminal event only: the baseline moves to the current
        reading and ``run.usage`` is cleared, so a run that outlives the turn
        (a parked question, an abandoned prompt) reports none of it again.
        """
        current = self._cost_latest.get(run.session_id)
        cost = _turn_cost(run.cost_baseline, current)
        if current is not None:
            run.cost_baseline = current
        usage, run.usage = run.usage, None
        return self._turn_metadata(started_at, usage, cost)

    def _error_metadata(self, run: Optional["_PromptRun"], started_at: float) -> dict:
        """Terminal metadata for an exception path: the run's usage when there is one."""
        if run is None:
            return self._turn_metadata(started_at)
        return self._consume_run_metadata(run, started_at)

    # ------------------------------------------------------------------
    # Main send/stream
    # ------------------------------------------------------------------

    async def send_message_stream(
        self,
        message: str,
        session_id: Optional[str] = None,
        backend_session_id: Optional[str] = None,
        system_prompt: Optional[str] = None,
        mode: str = "conversation",
        session_state: Optional[dict] = None,
        skills_changed: bool = False,
        session_protocol: Optional[str] = None,
    ) -> AsyncIterator[SDKEvent]:
        """Run one backend turn and stream SDKEvents.

        Every event that carries a session id gets ``metadata.session_protocol
        = "acp"``; every terminal event (DONE / ERROR / INTERRUPTED) carries the
        §5 usage metadata (``usage_metadata.build_turn_metadata``).
        """
        started_at = time.monotonic()
        async for event in self._stream_turn(
            message, session_id, backend_session_id, system_prompt,
            mode, session_state, skills_changed, session_protocol, started_at,
        ):
            if event.session_id:
                event.metadata = {**(event.metadata or {}), "session_protocol": SESSION_PROTOCOL_ACP}
            if event.type in (SDKEventType.DONE, SDKEventType.ERROR, SDKEventType.INTERRUPTED):
                if "engine" not in (event.metadata or {}):
                    event.metadata = {**(event.metadata or {}), **self._turn_metadata(started_at)}
            yield event

    async def _stream_turn(
        self,
        message: str,
        session_id: Optional[str],
        backend_session_id: Optional[str],
        system_prompt: Optional[str],
        mode: str,
        session_state: Optional[dict],
        skills_changed: bool,
        session_protocol: Optional[str],
        started_at: float,
    ) -> AsyncIterator[SDKEvent]:
        registered: list[str] = []
        run: Optional[_PromptRun] = None
        current_id: Optional[str] = session_id
        self._turns_under_way += 1
        try:
            # 1. Engine process
            self._resolve_mode(mode)
            if skills_changed:
                # OpenCode keeps its skill index per process; a restart is the
                # only way to rescan. Deferred while another turn runs.
                self._restart_wanted = True
            earlier = self._runs.get(session_id) if session_id else None
            await self._restart_if_wanted(
                earlier is not None
                and earlier.pending_question is not None
                and not earlier.streaming
            )
            await self._ensure_process()

            # 1b. System prompt → AGENTS.md (the config's `instructions`). Written
            #     before session/new or session/load: OpenCode 2 reads the file
            #     when the session opens and delivers it as a context message;
            #     a file that appears later reaches the model a turn late.
            if system_prompt:
                resolved_prompt = system_prompt
                logger.info("Using explicit system_prompt override")
            else:
                try:
                    generated = await asyncio.to_thread(
                        self.prompt_generator.generate_prompt, mode, session_state=session_state
                    )
                    resolved_prompt = generated.get("append", "") if isinstance(generated, dict) else (generated or "")
                    logger.info("Generated %s mode prompt (%d chars)", mode, len(resolved_prompt))
                except ValueError as exc:
                    yield SDKEvent(
                        type=SDKEventType.ERROR,
                        content=str(exc),
                        error_type="ValueError",
                        session_id=session_id,
                    )
                    return
            await self._write_agents_md(resolved_prompt)

            # 2. A parked question for this session: this message answers it
            parked = self._runs.get(session_id) if session_id else None
            if (
                parked is not None
                and parked.pending_question is not None
                and not parked.streaming
                and parked.generation == self._generation
            ):
                run = parked
                yield SDKEvent(type=SDKEventType.SESSION_RESUMED, session_id=session_id)
            else:
                # 3. Create / load / reset the session
                current_id, first_event = await self._open_session(session_id, session_protocol)
                yield first_event

            # 4. Interrupt support (the old id too, in case the backend sends
            #    the interrupt before it stored the reset's new id)
            for sid in {current_id, session_id} - {None}:
                await active_session_manager.register_session(sid, None)
                registered.append(sid)

            # 5. Session context for the MCP bridges
            await self._write_session_context(current_id, backend_session_id, session_state)

            # 6. tools_init + plugin capability warnings
            yield SDKEvent(
                type=SDKEventType.SYSTEM,
                subtype="tools_init",
                content="",
                data={"tools": self._advertised_tools(mode)},
            )
            if self._plugin_unsupported:
                summary = "; ".join(u.get("message", "") for u in self._plugin_unsupported)
                yield SDKEvent(
                    type=SDKEventType.SYSTEM,
                    subtype="plugin_capability_warning",
                    content=(
                        "Some installed plugin capabilities are not supported "
                        f"under OpenCode and were skipped: {summary}"
                    ),
                    data={"unsupported": self._plugin_unsupported},
                )

            # 7. Answer the parked question, or start a prompt
            if run is not None:
                request_id, questions = run.pending_question
                run.pending_question = None
                answer = build_question_answer(message, questions, session_state)
                logger.info(
                    "Answering OpenCode question %s on session %s (%d field(s))",
                    request_id, current_id, len(answer),
                )
                self._event_transformer.event_logger.log_send(
                    "elicitation_accept", {"session_id": current_id, "content": answer}
                )
                await run.client.respond(request_id, {"action": "accept", "content": answer})
            else:
                run = _PromptRun(
                    session_id=current_id,
                    client=self._client,
                    generation=self._generation,
                    cost_baseline=self._cost_latest.get(current_id),
                    transformer=OpenCodeEventTransformer(
                        self.workspace_dir, event_logger=self._event_transformer.event_logger,
                    ),
                )
                self._runs[current_id] = run
                self._start_prompt(run, message)

            run.streaming = True
            async for event in self._stream_run(run, registered, started_at):
                yield event

        except asyncio.CancelledError:
            logger.info("OpenCode stream cancelled for session %s", current_id)
            if run is not None and run.future is not None and not run.future.done():
                # The backend stream is gone: stop the generation so it does not
                # keep running (and billing) as an orphan. Cannot await here.
                try:
                    self._spawn_background(self._abandon_run(run))
                except RuntimeError:
                    logger.debug("Could not schedule cancel for session %s", current_id)
            yield SDKEvent(
                type=SDKEventType.INTERRUPTED,
                session_id=current_id,
                content="Message interrupted by user",
                metadata={**self._error_metadata(run, started_at), "reason": "cancelled"},
            )

        except AcpProcessExited as exc:
            logger.error("opencode acp exited during a turn (session %s): %s", current_id, exc)
            yield SDKEvent(
                type=SDKEventType.ERROR,
                content=f"OpenCode engine exited unexpectedly: {exc}",
                error_type="OpenCodeExited",
                session_id=current_id,
                stderr_lines=exc.stderr_tail[-10:],
                metadata=self._error_metadata(run, started_at),
            )

        except OpenCodeVersionUnsupported as exc:
            yield SDKEvent(
                type=SDKEventType.ERROR,
                content=str(exc),
                error_type="OpenCodeVersionUnsupported",
                session_id=current_id,
                metadata=self._error_metadata(run, started_at),
            )

        except asyncio.TimeoutError:
            logger.error("OpenCode request timed out for session %s", current_id)
            yield SDKEvent(
                type=SDKEventType.ERROR,
                content="OpenCode did not answer in time",
                error_type="TimeoutError",
                session_id=current_id,
                metadata=self._error_metadata(run, started_at),
            )

        except Exception as exc:  # noqa: BLE001 — every failure becomes an ERROR event
            logger.error("OpenCode adapter error for session %s: %s", current_id, exc, exc_info=True)
            yield SDKEvent(
                type=SDKEventType.ERROR,
                content=f"OpenCode error: {exc}",
                error_type=type(exc).__name__,
                session_id=current_id,
                metadata=self._error_metadata(run, started_at),
            )

        finally:
            self._turns_under_way -= 1
            if run is not None:
                run.streaming = False
                if run.pending_question is None and (run.future is None or run.future.done()):
                    if self._runs.get(run.session_id) is run:
                        self._runs.pop(run.session_id, None)
            for sid in registered:
                await active_session_manager.unregister_session(sid)

    def _advertised_tools(self, mode: str) -> list[str]:
        """Unified tool names for tools_init (built-ins + MCP bridges + plugins)."""
        tools = list(OPENCODE_BUILTIN_TOOLS)
        # The knowledge bridge is configured for building mode only.
        if mode == "building":
            tools.append("mcp__knowledge__query_integration_knowledge")
        tools += [
            *CINNA_TASK_TOOL_NAMES_CLAUDE,
            *CINNA_ARTIFACT_TOOL_NAMES_CLAUDE,
        ]
        # The bridge lists the tile tools in every conversation chat; outside a
        # dashboard chat they answer no_dashboard. A core without the schema
        # serves none.
        if mode == "conversation" and dashboards_schema_path().is_file():
            tools.extend(CINNA_DASHBOARD_TOOL_NAMES_CLAUDE)
        # messages_send too (Q5); the backend refuses where it isn't allowed.
        if mode == "conversation" and messages_schema_path().is_file():
            tools.extend(CINNA_MESSAGE_TOOL_NAMES_CLAUDE)
        if mode == "building" and serves_agent_api() and api_requests_schema_path().is_file():
            tools.extend(CINNA_API_REQUEST_TOOL_NAMES_CLAUDE)
        if mode == "building" and capabilities_schema_path().is_file():
            tools.extend(CINNA_CAPABILITY_TOOL_NAMES_CLAUDE)
        tools.extend(f"mcp__{key}" for key in self._active_plugin_mcp_keys())
        return tools

    def _start_prompt(self, run: _PromptRun, text: str) -> None:
        """Send `session/prompt`; its answer lands in the run's queue."""
        run.rejected = False
        future = run.client.start_request(
            "session/prompt",
            {"sessionId": run.session_id, "prompt": [{"type": "text", "text": text}]},
        )
        run.future = future

        def _done(fut: asyncio.Future, queue: asyncio.Queue = run.queue) -> None:
            if fut.cancelled():
                queue.put_nowait(("prompt_done", None, asyncio.CancelledError()))
            elif fut.exception() is not None:
                queue.put_nowait(("prompt_done", None, fut.exception()))
            else:
                queue.put_nowait(("prompt_done", fut.result() or {}, None))

        future.add_done_callback(_done)
        self._event_transformer.event_logger.log_send(
            "session_prompt", {"session_id": run.session_id, "message": text}
        )

    async def _request_cancel(self, run: _PromptRun) -> None:
        if run.cancel_requested:
            return
        run.cancel_requested = True
        run.cancel_requested_at = time.monotonic()
        try:
            await run.client.notify("session/cancel", {"sessionId": run.session_id})
        except AcpProcessExited:
            pass

    async def _abandon_run(self, run: _PromptRun) -> None:
        """Cancel a run nobody will read and forget it once the prompt settles."""
        if run.pending_question is not None:
            request_id, _ = run.pending_question
            run.pending_question = None
            try:
                await run.client.respond(request_id, {"action": "cancel"})
            except AcpProcessExited:
                pass
        await self._request_cancel(run)
        if run.future is not None:
            try:
                await asyncio.wait_for(asyncio.shield(run.future), timeout=OPENCODE_CANCEL_GRACE)
            except BaseException:  # noqa: BLE001 — best effort
                pass
        if self._runs.get(run.session_id) is run:
            self._runs.pop(run.session_id, None)

    async def _interrupt_requested(self, session_ids: list[str]) -> bool:
        for sid in session_ids:
            if await active_session_manager.check_interrupt_requested(sid):
                return True
        return False

    async def _stream_run(
        self,
        run: _PromptRun,
        registered: list[str],
        started_at: float,
    ) -> AsyncIterator[SDKEvent]:
        """Drain the run's queue until the prompt ends or a question parks it."""
        sid = run.session_id
        transformer = run.transformer
        last_progress = time.monotonic()

        def terminal_metadata(**extra: Any) -> dict:
            return {**self._consume_run_metadata(run, started_at), **extra}

        while True:
            if not run.cancel_requested and await self._interrupt_requested(registered):
                logger.info("Interrupt detected for OpenCode session %s", sid)
                await self._request_cancel(run)

            try:
                item = await asyncio.wait_for(run.queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                now = time.monotonic()
                if run.cancel_requested and now - run.cancel_requested_at > OPENCODE_CANCEL_GRACE:
                    logger.warning("OpenCode session %s did not confirm the cancel", sid)
                    self._spawn_background(self._abandon_run(run))
                    for event in transformer.flush(sid):
                        yield event
                    yield SDKEvent(
                        type=SDKEventType.INTERRUPTED,
                        session_id=sid,
                        content="Message interrupted by user",
                        metadata=terminal_metadata(reason="interrupt_requested"),
                    )
                    return
                if not run.cancel_requested and now - last_progress > OPENCODE_PROGRESS_TIMEOUT:
                    logger.error(
                        "No progress for %ds on OpenCode session %s — cancelling",
                        OPENCODE_PROGRESS_TIMEOUT, sid,
                    )
                    self._spawn_background(self._abandon_run(run))
                    for event in transformer.flush(sid):
                        yield event
                    yield SDKEvent(
                        type=SDKEventType.ERROR,
                        session_id=sid,
                        content=(
                            f"OpenCode session timed out — no progress for {OPENCODE_PROGRESS_TIMEOUT}s. "
                            "A tool may have hung (e.g. reading a directory instead of a file)."
                        ),
                        error_type="ProgressTimeout",
                        metadata=terminal_metadata(),
                    )
                    return
                continue

            last_progress = time.monotonic()
            kind = item[0]

            if kind == "update":
                for event in transformer.translate(item[1], sid):
                    yield event
                continue

            if kind == "permission":
                _, request_id, params = item
                tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
                title = tool_call.get("title") or tool_call.get("name") or "a tool call"
                logger.info("Rejecting OpenCode permission ask on %s: %s", sid, title)
                await run.client.respond(request_id, self._reject_outcome(params))
                run.rejected = True
                yield SDKEvent(
                    type=SDKEventType.SYSTEM,
                    subtype="permission_asked",
                    session_id=sid,
                    content=f"Permission requested and denied: {title}",
                    metadata={"permission": params},
                )
                continue

            if kind == "elicitation":
                _, request_id, params = item
                if run.cancel_requested:
                    await run.client.respond(request_id, {"action": "cancel"})
                    continue
                events, questions = transformer.question_events(params, request_id, sid)
                for event in events:
                    yield event
                run.pending_question = (request_id, questions)
                run.question_at = time.monotonic()
                logger.info(
                    "OpenCode question on session %s (request %s) — turn parked; "
                    "the next message answers it", sid, request_id,
                )
                yield SDKEvent(
                    type=SDKEventType.DONE,
                    session_id=sid,
                    content="",
                    metadata={
                        **self._turn_metadata(started_at),
                        "stop_reason": "question",
                        OPENCODE_QUESTION_REQUEST_ID_KEY: str(request_id),
                    },
                )
                return

            # prompt_done
            _, result, error = item
            for event in transformer.flush(sid):
                yield event
            if error is not None:
                if isinstance(error, AcpProcessExited):
                    raise error
                message = error.message if isinstance(error, AcpError) else str(error)
                yield SDKEvent(
                    type=SDKEventType.ERROR,
                    session_id=sid,
                    content=f"OpenCode error: {message}",
                    error_type="OpenCodeError",
                    metadata=terminal_metadata(),
                )
                return

            if isinstance(result.get("usage"), dict):
                run.usage = add_usage(run.usage, usage_from_acp(result["usage"]))
            stop_reason = result.get("stopReason")

            if stop_reason == "cancelled":
                if run.cancel_requested:
                    yield SDKEvent(
                        type=SDKEventType.INTERRUPTED,
                        session_id=sid,
                        content="Message interrupted by user",
                        metadata=terminal_metadata(reason="interrupt_requested", stop_reason=stop_reason),
                    )
                    return
                if run.rejected and run.reprompts < OPENCODE_DENY_REPROMPT_LIMIT:
                    run.reprompts += 1
                    logger.info(
                        "OpenCode prompt on %s ended after a denied tool call; "
                        "re-prompting (%d/%d)", sid, run.reprompts, OPENCODE_DENY_REPROMPT_LIMIT,
                    )
                    self._start_prompt(run, OPENCODE_DENY_REPROMPT_TEXT)
                    continue
                yield SDKEvent(
                    type=SDKEventType.INTERRUPTED,
                    session_id=sid,
                    content="The agent stopped before finishing this turn.",
                    metadata=terminal_metadata(reason="engine_cancelled", stop_reason=stop_reason),
                )
                return

            yield SDKEvent(
                type=SDKEventType.DONE,
                session_id=sid,
                content="",
                metadata=terminal_metadata(stop_reason=stop_reason),
            )
            return

    # ------------------------------------------------------------------
    # Interrupt
    # ------------------------------------------------------------------

    async def interrupt_session(self, session_id: str) -> bool:
        """Interrupt an active OpenCode session.

        A streaming turn is flagged through active_session_manager (the stream
        loop sends ``session/cancel``). A turn parked on a question is cancelled
        here directly (the open elicitation is answered ``cancel`` first — an
        engine inside a request cannot read the cancel otherwise).
        """
        run = self._runs.get(session_id)
        if run is not None and not run.streaming:
            await self._abandon_run(run)
            return True
        if await active_session_manager.request_interrupt(session_id):
            logger.info("Interrupt flagged for OpenCode session %s", session_id)
            return True
        client = self._client
        if client is not None and client.alive and session_id in self._live_sessions:
            try:
                await client.notify("session/cancel", {"sessionId": session_id})
                return True
            except AcpProcessExited:
                return False
        return False
