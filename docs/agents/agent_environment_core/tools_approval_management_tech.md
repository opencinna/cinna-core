# Tools Approval Management - Technical Details

## File Locations

### Backend

| File | Purpose |
|------|---------|
| `backend/app/models/agents/agent.py` | `agent_sdk_config` JSON field, `AgentSdkConfig` Pydantic schema (`sdk_tools`, `allowed_tools`) |
| `backend/app/services/agents/agent_service.py` | `get_sdk_config()`, `add_allowed_tools()`, `get_pending_tools()`, `update_sdk_tools()`, `sync_allowed_tools_to_environment()` |
| `backend/app/services/plugins/llm_plugin_service.py` | `build_plugin_manifest()` — always carries `allowed_tools`; `_approved_tools()` reads the column |
| `backend/app/services/environments/environment_lifecycle.py` | `_sync_plugins_to_environment()` — pushes the plugin manifest |
| `backend/app/api/routes/agents.py` | Tool management endpoints: `sdk-config`, `allowed-tools`, `pending-tools` |
| `backend/app/services/sessions/tool_approvals.py` | `is_tool_approved()`, the comparison the turn and the message list share; `name_to_approve()`, which accepts the event's `native_tool_name` |
| `backend/app/api/routes/messages.py` | Filters `tools_needing_approval` against current `allowed_tools` on message fetch (response-only) |
| `backend/app/services/sessions/message_service.py` | Stores `tools_needing_approval` in message metadata during streaming |

### Agent-Env (inside Docker container)

**Base path**: `backend/app/env-templates/app_core_base/core/server/`

| File | Purpose |
|------|---------|
| `agent_env_service.py` | `get_plugins_settings()` — full `settings.json` content; `get_allowed_tools()` — returns `allowed_tools` array |
| `sdk_manager.py` | `send_message_stream()` — defines pre-allowed list, merges with `get_allowed_tools()`, passes to `ClaudeAgentOptions` |
| `adapters/tool_name_registry.py` | Single source of truth for tool naming: `CLAUDE_CODE_TOOL_NAME_MAP`, `OPENCODE_MCP_TOOL_NAME_MAP`, `PRE_APPROVED_TOOLS`, `normalize_tool_name()` |

### Frontend

| File | Purpose |
|------|---------|
| `frontend/src/hooks/useToolApproval.ts` | Approval state management; reads `tools_needing_approval` from message metadata; calls `PATCH /agents/{id}/allowed-tools` |
| `frontend/src/components/Chat/MessageBubble.tsx` | Detects tool messages requiring approval, renders action |
| `frontend/src/components/Chat/MessageActions.tsx` | "Approve Tools" button with mutation loading state |

## Database Schema

**Table**: `agent` — `backend/app/models/agents/agent.py`

`agent_sdk_config` is a JSON column storing an `AgentSdkConfig` object:

| Key | Type | Purpose |
|-----|------|---------|
| `sdk_tools` | `list[str]` | All tools discovered from agent environments (tracking/display) |
| `allowed_tools` | `list[str]` | Tools approved by user for automatic SDK permission |

## API Endpoints

**Route file**: `backend/app/api/routes/agents.py`

| Endpoint | Method | Request Body | Response | Purpose |
|----------|--------|--------------|----------|---------|
| `/agents/{id}/sdk-config` | GET | — | `AgentSdkConfig` | Returns current discovered and approved tools |
| `/agents/{id}/allowed-tools` | PATCH | `AllowedToolsUpdate { tools: list[str] }` | `AgentSdkConfig` | Adds to allowed list, syncs to active environment |
| `/agents/{id}/pending-tools` | GET | — | `PendingToolsResponse { pending_tools: list[str] }` | Returns `sdk_tools` minus `allowed_tools` |

## Services & Key Methods

**Agent Service**: `backend/app/services/agents/agent_service.py`
- `get_sdk_config(agent_id)` — Returns `AgentSdkConfig`
- `add_allowed_tools(agent_id, tools)` — Appends to `allowed_tools` (deduplicates)
- `get_pending_tools(agent_id)` — Returns `sdk_tools - allowed_tools`
- `update_sdk_tools(agent_id, tools)` — Incrementally adds newly discovered tools to `sdk_tools`
- `sync_allowed_tools_to_environment(agent_id)` — Triggers plugin sync with updated `allowed_tools`

**Plugin Service**: `backend/app/services/plugins/llm_plugin_service.py`
- `build_plugin_manifest(session, agent_id)` — `allowed_tools` is always a list, read from the `agent_sdk_config` column (not an `Agent` the session already holds); the sync loop reads it again before each environment's `set_plugins`

**Environment Lifecycle**: `backend/app/services/environments/environment_lifecycle.py`
- `_sync_plugins_to_environment()` — Builds the manifest and hands it to `adapter.set_plugins()`

**Agent Env Service** (container): `backend/app/env-templates/app_core_base/core/server/agent_env_service.py`
- `get_plugins_settings()` — Reads `/app/workspace/plugins/settings.json` and returns full content
- `get_allowed_tools()` — Returns `settings["allowed_tools"]`; anything that is not a list of names counts as empty
- `install_plugins(manifest)` — An `allowed_tools` list replaces the stored one; absent or null keeps it

**SDK Manager** (container): `backend/app/env-templates/app_core_base/core/server/sdk_manager.py`
- `send_message_stream()` — Defines hardcoded pre-allowed list; calls `get_allowed_tools()`; merges both into `ClaudeAgentOptions(allowed_tools=...)`

**Tool Name Registry** (container): `backend/app/env-templates/app_core_base/core/server/adapters/tool_name_registry.py`
- `CLAUDE_CODE_TOOL_NAME_MAP` — PascalCase → lowercase mapping for all Claude Code built-in tools
- `OPENCODE_MCP_TOOL_NAME_MAP` — reserved for future MCP tool name remapping (currently empty)
- `PRE_APPROVED_TOOLS` — canonical frozenset of all pre-approved tool names (unified lowercase)
- `RESERVED_MCP_SERVER_NAMES` / `is_reserved_mcp_server_name(name)` — core's MCP server names (`agent`, `agent_task`, `cinna`, `knowledge`), normalised the way OpenCode server keys are (lowercase, non-`[a-z0-9_]` → `_`, outer `_` stripped). Enforced at config generation from three places: `AgentEnvService._read_plugin_mcp_servers` (drops the server from OpenCode's plugin artifacts), `AgentEnvService.get_user_mcp_servers_for_mode` (drops an MCP-provider manifest entry on both engines, which would otherwise replace the `cinna` / `knowledge` bridge it is merged after), and `ClaudeCodeAdapter._loadable_plugins` (does not load a plugin whose `.mcp.json` / `plugin.json` declares one, via `AgentEnvService.reserved_plugin_mcp_server_names`, because Claude Code reads the plugin's servers itself). The backend copy is `app/services/plugins/reserved_mcp_names.py`; `tests/unit/test_reserved_mcp_server_names.py` asserts the two sets are equal
- `is_user_approved_mcp_tool(name, approved, known_names)` — the permission callback's check in `ClaudeCodeAdapter`, beside `_asks_for_missing_approval(tool_name, context)`: no `decision_reason`, and an `addRules`/`allow` suggestion naming the tool, which CLI 2.1.318 sends only for a plainly missing approval. `names_reserved_mcp_server(entry)` filters the stored list first. `known_names` are the CLI init message's `tools` plus the names seen at the callback. Tests: `tests/unit/test_user_approved_tools.py`
- `normalize_tool_name(name, sdk)` — normalizes any tool name to the unified lowercase convention; used by all adapters when emitting `tools_init` and `TOOL_USE` events

## Tool Naming Convention

All tool names throughout the system use **unified lowercase**:
- Claude Code natively emits PascalCase names (`Read`, `Bash`, `WebFetch`). The `ClaudeCodeAdapter` normalizes these to lowercase (`read`, `bash`, `webfetch`) before emitting `SDKEvent` objects.
- OpenCode natively emits lowercase names — no normalization needed for built-ins. Under OpenCode 2 over ACP the tool name comes from the `tool_call` `name` (an update for an unseen call is named from its `kind` only when its `title` confirms a built-in, else it is the unknown `tool`; see [Multi-SDK Tech](multi_sdk_tech.md)); `OpenCodeEventTransformer` keeps the lowercase convention and MCP tools stay `<server>_<tool>` because the generated config turns Code Mode off. `PRE_APPROVED_TOOLS` carries `execute` (OpenCode 2); `list`/`patch` are marked DEPRECATED in the registry and in `message_service.PRE_ALLOWED_TOOLS`.
- Permission asks (`session/request_permission`) are rejected once with the engine's `reject_once` option and surfaced as `SYSTEM` `subtype="permission_asked"`; see [Multi-SDK Tech](multi_sdk_tech.md). Config action names in `_LEGACY_PERMISSION_ACTIONS`: `bash`->`shell`, `write`/`patch`->`edit`, `task`->`subagent`.
- Both Claude Code and OpenCode register the task tools on the `cinna` MCP server (`mcp__cinna__tasks_*` / `cinna_tasks_*`, listed in `CINNA_TASK_TOOL_NAMES_CLAUDE` / `CINNA_TASK_TOOL_NAMES_OPENCODE`); the deprecated `agent_task` names remain in the pre-approved set for one release.
- Google ADK tools are defined as lowercase Python functions (`bash`, `read`).

The backend `message_service.py` maintains a `PRE_ALLOWED_TOOLS` set that mirrors `tool_name_registry.PRE_APPROVED_TOOLS`. Approvals are compared by `tool_approvals.is_tool_approved()`. `ClaudeCodeEventTransformer` adds `metadata.native_tool_name` to a tool event when an MCP tool's real name has capitals; it is not stored with the event.

## Workspace Structure

**File**: `/app/workspace/plugins/settings.json` (inside container)

Contains both `active_plugins` and `allowed_tools` keys. Example structure:
- `active_plugins` — list of enabled plugin configurations
- `allowed_tools` — list of approved tool names (e.g., `mcp__plugin_context7__resolve-library-id`)

## Security

- Approval mutations are scoped to the agent owner — standard `CurrentUser` dependency injection enforces ownership
- Pre-allowed tools list is hardcoded in container server code (`:ro` mount) — cannot be modified by users or agents
- `sdk_tools` is populated from agent-env discovery only (tracking); `allowed_tools` is modified by user API calls only
- Message-level filtering (`tools_needing_approval` vs `allowed_tools`) is response-only — no DB writes during message fetch, preventing race conditions
