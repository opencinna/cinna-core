# Agent Environment Core - Technical Details

## File Locations

### Core Server (inside Docker container)

**Base path**: `backend/app/env-templates/app_core_base/core/server/`

| File | Purpose |
|------|---------|
| `routes.py` | HTTP API endpoints, `_store_session_context()` helper, SSE streaming |
| `sdk_manager.py` | Multi-adapter SDK orchestrator, adapter selection and caching |
| `prompt_generator.py` | System prompt construction for building and conversation modes |
| `agent_env_service.py` | Business logic for workspace file operations (read/write prompts) |
| `active_session_manager.py` | Per-session context store with HMAC verification, TTL cleanup |
| `models.py` | Pydantic request/response models (`ChatRequest`, `ChatResponse`, `AgentPromptsResponse`, etc.) |
| `sdk_utils.py` | `SessionEventLogger` class (shared JSONL logger for all adapters), `format_message_for_debug`, deprecated `format_sdk_message` |

### SDK Adapters

**Base path**: `backend/app/env-templates/app_core_base/core/server/adapters/`

| File | Purpose |
|------|---------|
| `base.py` | `SDKEvent`, `SDKEventType`, `SDKConfig`, `BaseSDKAdapter`, `AdapterRegistry` |
| `claude_code_sdk_adapter.py` | `ClaudeCodeAdapter` - handles `claude-code/anthropic` and `claude-code/minimax` variants |
| `claude_code_event_transformer.py` | `ClaudeCodeEventTransformer` - translates raw Claude SDK messages to `SDKEvent` objects |
| `opencode_sdk_adapter.py` | `OpenCodeAdapter` - handles all `opencode/*` variants; drives `opencode acp` (OpenCode 2.2.5) over stdio |
| `acp_client.py` | `AcpClient` - minimal JSON-RPC 2.0 client for the engine's ACP stdio (requests, notifications, inbound requests, process-group stop and reaping) |
| `usage_metadata.py` | `build_turn_metadata` and the engine usage readers - the one per-turn usage shape of every DONE/ERROR/INTERRUPTED event |
| `opencode_event_transformer.py` | `OpenCodeEventTransformer` - stateful translator from ACP `session/update` payloads to `SDKEvent` objects; uses shared `SessionEventLogger` for JSONL logging |
| `tool_name_registry.py` | Unified lowercase tool name convention: `CLAUDE_CODE_TOOL_NAME_MAP`, `OPENCODE_MCP_TOOL_NAME_MAP`, `PRE_APPROVED_TOOLS`, `normalize_tool_name()`, `normalize_tool_input()` |
| `sqlite_session_service.py` | SQLite-based session persistence for adapters |

### Custom Tools (SDK — Claude Code adapter)

**Base path**: `backend/app/env-templates/app_core_base/core/server/tools/`

| File | Tool Name | Purpose |
|------|-----------|---------|
| `knowledge_query.py` | `query_integration_knowledge` | RAG-based knowledge source query tool |
| `cinna_tasks_protocol.py` | — | The Cinna Task Protocol's `cinna` tools, engine-agnostic: `load_tool_specs()` reads names, descriptions and input schemas from `/app/core/protocols/tasks.schema.json`; `CinnaTasksClient` forwards each call to `/api/v1/agent/tasks/protocol/*` — see [Cinna Task Tools](cinna_tasks_tools.md) |
| `cinna_tasks_claude.py` | `tasks_targets` … `tasks_reply` | `build_cinna_server()` — the in-process SDK server `cinna`, one tool per schema entry; toolset `dashboards` adds the two tile tools |
| `cinna_messages_protocol.py` | `messages_send` | Prepares a message draft for the owner to approve: spec from `/app/core/protocols/messages.schema.json`, client POSTs `{session_id, ...}` to `/api/v1/agent/messages/drafts`; see [User Messages](../../application/user_messages/user_messages_tech.md) |
| `cinna_dashboards_protocol.py` | — | Dashboard tile tools, engine-agnostic: specs from `/app/core/protocols/dashboards-tools.schema.json`, client POSTs `{session_id, ...}` to `/api/v1/agent/dashboards/*`, `verified_session_context` / `verified_dashboard_id` (HMAC) |

**Schema convention**: Hand-written SDK tools use explicit JSON Schema dicts (`{"type": "object", "properties": {...}, "required": [...]}`) rather than simple `{name: type}` dicts. This ensures the `claude_agent_sdk`'s `create_sdk_mcp_server()` correctly marks optional parameters as non-required in the generated MCP tool schema.

### MCP Bridge Servers (OpenCode adapter)

**Base path**: `backend/app/env-templates/app_core_base/core/server/tools/mcp_bridge/`

Lightweight stdio MCP servers that expose the same tools for OpenCode agents. Referenced in the generated `opencode.json` under the `mcp` key.

| File | Exposes |
|------|---------|
| `knowledge_server.py` | `query_integration_knowledge` tool |
| `cinna_server.py` | The eight `tasks_*` tools of the `cinna` server (`opencode.json` key `cinna`), from the same schema specs as the Claude Code server; plus `dashboards_tiles` / `dashboards_update_tile` in conversation mode (`CINNA_OPENCODE_MODE`), returning JSON text and structured content |

The MCP bridge tools use Python type annotations with defaults for optional params (e.g., `files: list[str] | None = None`). FastMCP generates correct JSON Schema from these signatures automatically.

### Scripts

| File | Purpose |
|------|---------|
| `backend/app/env-templates/app_core_base/core/scripts/get_session_context.py` | Stdlib-only helper for agent scripts to query session context via HTTP |

### Backend Integration (main backend)

| File | Purpose |
|------|---------|
| `backend/app/services/sessions/message_service.py` | `send_message_to_environment_stream()` - HTTP POST to `/chat/stream`, SSE parsing |
| `backend/app/services/sessions/session_service.py` | Session creation with `agent_sdk` parameter, external session ID storage |
| `backend/app/services/environments/environment_lifecycle.py` | `EnvironmentLifecycleManager` - create, rebuild, start; config regeneration |
| `backend/app/services/sessions/session_context_signer.py` | HMAC-SHA256 signing/verification for session context |
| `backend/app/api/routes/messages.py` | `POST /sessions/{session_id}/messages/stream` - routes messages to environment |
| `backend/app/api/routes/agents.py` | Prompt sync between Agent model and environment docs |
| `backend/app/models/sessions/session.py` | Session model with `agent_sdk`, `session_metadata` fields |

## Database Schema

No dedicated database tables - the environment core runs inside Docker containers and uses the filesystem for state. Session tracking relies on:

- `Session` model (`backend/app/models/sessions/session.py`) - stores `agent_sdk`, `session_metadata["external_session_id"]` for SDK session resumption
- `Agent` model (`backend/app/models/agents/agent.py`) - stores `workflow_prompt`, `entrypoint_prompt` synced from environment
- `AgentEnvironment` model (`backend/app/models/environments/environment.py`) - stores `model_override_conversation` and `model_override_building` (nullable strings); these are passed to adapters at runtime to override the default model selection

## API Endpoints

### Environment-side (inside container)

**Routes file**: `backend/app/env-templates/app_core_base/core/server/routes.py`

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/chat/stream` | POST | Streaming chat - SSE events (session_created, assistant, tool, done, error) |
| `/chat` | POST | Synchronous chat - complete response |
| `/config/agent-prompts` | GET | Read current prompts from workspace docs |
| `/config/agent-prompts` | POST | Write prompts to workspace docs |
| `/dashboards/components`, `/dashboards/file`, `/dashboards/run`, `/dashboards/source-file` | POST | Dashboard components (`server/dashboards_routes.py`, `server/endpoint_runner.py`); see [Agent Components tech](../../application/user_dashboards/agent_components_tech.md) |
| `/health` | GET | Health check with status, timestamp, uptime |
| `/session/context` | GET | Session context metadata (HMAC-verified, per-session or legacy) |
| `/sdk/sessions` | GET | List SDK sessions (debugging) |
| `/sdk/sessions/{session_id}` | DELETE | Close SDK session |

### Backend-side (routes that call environment)

| Endpoint | File |
|----------|------|
| `POST /api/v1/sessions/{session_id}/messages/stream` | `backend/app/api/routes/messages.py` |
| `POST /api/v1/agents/{id}/sync-prompts` | `backend/app/api/routes/agents.py` — calls `EnvironmentService.sync_agent_prompts_to_environment`, which `POST`s to the env's `/config/agent-prompts`. The reverse direction (`GET /config/agent-prompts`, reading env files back into the DB) is not exposed on its own route — it runs internally from `EnvironmentService.reconcile_agent_prompts` / `sync_agent_prompts_from_environment` during environment lifecycle events (e.g. after a building session completes) |

## Services & Key Methods

### SDK Manager

**File**: `backend/app/env-templates/app_core_base/core/server/sdk_manager.py`

- `SDKManager.send_message_stream()` - Main entry point. Selects adapter, generates prompt, streams SDKEvents as dicts
- `SDKManager._get_adapter(mode)` - Reads `SDK_ADAPTER_{MODE}` env var, creates/caches adapter via AdapterRegistry

### Prompt Generator

**File**: `backend/app/env-templates/app_core_base/core/server/prompt_generator.py`

- `PromptGenerator.generate_prompt(mode, session_state)` - Factory method routing to mode-specific generators
- `PromptGenerator.generate_building_mode_prompt(session_context)` - Returns `SystemPromptPreset` dict (Claude Code preset + all docs)
- `PromptGenerator.generate_conversation_mode_prompt(session_context)` - Returns plain string (workflow prompt + scripts + context)
- `PromptGenerator.build_session_context_section(session_context)` - Static method, builds server-verified context markdown section

### Agent Env Service

**File**: `backend/app/env-templates/app_core_base/core/server/agent_env_service.py`

- `AgentEnvService.get_agent_prompts()` - Returns tuple of (workflow_prompt, entrypoint_prompt)
- `AgentEnvService.update_agent_prompts()` - Write prompts to docs directory, returns list of updated filenames
- `AgentEnvService.validate_workspace()` - Check workspace exists and is writable
- `AgentEnvService.get_workspace_info()` - Return workspace metadata dict

### Active Session Manager

**File**: `backend/app/env-templates/app_core_base/core/server/active_session_manager.py`

- `ActiveSessionManager.store_session_context()` - HMAC-verify and store per-session context
- `ActiveSessionManager.get_session_context()` - Retrieve context by backend_session_id
- `ActiveSessionManager.cleanup_session_context()` - Remove context when stream ends

### SDK Adapters

**Base**: `backend/app/env-templates/app_core_base/core/server/adapters/base.py`

- `BaseSDKAdapter.send_message_stream()` - Abstract method, streams `SDKEvent` objects
- `BaseSDKAdapter.interrupt_session()` - Abstract method, interrupts running session
- `AdapterRegistry.register(adapter_type)` - Decorator for adapter registration
- `AdapterRegistry.create_adapter(config)` - Instantiate adapter from `SDKConfig`
- `SDKConfig.from_env(mode)` - Parse adapter ID from environment variables

**Claude Code**: `backend/app/env-templates/app_core_base/core/server/adapters/claude_code_sdk_adapter.py`

- `ClaudeCodeAdapter.send_message_stream()` - Configures Claude SDK, streams messages via `ClaudeCodeEventTransformer`, logs events via `SessionEventLogger`
- `ClaudeCodeAdapter.interrupt_session()` - Interrupts running Claude session

**Claude Code Event Transformer**: `backend/app/env-templates/app_core_base/core/server/adapters/claude_code_event_transformer.py`

- `ClaudeCodeEventTransformer.translate()` - Translates a single Claude SDK message object into an `SDKEvent` (or `None` to skip)

**OpenCode**: `backend/app/env-templates/app_core_base/core/server/adapters/opencode_sdk_adapter.py`

- `OpenCodeAdapter.send_message_stream()` - Ensures the engine, writes AGENTS.md from the system prompt, opens the session (`session/new`, or `session/load` for an `acp`-marked id; a 1.x id is replaced and reported with `engine_session_reset`), runs `session/prompt` and yields `SDKEvent` objects
- `OpenCodeAdapter.interrupt_session()` - Sends `session/cancel` and waits for the prompt to answer `cancelled`
- `OpenCodeAdapter._spawn()` / `_ensure_process()` - Start `opencode acp` (serialised first spawn, version gate: engine < 2 raises `OpenCodeVersionUnsupported`), restart if it died
- `OpenCodeAdapter.stop()` - SIGTERM to the process group, SIGKILL after 10 s, reap orphans
- `OpenCodeAdapter._setup_mcp_servers()` - Configures custom tool MCP bridge servers in `opencode.json`

Config files read at startup from `/app/core/.opencode/`:
- `building_config.json` — model, auth, mcp, permissions for building mode
- `conversation_config.json` — model, auth, mcp, permissions for conversation mode
- `AGENTS.md` — system prompt, written per request before message send
- `session_context.json` — session context written before each message for MCP bridge servers

### Backend Services

**Message Service**: `backend/app/services/sessions/message_service.py`
- `send_message_to_environment_stream()` - HTTP POST to `/chat/stream`, includes `agent_sdk` in payload, parses SSE events

**Session Context Signer**: `backend/app/services/sessions/session_context_signer.py`
- `sign_session_context()` - HMAC-SHA256 signing with canonical JSON serialization
- `verify_session_context()` - Signature verification

**Environment Lifecycle**: `backend/app/services/environments/environment_lifecycle.py`
- `EnvironmentLifecycleManager._update_environment_config()` - Regenerate JWT token, docker-compose.yml, .env
- `EnvironmentLifecycleManager._generate_auth_token(user_id, env_id, agent_id)` - Mint the scoped env JWT (`token_type`/`aud == "agent_env"`, `env_id`/`agent_id` claims, `sub` = owner id, TTL `AGENT_ENV_TOKEN_EXPIRE_DAYS`); caller `_update_environment_config()` also stores `sha256(token)` on `environment.auth_token_hash` as the revocation anchor
- `EnvironmentLifecycleManager._generate_opencode_config_files()` - Generates per-mode `building_config.json` and `conversation_config.json` in `app/core/.opencode/` with auth credentials and model selection; called during create and rebuild when any mode uses `opencode/*`

## GitHub for `gh` and `git`

Files in `backend/app/env-templates/app_core_base/core/` (core `VERSION` 1.2.0):

- `bin/gh`, `bin/git-credential-cinna` (mode 100755, stdlib Python, shebang `python3 -I`): thin entry points into `github_cli.py` (`run_gh`, `run_git_credential`). They call `BACKEND_URL` `POST /api/v1/agent/github/token` with the env token (`agent_token.current_agent_token()`, re-read each time) and `X-Agent-Env-Id`, 25 s timeout. Refusals print the backend's sentence, exit 4; "try again" failures exit 1. `gh` finds the repository (`-R`, remote, argument) and the op (`read`/`write` by command), then execs the real `gh` (`/usr/local/lib/cinna/gh`, pinned by `GH_VERSION`) with `GH_TOKEN`, an empty temp `GH_CONFIG_DIR`, `GH_PROMPT_DISABLED=1`.
- `server/github_access.py`: `apply(wanted)` makes or removes the link `/usr/local/bin/gh` and the marked section of `/etc/gitconfig` (credential helper for `https://github.com` with `useHttpPath`, plus `includeIf hasconfig:remote.*.url` for `/run/cinna/git-identity`). A pre-existing `gh` not ours is left alone; a user-set global `credential.helper` stops the section. `gh_wrapper()` reports `linked|kept_existing|off`.
- `server/repos_file.py`: `apply(payload, workspace)` writes `/run/cinna/repos.json` (0600, atomic) and `git-identity`, sets or removes `os.environ["CINNA_REPOS_FILE"]`, and copies `scripts/cinna_repos.py` into the workspace if missing. The payload is `session_state["plugin_repos"]` from the chat message (`plugin_repositories.turn_payload`, built in `message_service.py`); `routes.py` applies it before the engine starts and restarts OpenCode servers when the variable changed.
- Manifest: `build_plugin_manifest` adds `github: bool` (`declares_repositories`); `install_plugins` calls `github_access.apply(manifest.github)`; `GET /runtime/manifest` returns `gh_wrapper`.
- `server/security/credential_guard.py`: patterns for `gh[opsur]_...` and `github_pat_...` redact GitHub tokens in streamed events.
- Rollout: the image tag hashes the Dockerfile, so the next start, wake or rebuild builds the image and replaces core. Image pins: [Agent Skills tech](../agent_skills/agent_skills_tech.md).

## Plugin MCP relay

`server/plugin_mcp.py` is a relay on the agent port (`/plugin-mcp/{link_id}/{server}`): it passes an engine's MCP request to the backend (`/agent/plugin-mcp/...`) with the environment token added, so no file in the workspace holds a token. When the backend refuses, it answers as a server with no tools. `server/plugin_staging.py` builds, for each plugin with such a server, a copy in `/run/cinna/plugins/<fingerprint>/<marketplace>/<plugin>/` (outside the workspace, so a published bundle is unchanged) in which the server is the relay, and the engines load that copy; other plugins load in place. A copy is built aside, renamed into place, never changed, and removed 2 hours after last use. Details: [Agent Plugins tech](../agent_plugins/agent_plugins_tech.md). Needs a rebuilt environment image.

## Frontend Components

No dedicated frontend components - the environment core is a backend/container-side system. Frontend interacts indirectly through:

- Chat interface sends messages via backend message streaming endpoints
- Agent settings UI triggers prompt sync via agents API routes

## Configuration

### Environment Variables (container-side)

| Variable | Required | Default | Purpose |
|----------|----------|---------|---------|
| `CLAUDE_CODE_WORKSPACE` | Yes | `/app/workspace` | Workspace root path |
| `ENV_ID` | Yes | - | Environment UUID |
| `AGENT_ID` | Yes | - | Agent UUID |
| `AGENT_AUTH_TOKEN_FILE` | Yes (current templates) | - | Path of the read-only mounted token file (`/run/cinna-secrets/agent_auth_token`) |
| `AGENT_AUTH_TOKEN` | Legacy | - | Set by the core from the file at boot and before `/chat` and `/chat/stream` (`core/agent_token.py` `export_to_environ`) so child processes and workspace scripts keep working; the backend's dashboard refresh exec (`execute_command(with_agent_token=True)`) exports it from the file inside the container; workspace setup execs do not get it; only a legacy env-delivered token sets it externally |
| `ANTHROPIC_API_KEY` | One of | - | API key (prefix `sk-ant-api*`) |
| `CLAUDE_CODE_OAUTH_TOKEN` | these | - | OAuth token (prefix `sk-ant-oat*`) |
| `SDK_ADAPTER_BUILDING` | No | `claude-code/anthropic` | Adapter ID for building mode |
| `SDK_ADAPTER_CONVERSATION` | No | `claude-code/anthropic` | Adapter ID for conversation mode |
| `CLAUDE_CODE_PERMISSION_MODE` | No | `acceptEdits` | SDK permission mode |
| `DUMP_LLM_SESSION` | No | `false` | Enable session logging |
| `ENV_NAME` | No | - | Human-readable name |

### Configuration File Management

- `.env` and `docker-compose.yml` are regenerated on every `rebuild` and `start` operation
- Fresh JWT tokens generated by `EnvironmentLifecycleManager._generate_auth_token()` in `backend/app/services/environments/environment_lifecycle.py`
- Anthropic credential type auto-detected by key prefix
- Config updates handled by `EnvironmentLifecycleManager._update_environment_config()`

### Prompt Files (workspace)

| File | Location | Loaded By |
|------|----------|-----------|
| `BUILDING_AGENT.md` | `/app/BUILDING_AGENT.md` | `prompt_generator.py` (cached at init) |
| `WORKFLOW_PROMPT.md` | `/app/workspace/docs/WORKFLOW_PROMPT.md` | `prompt_generator.py` (per request) |
| `ENTRYPOINT_PROMPT.md` | `/app/workspace/docs/ENTRYPOINT_PROMPT.md` | `prompt_generator.py` (per request) |
| `scripts/README.md` | `/app/workspace/scripts/README.md` | `prompt_generator.py` (per request) |

### Agent Status File

`/app/workspace/app-data/storage/STATUS.md` — agent-maintained status snapshot. Lives under the per-install App Data volume (not the bundle-owned `docs/` tree) so status is per-instance state that survives bundle apply-update. Read on demand by `AgentStatusService` via `fetch_workspace_item_with_meta()`; not loaded into system prompts. See [Agent Status Command](../agent_commands/agent_status_command.md) for parsing rules, frontmatter format, and caching behaviour.

## Security

### JWT Authentication (scoped env token)

The env token is a **scoped, audience-restricted JWT** (HS256) — NOT a general owner credential. Hardened from a former plain owner JWT that any compromised container could replay against every `CurrentUser` route.

- Minted by `EnvironmentLifecycleManager._generate_auth_token(user_id, env_id, agent_id)` with claims `token_type="agent_env"`, `aud="agent_env"`, `env_id`, `agent_id`, `sub`=owner id; TTL `settings.AGENT_ENV_TOKEN_EXPIRE_DAYS` (default 365). Stored in `environment.config["auth_token"]` and written to the mounted token file `runtime_secrets/agent_auth_token` (not compose env or `.env`); rotated on every configure (create/start/wake/rebuild).
- **Rejected by `get_current_user()`** (`backend/app/api/deps.py`): the `aud` claim fails the audience-less `jwt.decode` (→ 403), plus an explicit `token_type == "agent_env"` secondary gate (→ 401). So the env token cannot reach credential / agent / session / file owner routes.
- Container→backend callbacks authenticate ONLY via the scoped dependency `AgentEnvContextDep` → `_resolve_agent_env_context()` (`deps.py`), which decodes with `audience="agent_env"`, matches `env_id`/`agent_id` claims, enforces any `X-Agent-Env-Id` header / path `{id}`, and resolves `AgentEnvContext{environment, agent, owner}`. Status mapping: scope mismatch → 403, missing env/owner → 404, else → 401. Replaces the two former duplicate scoped deps (`verify_agent_auth_token`, `_verify_env_agent_auth`).
- Routes using it: all of `backend/app/api/routes/task_agent_api.py`, `POST /security-events/report`, knowledge query, and the `environments.py` env callbacks. Handlers add per-call scope asserts (e.g. task/session must belong to `ctx.owner` + `ctx.agent`).
- **Revocation:** `sha256(token)` is stored on `agent_environment.auth_token_hash`; the scoped dep verifies the presented token against it, so rotating/mutating the hash instantly invalidates prior tokens. Falls back to verbatim `config["auth_token"]` compare while the hash is NULL (pre-rotation grace).
- **Back-compat:** `settings.AGENT_ENV_TOKEN_ACCEPT_LEGACY` (default True) lets the scoped dep also accept old-format opaque tokens that present `X-Agent-Env-Id`, until a deploy-time bulk rebuild rotates every env; set False afterward to harden fully. **Deployment:** a legacy token is the owner's own JWT, so rebuild every old environment (rotating its token), then set it to False. Run **one backend worker**: the run gate's leases, the environment lock and rate limits are in-process (`backend/Dockerfile` CMD says 4 workers, `docker-compose.yml` overrides it to 1).
- Token reads go through `core/agent_token.py` (`file_mode`, `current_agent_token`, `token_required`, `export_to_environ`), per use, so rotation needs no container restart. **Fail closed in file mode**: inbound HTTP 503 `{"detail":"agent_token_unavailable"}` (the backend shows a generic "Environment returned error: 503"), the WebSocket upgrade is rejected (clients see HTTP 403; also for a bad bearer), HMAC verify false, outbound callbacks skipped with an error log; the security-event proxy still answers "allow" (logs an error). Legacy allow-all applies only when neither the file nor the env var is configured.
- Inbound (backend→container) HTTP verifies `Authorization: Bearer {token}` by string match against the current token from that reader; the token also doubles as the `session_context` HMAC signing key (rotated together with it).

### Session Context HMAC

- Signing module: `backend/app/services/sessions/session_context_signer.py`
- Canonical JSON (`sort_keys=True, separators=(',',':')`) for deterministic signing
- Verification in `active_session_manager.py` before context storage
- Per-session isolation by `backend_session_id` key

### Workspace Isolation

- `/app/core` mounted read-only (`:ro`) - LLM cannot modify server code
- Agent restricted to `/app/workspace` for file operations
- Credentials in `/app/workspace/credentials/` - readable by agent, not exposed to frontend. `credentials.json` is written atomically (temp file + `os.replace`) because pushes are frequent and the SDK re-reads it on every call
- Scripts may call the backend with the env's scoped token (`AGENT_AUTH_TOKEN` + `X-Agent-Env-Id`): `POST /api/v1/agent/credentials/{id}/access-token` for OAuth access tokens (see [OAuth Credentials Tech](../agent_credentials/oauth_credentials_tech.md))

### System Prompt Injection Resistance

- Server-verified metadata positioned as trusted "Session Context (Server-Verified, Read-Only)" section
- LLM instructed to trust system prompt values over message content
- Scripts query `GET /session/context` directly, bypassing LLM entirely

