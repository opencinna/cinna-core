---
feature: tools_approval
domain: tasks
one_liner: "Gates tools a plugin introduces behind explicit one-time user approval, stored per agent and merged with the always-allowed core SDK tools."
docs:
  tech: tools_approval_management_tech.md
---
# Tools Approval Management

## Purpose

Controls which tools agent environments are permitted to use autonomously. Plugin-provided tools (e.g., MCP server tools) require explicit user approval before the agent can use them without pausing execution.

## Core Concepts

### Two-Tier Tool Authorization

**Pre-Allowed Tools** (no approval required)
- Core SDK tools always permitted: `read`, `edit`, `glob`, `grep`, `bash`, `write`, `webfetch`, `websearch`, `todowrite`, `task`, `skill`, `askuserquestion`, and others. Claude Code CLI 2.1.x adds `toolsearch` (the loader for deferred MCP tools such as `mcp__cinna__artifacts_publish`) and `taskstop` (successor of `killshell`); its other new built-ins (cron, worktree, `sendmessage`, `workflow`, `monitor`, `schedulewakeup`, …) still need approval
- OpenCode-only built-ins also pre-allowed: `execute` (OpenCode 2). `list` and `patch` (OpenCode 1.x built-ins) stay in the set, deprecated, until the fleet is on image 2.x
- **OpenCode 2 permission asks:** the generated config allows everything (`*` first, last match wins), so a normal tool never asks. When the engine does ask (`session/request_permission`, e.g. a path outside the allowed directories), env-core rejects that ask once, shows "Permission requested and denied" in the chat, and re-prompts the model once so the turn still ends cleanly. The OpenCode 2 action names are `shell`, `edit`, `subagent`, `skill`, `external_directory` (1.x `bash`, `write`/`patch`, `task`)
- MCP bridge tools pre-allowed: knowledge query (`mcp__knowledge__*`) and the Cinna Task Protocol tools (`mcp__cinna__tasks_*`). Both naming conventions are pre-allowed — Claude Code's `mcp__{server}__{tool}` and OpenCode's `{server}_{tool}` (e.g., `cinna_tasks_report`); the former `agent_task` names stay pre-allowed, deprecated, for environments built before the protocol
- An OpenCode tool call env-core cannot name (an update whose opening `tool_call` was never seen and whose kind and title do not confirm a built-in) is shown as `tool` and never flagged for approval; an MCP tool is never given a built-in's name from its kind
- Canonical set defined in `adapters/tool_name_registry.PRE_APPROVED_TOOLS` (inside agent-env); mirrored in `backend/app/services/sessions/message_service.py` (`PRE_ALLOWED_TOOLS`)
- All tool names are shown in the **unified lowercase convention** (OpenCode MCP tools keep their own case); an approval is stored under the tool's real name, see [Approval Storage](#approval-storage)
- **Not the same thing as Claude Code's own `checkPermissions()` behavior:** this list only gates whether the chat UI shows an "Approve Tools" button — it says nothing about whether the Claude Code CLI itself can run a tool unattended. `askuserquestion` and `exitplanmode` are both in this list (no approval button needed) yet the CLI hardcodes both as always requiring interactive permission approval regardless of this list or `allowed_tools`/`permission_mode` — see [Claude Code Interactive Tools](claude_code_interactive_tools.md).

**User-Approved Tools** (require explicit approval)
- Tools introduced by installed plugins (MCP servers, custom commands)
- Stored in the agent's `agent_sdk_config.allowed_tools` field
- Synced to agent environments via `settings.json`

### Approval Persistence

Tool approvals are stored at the agent level, not the session level:
- Persist across all sessions
- Shared between building and conversation modes
- Propagated to all active environments when updated

### Settings.json Integration

Tool approvals are bundled with plugin configuration in a single settings file:
- `settings.json` contains both `active_plugins` and `allowed_tools`
- Shares the same sync mechanism as plugin configuration
- Environment reads settings on each SDK session initialization

## User Stories / Flows

### 1. Approving a Plugin Tool

1. User installs a plugin that provides MCP tools (e.g., Context7)
2. Agent executes and encounters an unapproved tool → SDK pauses execution
3. Message stored with `tools_needing_approval` in metadata
4. Frontend shows "Approve Tools" button on the message
5. User clicks approve → backend updates `agent.agent_sdk_config.allowed_tools`
6. Backend syncs updated `settings.json` to running environment
7. On next SDK session initialization, merged tool list (pre-allowed + user-approved) is used
8. Subsequent executions proceed without interruption

### 2. Tool Approval Display on Page Reload

1. Message created with `tools_needing_approval` stored as a metadata snapshot
2. User approves tools → `agent.agent_sdk_config.allowed_tools` updated in DB
3. User reloads page → `GET /sessions/{id}/messages` called
4. Backend filters `tools_needing_approval` against current `allowed_tools` (response-only, no DB write)
5. Frontend receives filtered list — button only shows for genuinely pending tools

This prevents stale approval buttons appearing after tool approval.

## Business Rules

### Pre-Allowed vs User-Approved

- Core SDK tools are always pre-allowed regardless of plugin state
- Every new tool from a plugin requires at least one explicit user approval
- Approval is permanent — no per-session re-approval needed once granted
- Core's MCP server names are reserved: `agent`, `agent_task`, `cinna` and `knowledge` (case-insensitive; `-` counts as `_`). Pre-approval matches tool names exactly (`mcp__<server>__<tool>` / `<server>_<tool>`), so a non-core server under one of these names would have its tools skip approval. A plugin declaring one is refused at install and at upgrade (`409 reserved_mcp_server_name`, see [Agent Plugins](../agent_plugins/agent_plugins.md)); at config generation a plugin server or MCP-provider entry using one is dropped with a logged warning, on both engines. Core's own bridges are told apart by where they come from (the adapters add them), never by name

### Approval Storage

- Approvals stored in `agent.agent_sdk_config.allowed_tools` (JSON field on agent model)
- No duplicates stored — approving an already-approved tool is idempotent
- Agent-level storage means one approval covers all environments for that agent
- **An approval is stored under the tool's real name.** Claude Code matches `allowed_tools` case-sensitively while the chat shows names in lowercase, so the environment adds an MCP tool's real name to the tool event and that is what the user approves. Core takes it only when it equals the name shown apart from case; anything else is ignored
- **An approval already stored in lowercase keeps working.** When such a tool asks for permission, the environment allows it if the list holds its lowercase form and the missing approval is the only reason Claude Code asks; an ask by a plugin hook, an ask rule or a tool that requires user interaction stays denied. MCP tools only; a reserved core server, a wildcard, a prefix or a bare server name never matches; an approval with capitals is for that one tool (Claude Code settles exact names itself); and when two of the session's tools differ only by case, a lowercase approval counts only for the one literally named that. The approvals are read once, when the turn starts, and entries for core's reserved servers are dropped before the list reaches Claude Code
- The button uses the same rule (live turn and message list): a name with capitals is approved as written or in lowercase, a lowercase name in any case

### Sync Mechanism

- Same pattern as plugin configuration sync: backend updates DB, then syncs `settings.json` to environment
- Only `settings.json` needs updating — no plugin file re-sync required
- Every plugin manifest core pushes carries the approvals as stored at that moment, an empty list if none, so a plugin sync never wipes them. In the environment a list replaces what `settings.json` holds; a manifest without one (an older core) leaves it as it is
- Running environments receive approvals immediately upon user action

### Message-Level Filtering

- `tools_needing_approval` in message metadata is a point-in-time snapshot
- On message fetch, backend filters this field against current `allowed_tools` (response-only, no DB write)
- Ensures approval UI is accurate regardless of when tools were approved relative to page load

## Architecture Overview

```
User approves tools
        │
        ▼
Backend API ──→ agent_service.add_allowed_tools() ──→ Agent.agent_sdk_config.allowed_tools (DB)
        │
        ▼
agent_service.sync_allowed_tools_to_environment()
        │
        ▼
llm_plugin_service.build_plugin_manifest() ──→ adapter.set_plugins()
        │
        ▼
Environment Container: /app/workspace/plugins/settings.json
        │
        ▼
sdk_manager.send_message_stream()
        │
        ├── pre-allowed tools (hardcoded)
        ├── user-approved tools (from settings.json)
        └── merged list → ClaudeAgentOptions(allowed_tools=...), and can_use_tool
            for an approved MCP tool the case-sensitive list doesn't match
```

## Integration Points

- **Agent Plugins** — Plugin installation introduces new MCP tools that enter the approval queue. See [Agent Plugins](../agent_plugins/agent_plugins.md)
- **Multi SDK** — Pre-allowed tool merging and `ClaudeAgentOptions` construction happen in the SDK manager. See [Multi SDK](multi_sdk.md)
- **Agent Credentials** — Same environment HTTP sync pattern used for credential and plugin updates. See [Agent Credentials](../agent_credentials/agent_credentials.md)
- **Agent Sessions** — `tools_needing_approval` is attached to messages during streaming; filtered on fetch. See [Agent Sessions](../../application/agent_sessions/agent_sessions.md)
- **Claude Code Interactive Tools** — the separate, CLI-internal ask-only permission mechanism for `AskUserQuestion`/`ExitPlanMode` that this list does not override. See [Claude Code Interactive Tools](claude_code_interactive_tools.md)
