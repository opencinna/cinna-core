"""
Unified Tool Name Registry

Single source of truth for tool naming across all SDK adapters.

Convention: **lowercase** for all tool names.

Built-in SDK tools use simple lowercase names (e.g. "read", "bash").
MCP bridge tools use the mcp__server__tool_name format (already lowercase).

Claude Code natively emits PascalCase names (Read, Bash, WebFetch).
OpenCode 2 natively emits lowercase names, some of them renamed against 1.x
(shell, subagent); OPENCODE_TOOL_NAME_MAP maps those back to the unified names.

Each adapter is responsible for mapping its native names to the unified
lowercase convention before emitting SDKEvents to the backend.
"""

import re
from collections.abc import Collection, Iterable

# ---------------------------------------------------------------------------
# Claude Code PascalCase -> unified lowercase mapping
# ---------------------------------------------------------------------------

CLAUDE_CODE_TOOL_NAME_MAP: dict[str, str] = {
    "Read": "read",
    "Write": "write",
    "Edit": "edit",
    "Bash": "bash",
    "Glob": "glob",
    "Grep": "grep",
    "WebFetch": "webfetch",
    "WebSearch": "websearch",
    "TodoWrite": "todowrite",
    "Task": "task",
    "Skill": "skill",
    "AskUserQuestion": "askuserquestion",
    "EnterPlanMode": "enterplanmode",
    "ExitPlanMode": "exitplanmode",
    "NotebookEdit": "notebookedit",
    "KillShell": "killshell",
    "TaskOutput": "taskoutput",
    # CLI 2.1.x: TaskStop succeeds KillShell; ToolSearch loads deferred tools
    # (MCP tools such as mcp__cinna__artifacts_publish) on demand.
    "TaskStop": "taskstop",
    "ToolSearch": "toolsearch",
}

# Other built-ins CLI 2.1.318 offers (its `init` tool list) that stay gated by
# approval because they act outside the turn: CronCreate, CronDelete,
# CronList, DesignSync, EnterWorktree, ExitWorktree, ListAgents, Monitor,
# ReportFindings, ScheduleWakeup, SendMessage, Workflow. They normalise by
# lowercasing.

# ---------------------------------------------------------------------------
# OpenCode MCP bridge tool name unification
#
# The Cinna Task Protocol tools live on the "cinna" MCP server in both
# adapters (Claude Code in-process server, OpenCode stdio bridge), producing
# mcp__cinna__tasks_create (Claude Code) / cinna_tasks_create (OpenCode).
# Names and schemas come from core/protocols/tasks.schema.json; the unit test
# test_cinna_tasks_parity.py asserts CINNA_TASK_TOOLS equals that file.
#
# No remapping needed — both adapters use the same server names.
# ---------------------------------------------------------------------------

OPENCODE_MCP_TOOL_NAME_MAP: dict[str, str] = {}

# ---------------------------------------------------------------------------
# OpenCode 2 built-in tool names -> unified lowercase names
#
# OpenCode 2 offers: edit glob grep question read shell skill subagent
# webfetch websearch write execute patch todowrite (probed on 2.2.5; `patch`
# takes {patchText}, `todowrite` takes {todos}). `execute` is OpenCode's
# Code Mode tool (always offered; core's MCP servers run with codemode off, so
# their tools stay direct `<server>_<tool>` tools). 1.x's `list`
# no longer exists. `patch` is still emitted: OpenCode 2 offers apply_patch, under
# the name `patch`, to GPT-family models in place of edit/write (seen on 2.2.5).
# ---------------------------------------------------------------------------

OPENCODE_TOOL_NAME_MAP: dict[str, str] = {
    "shell": "bash",
    "subagent": "task",
    "question": "askuserquestion",
}

# Built-in tools advertised in an OpenCode tools_init event (unified names).
OPENCODE_BUILTIN_TOOLS: tuple[str, ...] = (
    "bash", "read", "write", "edit", "glob", "grep",
    "webfetch", "websearch", "task", "skill", "execute",
    "patch", "todowrite",
)

CINNA_TASKS_SERVER = "cinna"
CINNA_TASK_TOOLS: tuple[str, ...] = (
    "tasks_targets",
    "tasks_list",
    "tasks_get",
    "tasks_create",
    "tasks_update",
    "tasks_comment",
    "tasks_report",
    "tasks_reply",
)
# Claude Code form (mcp__{server}__{tool}) and OpenCode form ({server}_{tool}).
CINNA_TASK_TOOL_NAMES_CLAUDE: tuple[str, ...] = tuple(
    f"mcp__{CINNA_TASKS_SERVER}__{name}" for name in CINNA_TASK_TOOLS
)
CINNA_TASK_TOOL_NAMES_OPENCODE: tuple[str, ...] = tuple(
    f"{CINNA_TASKS_SERVER}_{name}" for name in CINNA_TASK_TOOLS
)

# The artifacts tool on the same "cinna" server (core/protocols/
# artifacts.schema.json; asserted by test_cinna_artifacts_parity.py).
# Served in building and conversation mode.
CINNA_ARTIFACT_TOOLS: tuple[str, ...] = ("artifacts_publish",)
CINNA_ARTIFACT_TOOL_NAMES_CLAUDE: tuple[str, ...] = tuple(
    f"mcp__{CINNA_TASKS_SERVER}__{name}" for name in CINNA_ARTIFACT_TOOLS
)
CINNA_ARTIFACT_TOOL_NAMES_OPENCODE: tuple[str, ...] = tuple(
    f"{CINNA_TASKS_SERVER}_{name}" for name in CINNA_ARTIFACT_TOOLS
)

# The dashboard tile tools on the same "cinna" server (core/protocols/
# dashboards-tools.schema.json). Served in conversation mode only: Claude Code
# registers them in a chat opened from a dashboard, OpenCode lists them in
# every conversation chat (it caches the list per bridge process).
CINNA_DASHBOARD_TOOLS: tuple[str, ...] = ("dashboards_tiles", "dashboards_update_tile")
CINNA_DASHBOARD_TOOL_NAMES_CLAUDE: tuple[str, ...] = tuple(
    f"mcp__{CINNA_TASKS_SERVER}__{name}" for name in CINNA_DASHBOARD_TOOLS
)
CINNA_DASHBOARD_TOOL_NAMES_OPENCODE: tuple[str, ...] = tuple(
    f"{CINNA_TASKS_SERVER}_{name}" for name in CINNA_DASHBOARD_TOOLS
)

# The producer's capability-request tools on the same "cinna" server
# (core/protocols/api-requests-tools.schema.json). Served in building mode
# only, when the workspace has agent_api/.
CINNA_API_REQUEST_TOOLS: tuple[str, ...] = (
    "api_requests_list",
    "api_requests_get",
    "api_requests_update_status",
)
CINNA_API_REQUEST_TOOL_NAMES_CLAUDE: tuple[str, ...] = tuple(
    f"mcp__{CINNA_TASKS_SERVER}__{name}" for name in CINNA_API_REQUEST_TOOLS
)
CINNA_API_REQUEST_TOOL_NAMES_OPENCODE: tuple[str, ...] = tuple(
    f"{CINNA_TASKS_SERVER}_{name}" for name in CINNA_API_REQUEST_TOOLS
)

# The capability-discovery tools on the same "cinna" server
# (core/protocols/capabilities.schema.json). Served in building mode only.
CINNA_CAPABILITY_TOOLS: tuple[str, ...] = ("capabilities_search", "capabilities_propose")
CINNA_CAPABILITY_TOOL_NAMES_CLAUDE: tuple[str, ...] = tuple(
    f"mcp__{CINNA_TASKS_SERVER}__{name}" for name in CINNA_CAPABILITY_TOOLS
)
CINNA_CAPABILITY_TOOL_NAMES_OPENCODE: tuple[str, ...] = tuple(
    f"{CINNA_TASKS_SERVER}_{name}" for name in CINNA_CAPABILITY_TOOLS
)

# The message tool on the same "cinna" server (core/protocols/
# messages.schema.json). Conversation mode only: Claude Code registers it when
# the verified session context carries messages_send, OpenCode lists it in every
# conversation chat. A call only prepares a draft the owner approves.
CINNA_MESSAGE_TOOLS: tuple[str, ...] = ("messages_send",)
CINNA_MESSAGE_TOOL_NAMES_CLAUDE: tuple[str, ...] = tuple(
    f"mcp__{CINNA_TASKS_SERVER}__{name}" for name in CINNA_MESSAGE_TOOLS
)
CINNA_MESSAGE_TOOL_NAMES_OPENCODE: tuple[str, ...] = tuple(
    f"{CINNA_TASKS_SERVER}_{name}" for name in CINNA_MESSAGE_TOOLS
)

# ---------------------------------------------------------------------------
# Canonical pre-approved tools (lowercase)
#
# These tools never require user approval. Used by the backend message service.
# ---------------------------------------------------------------------------

PRE_APPROVED_TOOLS: frozenset[str] = frozenset([
    # Built-in SDK tools
    "read", "write", "edit", "bash", "glob", "grep",
    "webfetch", "websearch", "todowrite",
    "task", "skill", "askuserquestion",
    "enterplanmode", "exitplanmode", "notebookedit",
    "killshell", "taskoutput",
    # Claude Code CLI 2.1.x built-ins
    "taskstop", "toolsearch",
    # OpenCode-only built-ins: Code Mode's `execute` (2.x)
    "execute",
    # OpenCode `patch` (apply_patch for GPT-family models, still emitted by 2.x).
    "patch",
    # DEPRECATED: OpenCode 1.x built-in `list`, kept while environments on a 1.x
    # image still run; drop once the fleet is on image 2.x.
    "list",
    # MCP bridge tools (knowledge) — Claude Code form
    "mcp__knowledge__query_integration_knowledge",
    # MCP bridge tools (knowledge) — OpenCode form ({server}_{tool})
    "knowledge_query_integration_knowledge",
    # Cinna Task Protocol tools (server "cinna") — both forms
    *CINNA_TASK_TOOL_NAMES_CLAUDE,
    *CINNA_TASK_TOOL_NAMES_OPENCODE,
    # Artifacts tool (server "cinna") — both forms
    *CINNA_ARTIFACT_TOOL_NAMES_CLAUDE,
    *CINNA_ARTIFACT_TOOL_NAMES_OPENCODE,
    # Dashboard tile tools (server "cinna") — both forms
    *CINNA_DASHBOARD_TOOL_NAMES_CLAUDE,
    *CINNA_DASHBOARD_TOOL_NAMES_OPENCODE,
    # Capability-request tools (server "cinna") — both forms
    *CINNA_API_REQUEST_TOOL_NAMES_CLAUDE,
    *CINNA_API_REQUEST_TOOL_NAMES_OPENCODE,
    # Capability-discovery tools (server "cinna") — both forms
    *CINNA_CAPABILITY_TOOL_NAMES_CLAUDE,
    *CINNA_CAPABILITY_TOOL_NAMES_OPENCODE,
    # Message tool (server "cinna", conversation mode) — both forms
    *CINNA_MESSAGE_TOOL_NAMES_CLAUDE,
    *CINNA_MESSAGE_TOOL_NAMES_OPENCODE,
    # DEPRECATED: the former "agent_task" server, replaced by "cinna" above.
    # Kept only so environments built before the change are still
    # pre-approved; drop in the release after the Cinna Task Protocol.
    # MCP bridge tools (agent task) — Claude Code form
    "mcp__agent_task__add_comment",
    "mcp__agent_task__update_status",
    "mcp__agent_task__create_task",
    "mcp__agent_task__create_subtask",
    "mcp__agent_task__get_details",
    "mcp__agent_task__list_tasks",
    "mcp__agent_task__handover_report",
    # MCP bridge tools (agent task) — OpenCode form ({server}_{tool})
    "agent_task_add_comment",
    "agent_task_update_status",
    "agent_task_create_task",
    "agent_task_create_subtask",
    "agent_task_get_details",
    "agent_task_list_tasks",
    "agent_task_handover_report",
])

# ---------------------------------------------------------------------------
# Reserved MCP server names
#
# The names of core's own MCP servers (current and deprecated). Their tools are
# pre-approved by exact name in both engine forms — Claude Code
# ``mcp__<server>__<tool>``, OpenCode ``<server>_<tool>`` — so an MCP server
# core did not put there must never run under one of these names: its tools
# would match a pre-approved name and skip the approval prompt. ``agent`` is in
# the set because OpenCode's flat join reads server ``agent`` + tool
# ``task_get_details`` as the pre-approved ``agent_task_get_details``.
#
# Core's bridges are told apart by where they come from (the adapters add them
# themselves), never by name: every entry from a plugin or the MCP-provider
# manifest is checked against this set and dropped on a match. The backend
# refuses such a plugin at install; its copy of the set
# (app/services/plugins/plugin_components.py) is asserted equal to this one by
# tests/unit/test_reserved_mcp_server_names.py.
# ---------------------------------------------------------------------------

RESERVED_MCP_SERVER_NAMES: frozenset[str] = frozenset(
    {"agent", "agent_task", "cinna", "knowledge"}
)


def is_reserved_mcp_server_name(name: object) -> bool:
    """True when ``name`` is, or normalises to, a reserved MCP server name.

    Normalised the way OpenCode server keys are made safe (lowercase, any
    character outside ``[a-z0-9_]`` becomes ``_``, outer ``_`` stripped), so
    ``Cinna`` and ``knowledge-`` are caught as well.
    """
    if not isinstance(name, str):
        return False
    normalised = re.sub(r"[^a-z0-9_]", "_", name.strip().lower()).strip("_")
    return normalised in RESERVED_MCP_SERVER_NAMES


# ---------------------------------------------------------------------------
# User-approved MCP tools
# ---------------------------------------------------------------------------

MCP_TOOL_PREFIX = "mcp__"


def names_reserved_mcp_server(entry: str) -> bool:
    """Whether an ``allowed_tools`` entry is about one of core's MCP servers.

    ``mcp__<server>__<tool>`` and ``mcp__<server>``. Outer underscores are
    dropped, as ``is_reserved_mcp_server_name`` does.
    """
    if not entry.startswith(MCP_TOOL_PREFIX):
        return False
    server = entry[len(MCP_TOOL_PREFIX):].lstrip("_").partition("__")[0]
    return is_reserved_mcp_server_name(server)


def is_user_approved_mcp_tool(
    name: object, approved: Collection[str], known_names: Iterable[str] = ()
) -> bool:
    """Whether the user approved the MCP tool Claude Code calls ``name``.

    ``approved`` is the stored list. Approvals are stored in lowercase by older
    cores and under the real name since, while the SDK's own ``allowed_tools``
    match is case-sensitive, so a tool with capitals approved in lowercase ends
    up at the permission callback, which asks here.

    - Only ``mcp__<server>__<tool>`` names, and never a core server's: the
      adapter grants those itself.
    - Approved by its exact name, or by its lowercase form. Never lowercase to
      lowercase: an approval with capitals is for that one tool.
    - A lowercase approval that ``known_names`` (this session's real tool
      names) shows could mean another tool too counts only for the tool
      literally named that.
    """
    if not isinstance(name, str) or not name.startswith(MCP_TOOL_PREFIX):
        return False
    server, _, tool = name[len(MCP_TOOL_PREFIX):].partition("__")
    if not server or not tool or is_reserved_mcp_server_name(server):
        return False
    if name in approved:
        return True
    lowered = name.lower()
    if lowered not in approved:
        return False
    return not any(
        other != name and other.lower() == lowered for other in known_names
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Precompiled regexes for camelCase → snake_case conversion.
# Two-pass approach handles acronyms correctly:
#   "callID"   → "call_ID"  → "call_id"
#   "filePath" → "file_Path" → "file_path"
_RE_ACRONYM_BOUNDARY = re.compile(r"([A-Z]+)([A-Z][a-z])")
_RE_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")


def _camel_to_snake(name: str) -> str:
    """Convert camelCase to snake_case. Handles acronyms correctly."""
    s1 = _RE_ACRONYM_BOUNDARY.sub(r"\1_\2", name)
    s2 = _RE_CAMEL_BOUNDARY.sub(r"\1_\2", s1)
    return s2.lower()


def normalize_tool_input(tool_input: dict, sdk: str = "opencode") -> dict:
    """
    Normalize tool input parameter keys to snake_case.

    OpenCode uses camelCase keys (filePath, oldString, newString).
    Claude Code uses snake_case keys (file_path, old_string, new_string).
    We unify to snake_case so the frontend and backend only need one convention.

    Only applies to OpenCode — Claude Code already uses snake_case.
    """
    if sdk != "opencode" or not isinstance(tool_input, dict):
        return tool_input

    normalized: dict = {}
    for key, value in tool_input.items():
        snake_key = _camel_to_snake(key)
        normalized[snake_key] = value
    return normalized


def normalize_tool_name(name: str, sdk: str = "claude-code") -> str:
    """
    Normalize a tool name to the unified lowercase convention.

    Args:
        name: Raw tool name from the SDK.
        sdk: "claude-code" or "opencode".

    Returns:
        Unified lowercase tool name.
    """
    if sdk == "claude-code":
        # Check explicit mapping first (handles PascalCase built-ins)
        if name in CLAUDE_CODE_TOOL_NAME_MAP:
            return CLAUDE_CODE_TOOL_NAME_MAP[name]
        # Safety net: lowercase unmapped tools so new PascalCase tools
        # from Claude SDK still normalize correctly
        return name.lower() if name else name

    if sdk == "opencode":
        if name in OPENCODE_TOOL_NAME_MAP:
            return OPENCODE_TOOL_NAME_MAP[name]
        # Apply any MCP tool name remappings (currently none)
        if name in OPENCODE_MCP_TOOL_NAME_MAP:
            return OPENCODE_MCP_TOOL_NAME_MAP[name]
        # Other OpenCode built-ins are already lowercase
        return name

    # Unknown SDK — lowercase as fallback
    return name.lower() if name else name
