---
feature: agent_environment_core
domain: agents
one_liner: "Runs the server-side core inside every agent's Docker container — HTTP API, prompt generation, and adapters for the Claude Code and OpenCode SDK engines across multiple LLM providers."
docs:
  tech: agent_environment_core_tech.md
  multi-sdk: multi_sdk.md
  multi-sdk tech: multi_sdk_tech.md
  knowledge tool: knowledge_tool.md
  cinna tasks tools: cinna_tasks_tools.md
  opencode interactive questions: opencode_interactive_questions.md
  opencode interactive questions tech: opencode_interactive_questions_tech.md
  claude code interactive tools: claude_code_interactive_tools.md
  claude code interactive tools tech: claude_code_interactive_tools_tech.md
---
# Agent Environment Core

## Purpose

Server-side application running inside each Docker agent environment container. Provides the HTTP API, SDK integration, prompt management, and business logic that enables agent sessions to execute in isolated environments.

## Core Concepts

### Agent Environment Server

A FastAPI application deployed inside each Docker container at `/app/core/server/`. It receives requests from the backend, routes them through the appropriate SDK adapter, generates system prompts, and streams responses back.

### SDK Adapters

Pluggable adapter system supporting multiple AI providers. Each adapter converts SDK-specific messages into a unified `SDKEvent` format. Adapters are registered via a decorator-based registry and selected at runtime based on environment variables.

- **Adapter ID format**: `<adapter-type>/<provider>` (e.g., `claude-code/anthropic`, `opencode/openai`)
- **Two SDK engines:**
  - **Claude Code** — Anthropic's CLI agent SDK, communicates via Python subprocess (`claude_agent_sdk`). Supports `anthropic` (and `minimax` at the code level, but `minimax` is temporarily disabled in the UI — not currently supported).
  - **OpenCode** — Open-source multi-provider agent (OpenCode 2.2.5) driven over ACP on stdio (`opencode acp`). Supports `anthropic`, `openai`, `openai_compatible`, `google`. Custom tools are bridged via local MCP servers.

### Session Modes

- **Building Mode** - Development state. Uses Claude Sonnet for creating scripts, configuring integrations, updating documentation. Full Claude Code preset with all workspace docs
- **Conversation Mode** - Execution state. Uses Claude Haiku for running pre-built workflows. Lightweight prompt with workflow context only

### Mode / toolset matrix

Which custom toolsets each engine serves per mode (CC = Claude Code, OC = OpenCode):

| Toolset | CC building | CC conversation | OC building | OC conversation |
|---|---|---|---|---|
| knowledge | yes | no | yes | no |
| cinna `artifacts` | yes | yes | yes | yes |
| cinna `tasks` | no | yes | yes | yes |
| cinna `dashboards` | no | dashboard chats | no | yes (listed; answers `no_dashboard` outside a dashboard chat) |
| cinna `messages` | no | yes, when the backend offers it for the turn (`messages_send`; owner runs only) | no | yes (listed in every conversation chat, without `reply_to`; the backend refuses where not allowed) |
| cinna `api_requests` | if `agent_api/` exists | no | if `agent_api/` exists | no |
| cinna `capabilities` | yes | no | yes | no |

OpenCode building serving `tasks` is a recorded discrepancy, left unchanged. OpenCode conversation previously also got the knowledge bridge; `_build_config` in `environment_lifecycle.py` now adds it for building only, and existing environments pick that up on rebuild. The `capabilities` toolset (`capabilities_search`, `capabilities_propose`, pre-approved) is omitted in conversation mode on both engines; see [capability discovery](../../application/capability_discovery/capability_discovery.md).

### Custom Tools

Extension tools that give agents additional capabilities beyond built-in SDK tools:
- **Knowledge Query** - RAG-based queries against indexed knowledge sources
- **Cinna Task Tools** - The Cinna Task Protocol's eight `tasks_*` tools on the `cinna` MCP server (conversation mode): report a task's outcome, keep an own queue, delegate and receive results, answer questions, comment, read tasks. See [Cinna Task Tools](cinna_tasks_tools.md)

### Unified Event Format

All SDK adapters emit `SDKEvent` objects with a common structure:
- **type** - Event category: SESSION_CREATED, ASSISTANT, TOOL_USE, DONE, ERROR
- **content** - Human-readable message text
- **session_id** - SDK session identifier for resumption
- **metadata** - Additional event-specific data

### Session Context

Server-verified metadata injected into system prompts for integration-aware behavior. Includes integration type, sender email, subject, agent ID, and clone info. HMAC-signed by the backend to prevent tampering.

## User Stories / Flows

### 1. Building Mode Session

1. Backend creates session with `mode="building"`
2. User sends message (e.g., "Create a script to fetch emails and detect invoices")
3. Backend sends HTTP POST to `/chat/stream` on the environment container
4. Prompt generator loads: BUILDING_AGENT.md + scripts/README.md + WORKFLOW_PROMPT.md + ENTRYPOINT_PROMPT.md
5. SDK manager creates Claude client with Sonnet model and Claude Code preset
6. Agent creates scripts, updates docs, maintains catalog
7. Response events streamed back to backend, then to frontend
8. After session, backend syncs updated prompts from environment

### 2. Conversation Mode Session

1. Backend creates session with `mode="conversation"`
2. User sends message (e.g., "Process my inbox for invoices")
3. Backend sends HTTP POST to `/chat/stream` on the environment container
4. Prompt generator loads: WORKFLOW_PROMPT.md + scripts/README.md (only when `./scripts/` holds a real script) + a `## Skill Scripts` block (only when a valid skill ships a `scripts/` folder) + optional session context
5. SDK manager creates Claude client with Haiku model and lightweight prompt
6. Agent executes using pre-built scripts
7. Response events streamed to user in real-time

### 3. SDK Session Resumption

1. First message: `session_id=None` - SDK creates new session, returns `session_id` in response
2. Backend stores `session_id` in `session_metadata["external_session_id"]`
3. Follow-up messages: `session_id="existing_id"` - SDK loads conversation history, maintains context

### 4. Prompt Synchronization

**Backend to Environment** (manual edit):
1. User edits prompts in backend UI
2. Backend calls `POST /config/agent-prompts`
3. Agent env service writes files to `/app/workspace/docs/`
4. Next session uses updated prompts

**Environment to Backend** (building session):
1. Building session completes
2. Backend calls `GET /config/agent-prompts`
3. Reads current prompts from environment
4. Updates Agent model with new prompts
5. Prompts available in UI and for other environments

**Environment to Backend** (CLI live sync):
1. A watched workspace file (`docs/WORKFLOW_PROMPT.md`, `docs/ENTRYPOINT_PROMPT.md`, `docs/REFINER_PROMPT.md`, `docs/CLI_COMMANDS.yaml`, or `app-data/storage/STATUS.md`) is modified in the workspace (e.g., via a synced local edit) <!-- nocheck -->
2. Env-core's lightweight mtime-poll watcher detects the change and waits for the file to stabilise (debounce)
3. Env-core POSTs to `POST /api/v1/environments/{id}/workspace-files-changed` with the list of changed paths (the legacy `prompt-file-changed` endpoint is kept as an alias for environments built before the generic watcher shipped)
4. Backend emits `WORKSPACE_FILES_CHANGED`; handlers run `sync_agent_prompts_from_environment()`, refresh the CLI commands cache, and pull the STATUS.md snapshot — same downstream effects as a post-building-session resync

## Business Rules

### Adapter Selection

- Adapter determined by `SDK_ADAPTER_{MODE}` environment variable per mode
- Adapter ID parsed as `<adapter-type>/<provider>` - registry instantiates the correct adapter
- Adapters are cached per mode after first instantiation

### Prompt Loading

- **Static prompts** (BUILDING_AGENT.md) cached at server initialization, reused across sessions
- **Dynamic prompts** (scripts/README.md, WORKFLOW_PROMPT.md, ENTRYPOINT_PROMPT.md) loaded per request since they may change
- Missing prompt files degrade gracefully - logs warning, continues with available prompts

### Model Selection

- **Building mode**: Default model (Sonnet/larger) for better code generation quality
- **Conversation mode**: Haiku/smaller model for faster responses and lower cost
- **Model Override**: Each environment can specify an explicit model per mode (`model_override_building`, `model_override_conversation`). When set, this overrides the adapter's default. Examples: `claude-opus-5-5`, `gpt-6-sol`, `gemini-3.8-flash`.

### Session Context Verification

- Backend HMAC-signs `session_context` with `AGENT_AUTH_TOKEN` using HMAC-SHA256 before sending
- Environment verifies signature before storing - forged context is rejected
- Per-session context store keyed by `backend_session_id` supports parallel sessions
- Cleanup on stream end + TTL-based cleanup (24h) as fallback
- Session context injected as a "Server-Verified, Read-Only" section in system prompts
- Scripts bypass LLM and query context directly via `GET /session/context?session_id=X`

### Authentication

The `AGENT_AUTH_TOKEN` is a **scoped, audience-restricted JWT** (HS256) bound to
exactly one `(env_id, agent_id, owner_id)` triple. It plays three roles: inbound
bearer (backend→container, verified by string match), outbound bearer
(container→backend, scoped), and HMAC signing key for `session_context`.

- All container HTTP endpoints require `Authorization: Bearer {token}` header
  (verified by the container against its own `AGENT_AUTH_TOKEN` by string match).
- The token carries `token_type`/`aud == "agent_env"` plus `env_id`/`agent_id`
  claims and a bounded TTL (`AGENT_ENV_TOKEN_EXPIRE_DAYS`, default 1 year — was
  a 10-year plain owner JWT). The TTL is only a backstop: the token is rotated on
  every configure (create/start/wake/rebuild) and the per-env `auth_token_hash`
  rotated with it is the immediate revocation anchor. `sub` is still the owner id
  (for the HMAC role and owner resolution).
- **It cannot impersonate the owner.** The generic `get_current_user` dependency
  rejects it (its `aud` fails an audience-less decode), so credential / agent /
  session / file endpoints are inaccessible to it. Container→backend callbacks
  (task tools, knowledge query, security-event report, env file/spec callbacks)
  authenticate ONLY via the scoped `AgentEnvContextDep`, which resolves
  `(environment, agent, owner)` and enforces that the call touches only the
  originating env's own scope. Outbound callbacks also send `X-Agent-Env-Id`.
- **Rotated** on every configure (create / start / restart / rebuild) and
  **server-side revocable**: a SHA-256 hash of the current token is stored on
  `agent_environment.auth_token_hash`; mutating it (or rotating the token)
  instantly invalidates all previously-issued tokens for that env.
- Regenerated on every environment rebuild and start operation.

## Architecture Overview

```
Backend ──HTTP POST──→ Environment Container (FastAPI)
                           │
                           ├──→ Routes (routes.py) ── validates, stores context
                           │        │
                           ├──→ SDK Manager ── selects adapter, manages lifecycle
                           │        │
                           ├──→ Prompt Generator ── builds mode-specific system prompts
                           │        │
                           ├──→ SDK Adapter ── sends to LLM, streams SDKEvents
                           │        │   ├── ClaudeCodeAdapter (subprocess, port-less)
                           │        │   │       └── ClaudeCodeEventTransformer (message → SDKEvent)
                           │        │   └── OpenCodeAdapter (ACP stdio → opencode acp)
                           │        │           ├── OpenCodeEventTransformer (ACP update → SDKEvent)
                           │        │           └── MCP bridge servers (custom tools)
                           │        │
                           └──→ Agent Env Service ── workspace file operations

                    ←──SSE stream──┘
```

## Integration Points

- **Agent Environments** - Core runs inside the Docker container defined by [Agent Environments](../agent_environments/agent_environments.md)
- **Agent Sessions** - Backend session service creates/manages sessions that invoke environment core endpoints. See [Agent Sessions](../../application/agent_sessions/agent_sessions.md)
- **Agent Prompts** - Prompt generator loads and constructs prompts for both modes. See [Agent Prompts](../agent_prompts/agent_prompts.md) <!-- TODO: create agent_prompts docs -->
- **Multi SDK** - Adapter system enables multi-provider support. See [Multi SDK](multi_sdk.md)
- **Streaming** - Response events flow through the backend streaming pipeline. See [Streaming](../../application/realtime_events/frontend_backend_agentenv_streaming.md)
- **Agent Environment Data Management** - Prompt sync and credential sync operations. See [Data Management](../agent_environment_data_management/agent_environment_data_management.md)
- **Knowledge Query Tool** - RAG-based knowledge queries from building mode. See [Knowledge Tool](knowledge_tool.md) aspect and [Knowledge Sources](../../application/knowledge_sources/knowledge_sources.md)
- **Agent Handover** - `tasks_targets` / `tasks_create` with an `assignee` delegate to another agent; configured handovers are prompt data. See [Agent Handover](../agent_handover/agent_handover.md) and [Cinna Task Tools](cinna_tasks_tools.md)
- **Input Tasks** - The `cinna` server's `tasks_*` tools report outcomes (`tasks_report`), comment with files, and create own-queue tasks, delegations and subtasks; the report rule blocks unreported agent-given work on protocol environments. See [Input Tasks](../../application/input_tasks/input_tasks.md)
- **Tools Approval** - Plugin-provided tools require explicit user approval before autonomous use; approval state synced to environments. See [Tools Approval Management](tools_approval_management.md)
- **Agent Skills credential slots** - `core/cinna_api/credentials.py` gains `by_slot` / `require_slot` / `agent_api_session`, so a skill's script finds the credential it needs by **slot** (the entry's top-level `service_uri`) instead of by uuid, and fails with a sentence naming the slot when it is missing or unfilled. `BUILDING_AGENT.md` carries the authoring guidance — how to declare `credentials:` in a `SKILL.md`, how a script consumes a slot, and the convention that a script reporting a missing credential should tell the user how to fix it. **New SDK code means an environment rebuild**: a pre-feature container still receives `service_uri` and `is_placeholder` in `credentials.json`, it simply has no helper to read them with. See [Agent Skills](../agent_skills/agent_skills.md) and [Agent Credentials](../agent_credentials/agent_credentials.md)
- **Agent Webapp** - Three dedicated endpoints serve static files, execute Python data scripts, and report webapp metadata from `/app/workspace/webapp/`. See [Agent Webapp](../agent_webapp/agent_webapp.md)
- **Cinna CLI Integration** - `WS /sync/exec` endpoint enables bidirectional Mutagen-based workspace sync tunnelled through the backend; a file watcher triggers prompt resync when prompt files change. See [Cinna CLI Integration](../../application/cinna_cli_integration/cinna_cli_integration.md)

## GitHub for `gh` and `git`

When GitHub is on and an enabled plugin of the agent declares a repository, the environment sets up `gh` and `git` so they use the agent owner's GitHub sign-in for the repositories the plugins need ([GitHub Account](../../application/github_account/github_account.md#what-an-agent-gets) lists what a token can do and when it is given). Otherwise nothing is set up and the agent is as without it.

- **`gh`** is Cinna's wrapper, reached through the link `/usr/local/bin/gh`. If the agent has its own login (`GH_TOKEN`, `GITHUB_TOKEN` or `~/.config/gh/hosts.yml`), or `gh` is on another host, the wrapper runs the real `gh` untouched. `gh auth login|token|refresh|setup-git` is refused ("Cinna signs in to GitHub for this agent.").
- **`git`** asks a credential helper for github.com; a public clone needs nothing. If the user's own git config already has a credential helper, Cinna does not add its own.
- **Commit identity** is the owner's GitHub name and noreply email, unless the repository or user sets their own.
- **`CINNA_REPOS_FILE`** points to `/run/cinna/repos.json`, the list of repositories (role, address, access, path, whether cloned, status) the agent's scripts read with the kit's `scripts/cinna_repos.py`. It is rewritten with every chat message, so a `/run:` command, webapp or agent-API call sees the last turn's list. During someone else's run the list is empty.
- GitHub tokens in streamed events are redacted like other secrets.
- **Existing environments** get all of it on their next start, wake or rebuild (the image and core are replaced then). Until then `gh` is unchanged and the helper says it is not in Cinna.

The agent can bypass all of this; the backend's per-request decision is what limits access. Technical details: [tech](agent_environment_core_tech.md#github-for-gh-and-git).

## Plugin MCP servers the owner signed in to

The engine does not talk to such a server directly. A relay in the container passes its requests to Cinna, which adds the owner's token, so the container never holds it. For this the engines load a copy of the plugin from `/run/cinna/plugins` (outside the workspace, not published with a bundle) in which the server is the relay; plugins without such a server load in place. When Cinna refuses, the server looks empty and the turn goes on. Needs a rebuilt environment. Rules: [Agent Plugins](../agent_plugins/agent_plugins.md#mcp-servers-sign-in-once-per-user); technical: [tech](agent_environment_core_tech.md#plugin-mcp-relay).

## Agent Task MCP Tools

Conversation-mode sessions get the Cinna Task Protocol's `cinna` MCP server: `tasks_targets`, `tasks_list`, `tasks_get`, `tasks_create`, `tasks_update`, `tasks_comment`, `tasks_report`, `tasks_reply` (Claude Code names `mcp__cinna__tasks_*`, OpenCode names `cinna_tasks_*`). All are pre-approved. Building mode sessions get no task tools. Names, descriptions and input schemas are read at runtime from `/app/core/protocols/tasks.schema.json`, installed with the `cinna-tasks` platform skill at every create and rebuild.

The former `agent_task` server (`create_task`, `create_subtask`, `add_comment`, `update_status`, `get_details`, `list_tasks`, `handover_report`) is no longer registered; its names stay, deprecated, only in the pre-approval lists for environments built before the change.

The system prompt carries data only — a task context block (current task with `report required`, chain depth, open delegations, ready tasks) and the configured handovers — while the `cinna-tasks` skill explains the tools. Each environment's `task_protocol_version` (announced on the stream's `done` event) gates these prompts and the report rule; an environment at 0 keeps the legacy texts.

Tool-by-tool behaviour, prompts and file references: [Cinna Task Tools](cinna_tasks_tools.md).

### Dashboard tile tools

The same `cinna` server also offers `dashboards_tiles` and `dashboards_update_tile` (Claude Code `mcp__cinna__dashboards_*`, OpenCode `cinna_dashboards_*`, both pre-approved), read from `/app/core/protocols/dashboards-tools.schema.json`. They act on the dashboard of the current chat and only in a chat opened from a dashboard. Claude Code gets them only when the session context carries a verified `dashboard_id`; OpenCode caches its tool list, so they are listed in every conversation chat and answer `no_dashboard` outside a dashboard chat. On OpenCode a session plugin (`cinna_session_plugin.js`) tags each dashboard tool call with the OpenCode session id and the bridge reads that session's own context file, falling back to the shared file when the plugin is absent; on a non-200 from the backend only the status and error code are logged. Results are JSON text (the Claude SDK drops structured content). The system prompt gains a Dashboards section when the `cinna-dashboards` skill is installed. See [Agent Components](../../application/user_dashboards/agent_components.md).

---

## API Endpoints

### Chat

- `POST /chat/stream` - Streaming chat (SSE). Accepts message, mode, agent_sdk, session_id. Returns server-sent events: session_created, assistant, tool, done, error
- `POST /chat` - Synchronous chat (non-streaming). Same request model, returns complete response text

### CLI Sync

- `WS /sync/exec` - Internal-only WebSocket (reachable only from the backend's internal Docker network). Spawns `mutagen-agent` inside the container with `cwd = WORKSPACE_ROOT`, pipes its stdio bidirectionally over the WebSocket. Used by the backend sync-stream tunnel for live CLI workspace sync. See [Cinna CLI Integration](../../application/cinna_cli_integration/cinna_cli_integration.md)

### Configuration

- `GET /config/agent-prompts` - Get current prompts (workflow_prompt, entrypoint_prompt) from workspace docs
- `POST /config/agent-prompts` - Update prompts in workspace docs directory

### Webapp

- `GET /webapp/status` - Webapp metadata: exists, total_size_bytes, file_count, has_index, api_endpoints
- `GET /webapp/{path:path}` - Serve static file from `webapp/` with ETag/Last-Modified/304 caching headers
- `POST /webapp/api/{endpoint}` - Execute Python data script (`webapp/api/{endpoint}.py`) via stdin/stdout, timeout up to 300s

### Dashboards

All `POST`, JSON body, agent-env token, `Cache-Control: no-store`:

- `POST /dashboards/components` - List the agent's dashboard components (own and skill) with checker findings
- `POST /dashboards/file` - Serve a file of a component by path (`api`, dot segments and escapes refused)
- `POST /dashboards/run` - Run a component endpoint through the shared endpoint runner
- `POST /dashboards/source-file` - Read the component's `source.file` under `app-data/` or `files/`

Environments built before this feature answer 404, surfaced by the backend as `adapter_unsupported`. See [Agent Components tech](../../application/user_dashboards/agent_components_tech.md#env-core-inside-the-environment).

### Utility

- `GET /health` - Health check (status, timestamp, uptime). Used by Docker HEALTHCHECK and backend monitoring
- `GET /session/context` - Get session context metadata. Optional `?session_id=` for per-session HMAC-verified context
- `GET /sdk/sessions` - List SDK sessions (debugging)
- `DELETE /sdk/sessions/{session_id}` - Close SDK session (sessions auto-cleanup)

## Environment Variables

**Required:**
- `CLAUDE_CODE_WORKSPACE` - Path to workspace (`/app/workspace`)
- `ENV_ID` - Environment UUID
- `AGENT_ID` - Agent UUID
- `AGENT_AUTH_TOKEN` - JWT bearer token for backend API authentication

**Anthropic Credentials** (auto-detected by prefix):
- `ANTHROPIC_API_KEY` - Traditional API key (prefix: `sk-ant-api*`)
- `CLAUDE_CODE_OAUTH_TOKEN` - OAuth token (prefix: `sk-ant-oat*`)

**SDK Adapter Configuration:**
- `SDK_ADAPTER_BUILDING` - Adapter ID for building mode (default: `claude-code/anthropic`)
- `SDK_ADAPTER_CONVERSATION` - Adapter ID for conversation mode (default: `claude-code/anthropic`)

**OpenCode Credentials** (injected into `.opencode/` config files, not env vars):
- All OpenCode provider credentials (Anthropic, OpenAI, Google, OpenAI-compatible) are written to per-mode config JSON files by `_generate_opencode_config_files()` in `environment_lifecycle.py`

**Optional:**
- `CLAUDE_CODE_PERMISSION_MODE` - Permission mode for SDK (default: `acceptEdits`)
- `DUMP_LLM_SESSION` - Enable session logging to `/app/workspace/logs/` (`true`/`false`)
- `ENV_NAME` - Human-readable environment name

## File Layout (Inside Container)

```
/app/
├── BUILDING_AGENT.md              # Instance-specific building prompt (copied from template on init)
├── core/                          # System code (from shared app_core_base, read-only mount, baked into Docker image)
│   ├── prompts/
│   │   ├── BUILDING_AGENT.md      # Building mode system prompt
│   │   ├── AGENT_DESIGN_PATTERNS.md  # Generated from Local Agent Kit guide 13 (read on demand)
│   │   ├── COMPLEX_AGENT_DESIGN.md   # Skills, cache/state, side effects, OK pattern (read on demand)
│   │   ├── REST_API_BUILDING.md   # Producer agent API + response design (read on demand)
│   │   └── WEBAPP_BUILDING.md     # Webapp building instructions (read by agent on demand)
│   ├── server/                    # FastAPI server application
│   │   ├── routes.py              # HTTP endpoints + session context helper + webapp endpoints
│   │   ├── sdk_manager.py         # Multi-adapter SDK orchestrator
│   │   ├── prompt_generator.py    # System prompt construction
│   │   ├── agent_env_service.py   # Workspace file operations
│   │   ├── active_session_manager.py  # Per-session context store (HMAC-verified)
│   │   ├── models.py              # Pydantic request/response models
│   │   ├── sdk_utils.py           # SessionEventLogger (shared JSONL logger), format_message_for_debug
│   │   ├── adapters/              # SDK adapter implementations
│   │   │   ├── base.py            # SDKEvent, SDKConfig, BaseSDKAdapter, AdapterRegistry
│   │   │   ├── claude_code_sdk_adapter.py   # ClaudeCodeAdapter (claude-code/* variants)
│   │   │   ├── claude_code_event_transformer.py  # ClaudeCodeEventTransformer — Claude SDK message → SDKEvent
│   │   │   ├── opencode_sdk_adapter.py      # OpenCodeAdapter (opencode/* variants, ACP over stdio)
│   │   │   ├── acp_client.py                # AcpClient — JSON-RPC over the engine's stdio
│   │   │   ├── usage_metadata.py            # per-turn usage metadata (both adapters)
│   │   │   ├── opencode_event_transformer.py    # OpenCodeEventTransformer — stateful ACP update translator
│   │   │   ├── tool_name_registry.py  # Unified lowercase tool name convention: maps, PRE_APPROVED_TOOLS, normalize_tool_name()
│   │   │   └── sqlite_session_service.py  # SQLite-based session persistence
│   │   └── tools/                 # Custom agent tools
│   │       ├── knowledge_query.py # RAG knowledge source queries
│   │       ├── cinna_tasks_protocol.py  # `cinna` task tools: specs from tasks.schema.json, backend client
│   │       ├── cinna_tasks_claude.py    # `cinna` in-process SDK server (Claude Code)
│   │       └── mcp_bridge/        # MCP stdio servers for OpenCode custom tools
│   │           ├── knowledge_server.py   # Wraps knowledge_query tool
│   │           └── cinna_server.py       # `cinna` task tools (OpenCode)
│   ├── protocols/tasks.schema.json  # Installed per environment from the kit (Cinna Task Protocol)
│   ├── skills/cinna-tasks/          # Installed per environment from the kit (platform skill)
│   └── scripts/
│       └── get_session_context.py # Stdlib-only helper for agent scripts
└── workspace/                     # User workspace (volume-mounted, persists across rebuilds)
    ├── scripts/                   # Python scripts created by agent
    │   └── README.md              # Scripts catalog (auto-maintained)
    ├── docs/                      # Agent prompts (bundle-owned)
    │   ├── WORKFLOW_PROMPT.md      # Workflow system prompt
    │   └── ENTRYPOINT_PROMPT.md   # Trigger message definition
    ├── app-data/                  # Per-install persistent volume (NOT part of bundle)
    │   └── storage/
    │       └── STATUS.md          # Optional self-reported status (see below)
    ├── credentials/               # API keys and service accounts
    ├── logs/                      # Session logs (when enabled)
    └── webapp/                    # Web app files (HTML/CSS/JS + Python data scripts)
        ├── index.html             # Entry point
        ├── assets/                # CSS, JS, images
        └── api/                   # Python data endpoint scripts
```

**Source of truth**: All `app/core/` files live in `backend/app/env-templates/app_core_base/core/` and are shared across all environment templates. Individual templates (`general-env`, `python-env-advanced`) only contain template-specific files (Dockerfile, docker-compose template, workspace structure).

**Agent self-reported status**: Agents may publish a `STATUS.md` under the per-install App Data storage area (`/app/workspace/app-data/storage/STATUS.md`) to broadcast current state (severity, summary, freeform detail). This file is surfaced via the `/agent-status` command and the dashboard status tile without requiring an active session. It lives in App Data — not in `docs/` — because status reflects the runtime health of a specific install rather than bundle-shipped content. See [Agent Status Command](../agent_commands/agent_status_command.md) for the full specification.

