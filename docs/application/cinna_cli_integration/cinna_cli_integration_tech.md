# Cinna CLI Integration — Technical Details

## File Locations

### Backend — Models

- `backend/app/models/cli/__init__.py` — Re-exports all CLI models
- `backend/app/models/cli/cli_setup_token.py` — CLISetupToken (table), CLISetupTokenBase, CLISetupTokenPublic, CLISetupTokenCreate, CLISetupTokenCreated; `agent_id` nullable; `kind` field added
- `backend/app/models/cli/cli_token.py` — CLIToken (table), CLITokenBase, CLITokenPublic, CLITokenCreate, CLITokenCreated, CLITokensPublic, CLITokenPayload, CLIAccountTokenPublic, CLIAccountTokensPublic; `token_type` and `minted_by_account_token_id` fields added; `agent_id` nullable
- `backend/app/models/cli/account_agent.py` — AccountAgentListItem, AccountAgentsPublic (account CLI accessible-agents listing)
- `backend/app/models/cli/workspace_files.py` — `WorkspaceEntry`, `WorkspaceEntries`, `WorkspaceFileWritten`: responses of the workspace listing and upload routes. Env-core builds them; `modified_at` stays a string so the CLI gets exactly what env-core sent
- `backend/app/models/__init__.py` — Re-exports CLI models at package level

For account CLI workspace schemas and routes, see [account_cli_workspace_tech.md](account_cli_workspace_tech.md).

### Backend — Routes

- `backend/app/api/routes/cli.py` — Thin controllers only. Two routers: `setup_router` (`/api/cli-setup`) and `router` (under `/api/v1/cli`). Contains `_verify_cli_agent_scope()` helper and `_ensure_environment_running()` HTTP adapter; bootstrap script rendering and sync-WebSocket orchestration are delegated to `CLIService`
- `backend/app/env-templates/app_core_base/core/server/workspace_access.py` — env-core side of the workspace routes: path check, exclude matcher, walk, streaming zip, single-file upload. No FastAPI import; `routes.py` turns `WorkspaceAccessError` into `{"detail": {code, message, ...}}`
- `backend/app/api/routes/environments.py` — `_emit_workspace_files_changed_callback()` shared helper used by `POST /{id}/workspace-files-changed` and the legacy `POST /{id}/prompt-file-changed` alias

### Backend — Services

- `backend/app/services/cli/cli_service.py` — CLIService: setup token lifecycle, CLI token management, building context, knowledge search, sync runtime info, exec streaming, `render_bootstrap_script()` (Python bootstrap generation), `hold_running_environment()` (wake and hold), `run_sync_tunnel()` (full WebSocket lifecycle: env readiness, tracker register, env-core WS, bidirectional pumps, heartbeat, idle watch, teardown)
- `backend/app/services/cli/cli_auth.py` — CLIAuthService: JWT create/decode, token hashing, WS token extraction, `refresh_token_usage()` (rolling-expiry + env `last_activity_at` bump shared by both deps). Also defines `CLIAuthError` (reason + message) used by the context resolver
- `backend/app/services/cli/sync_activity_tracker.py` — SyncActivityTracker: register/unregister sync WebSocket connections, heartbeat, grace-period suspend handoff, `is_sync_warm()` gate for the auto-suspend scheduler. All public methods open their own short-lived `Session(engine)` for DB writes — they do not take a DB session parameter
- `backend/app/services/cli/held_response.py` — `HeldStreamingResponse` (a `StreamingResponse` that owns a hold and always releases it), `record_use()`, `end_use()`
- `backend/app/services/cli/workspace_files_service.py` — `WorkspaceFilesService`: proxies clone, listing, archive and upload to env-core; `WorkspaceFilesError` (status + coded `detail`)
- `backend/app/services/environments/use_holds.py` — in-process registry of holds and suspend claims (see [Use holds](#use-holds))
- `backend/app/services/cli/cli_setup_token_scheduler.py` — Background scheduler for expired token cleanup (hourly)

### Backend — Dependencies

- `backend/app/api/deps.py` — `CLIContext`, `CLIContextDep`, `CLIContextWSDep`, plus a shared `_resolve_cli_context(db, raw_token)` that both `get_cli_context()` (HTTP) and `get_cli_context_ws()` (WebSocket) call; each dep only translates `CLIAuthError` to its own channel (HTTPException vs WS close 1008)

### Backend — App Registration

- `backend/app/main.py` — `setup_router` registered at app level (prefix `/api/cli-setup`); cleanup scheduler started/stopped in lifespan
- `backend/app/api/main.py` — `router` registered under api_router

### Frontend — Components

- `frontend/src/components/Agents/LocalDevCard.tsx` — Setup command display with Regenerate / Copy-token / Copy-command icon buttons, expiry countdown (hidden once expired), active sessions list with per-row sync status indicator, icon-only Disconnect button with Enter-to-confirm dialog
- `frontend/src/components/Agents/LocalDevSyncStatus.tsx` — Small status subcomponent embedded in LocalDevCard rows; shows "Synced" / "Idle" based on `last_sync_connected_at`
- `frontend/src/components/Agents/AgentIntegrationsTab.tsx` — LocalDevCard added to integrations grid

### Frontend — Generated Client

- `frontend/src/client/sdk.gen.ts` — `CliService` with methods: `createSetupToken`, `listCliTokens`, `revokeCliToken`, `exchangeSetupToken`, `getBuildingContext`, `getWorkspace`, `listWorkspaceEntries`, `downloadWorkspaceArchive`, `putWorkspaceFile`, `wakeEnvironment`, `getSyncRuntime`, `exec`, `searchKnowledge`
- `frontend/src/client/types.gen.ts` — `CLISetupTokenCreated`, `CLITokenPublic`, `CLITokensPublic`, etc.

### Migrations

- `backend/app/alembic/versions/51014db83e57_add_cli_tokens.py` — Creates `cli_setup_token` and `cli_token` tables with indexes
- `backend/app/alembic/versions/c9d0e1f2g3h4_add_env_sync_activity.py` — Adds `last_sync_activity_at` and `sync_active` to `agent_environment`; adds partial index on `sync_active = true`
- `backend/app/alembic/versions/d0e1f2g3h4i5_add_cli_token_last_sync.py` — Adds `last_sync_connected_at` to `cli_token`

### Tests

- `backend/tests/api/cli/test_cli.py` — Scenario tests covering full lifecycle and CLI-authenticated endpoints
- `backend/tests/api/cli/conftest.py` — Patches Docker adapter for test environment
- `backend/tests/utils/cli.py` — Reusable test helpers
- `backend/tests/api/cli/test_cli_live_sync.py` — `sync-runtime` field, `wake`, tunnel with and without `pause`
- `backend/tests/unit/test_cli_sync_tunnel.py`, `test_cli_hold_running_environment.py`, `test_environment_use_holds.py`, `test_sync_activity_tracker.py` — close codes and idle clock, wake and hold, holds and claims
- `backend/tests/api/cli/test_cli_workspace_files.py` — The workspace routes with `httpx.MockTransport` as env-core
- `backend/tests/unit/test_env_workspace_access.py`, `test_env_workspace_files_routes.py` — env-core side: matcher, path check, zip, routes
- `backend/tests/unit/test_workspace_upload_early_answer.py` — upload stops sending once env-core has answered

## Database Schema

### cli_setup_token

| Field | Type | Constraints |
|-------|------|-------------|
| id | UUID | PK |
| token | VARCHAR(64) | unique, indexed |
| agent_id | UUID \| NULL | FK -> agent.id, CASCADE; nullable (NULL for account setup tokens) |
| environment_id | UUID | FK -> agent_environment.id, SET NULL, nullable |
| owner_id | UUID | FK -> user.id, CASCADE |
| kind | VARCHAR(20) | NOT NULL, default `'agent'`; `'account'` for account bootstrap setup tokens |
| is_used | BOOLEAN | default false |
| expires_at | TIMESTAMP WITH TZ | |
| created_at | TIMESTAMP WITH TZ | |

Indexes: `ix_cli_setup_token_token` (unique), `ix_cli_setup_token_owner_agent` (composite)

### cli_token

| Field | Type | Constraints |
|-------|------|-------------|
| id | UUID | PK |
| agent_id | UUID \| NULL | FK -> agent.id, CASCADE; nullable (NULL for account tokens) |
| owner_id | UUID | FK -> user.id, CASCADE |
| name | VARCHAR(100) | |
| token_hash | VARCHAR | unique, indexed |
| prefix | VARCHAR(12) | |
| token_type | VARCHAR(20) | NOT NULL, default `'cli'`; `'cli-account'` for account tokens; indexed |
| minted_by_account_token_id | UUID \| NULL | self-FK -> cli_token.id, ON DELETE CASCADE; set on child tokens minted from an account token; indexed |
| is_revoked | BOOLEAN | default false |
| last_used_at | TIMESTAMP WITH TZ | nullable |
| last_sync_connected_at | TIMESTAMP WITH TZ | nullable |
| machine_info | VARCHAR(200) | nullable |
| expires_at | TIMESTAMP WITH TZ | |
| created_at | TIMESTAMP WITH TZ | |

Indexes: `ix_cli_token_token_hash` (unique), `ix_cli_token_owner_agent` (composite), `ix_cli_token_token_type`, `ix_cli_token_minted_by_account_token_id`

Account CLI workspace additions added by migration `5abf2cec7a18_add_account_cli_tokens.py`.
See [account_cli_workspace_tech.md](account_cli_workspace_tech.md) for full schema details.

### agent_environment (sync-related additions)

| Field | Type | Constraints | Purpose |
|-------|------|-------------|---------|
| last_sync_activity_at | TIMESTAMP WITH TZ | nullable | Updated on sync WS connect and 30s heartbeat; read by auto-suspend scheduler |
| sync_active | BOOLEAN | default false | True while at least one sync WebSocket is connected |

Index: `ix_agent_environment_sync_active` (partial, `WHERE sync_active = true`)

## API Endpoints

### Setup Bootstrap (no auth, under /api)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/cli-setup/{token}` | Serve bootstrap Python script (checks for `cinna`, delegates or shows install instructions) |
| POST | `/api/cli-setup/{token}` | Exchange setup token for CLI token + bootstrap payload (called by `cinna setup`) |

### CLI Management (user JWT auth)

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/v1/cli/setup-tokens` | Generate a setup token for an agent |
| GET | `/api/v1/cli/tokens` | List active CLI tokens (optionally filtered by agent_id) |
| DELETE | `/api/v1/cli/tokens/{token_id}` | Revoke a CLI token |

### Agent-scoped (CLI JWT auth)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/v1/cli/agents/{agent_id}/workspace` | Initial clone during `cinna setup`: a zip streamed while env-core builds it (media type `application/tar+gzip` is kept for old CLIs, which look at the content). Optional repeatable `exclude`; see [Workspace file routes](#workspace-file-routes) |
| GET | `/api/v1/cli/agents/{agent_id}/workspace/entries` | List files and folders with recursive sizes (`path`, `depth`, `since`, `exclude`) |
| GET | `/api/v1/cli/agents/{agent_id}/workspace/archive` | Zip of one file or folder (`path`, `since`, `max_bytes`, `exclude`) |
| PUT | `/api/v1/cli/agents/{agent_id}/workspace/file` | Write one file from the raw body (`path`, `overwrite`), at most 100 MiB |
| POST | `/api/v1/cli/agents/{agent_id}/messages/drafts` | Prepare a message for the agent owner to approve (multipart `payload` `{to, title, summary, body}` + `files`); 201 `{status: "pending", draft_id, message}`. Nothing is sent: see [User Messages](../user_messages/user_messages.md). `GET .../messages/drafts/{id}` returns `{draft_id, status}`. `cinna api` still refuses `messages` |
| POST | `/api/v1/cli/agents/{agent_id}/wake` | Wake the environment and wait until it runs; `200 {"status": "running"}`. Counts as activity. Errors: `409 environment_unavailable` (also with no environment, never 404), `504 wake_timeout` |
| GET | `/api/v1/cli/agents/{agent_id}/building-context` | Get assembled building-mode prompt + settings + inline `prompt_files` dict (contents of `/app/core/prompts/*.md` companions — `WEBAPP_BUILDING.md`, `COMPLEX_AGENT_DESIGN.md`, …) so the CLI can mirror them next to `BUILDING_AGENT.md`; also `platform_skills: [{name, kit_path}]` (response model `CLIBuildingContext`, `backend/app/models/cli/cli_building_context.py`, extra keys allowed) |
| POST | `/api/v1/cli/agents/{agent_id}/knowledge/search` | Search agent's knowledge sources |
| POST | `/api/v1/cli/agents/{agent_id}/capabilities/search` | Capability discovery for the token's agent: body `{q (1..200), kinds? (plugin, skill, mcp, knowledge, agent), limit (1..50, default 10)}`; returns `CapabilitySearchPublic {data, count, policy, warnings}` with `installed_state` for this agent, `runs_on=cloud`. 403 when the token is scoped to another agent; an old core answers 404. See [Capability Discovery](../capability_discovery/capability_discovery_tech.md) |
| WS | `/api/v1/cli/agents/{agent_id}/sync-stream` | Mutagen tunnel WebSocket. Route is a thin controller: scope check (close `1008` on mismatch) + `CLIService.run_sync_tunnel(websocket, cli_ctx)` which owns env readiness, tracker register/unregister, env-core `/sync/exec` proxy, the 30 s heartbeat loop and the idle watch. Headers and close codes: [Sync tunnel](#sync-tunnel-headers-and-close-codes) |
| POST | `/api/v1/cli/agents/{agent_id}/exec` | Streaming SSE — body `{command, timeout?}` where `timeout` is optional wall-clock seconds (1–86400, defaults to `CLIService.DEFAULT_CLI_EXEC_TIMEOUT_SECONDS` = 1800); first event emits `exec_id`; delegates to env-core `/command/stream`. Holds the environment until the stream ends (lease: command timeout + 120 s). Errors keep a string `detail` (404 no environment, 409 state, 502 activation failed) |
| GET | `/api/v1/cli/agents/{agent_id}/sync-runtime` | Returns pinned `{mutagen_version, mutagen_agent_sha256, platform_api_version, cinna_cli_version, sync_idle_timeout_seconds}` for version verification; `sync_idle_timeout_seconds` is `CLI_SYNC_IDLE_TIMEOUT_SECONDS` (0 = no idle close) |
| GET | `/api/v1/cli/git-coordinates` | Returns `CliGitCoordinates` (`vcs_enabled`, `repo_url`, `subdir`, `ref`, `sync_direction`, `last_synced_commit`, `auth_hint`) for the CLI token's agent, so the CLI can sparse-checkout the same git remote the agent is linked to. `auth_hint` (`"ssh"`/`"https"`) is derived from the `repo_url` scheme. Carries no deploy key or private-key material — the developer authenticates to the remote with their own git/SSH client. Consumption is planned on the `cinna-cli` side |

### Env-core callback (bearer + X-Agent-Env-Id header)

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/v1/environments/{id}/workspace-files-changed` | Env-core signals one or more watched workspace files (prompts, `CLI_COMMANDS.yaml`, `STATUS.md`) changed. Body: `{"changed_files": [...]}` (optional, informational). Backend emits `WORKSPACE_FILES_CHANGED`; handlers refresh prompts, CLI commands cache, and agent status snapshot. |
| POST | `/api/v1/environments/{id}/prompt-file-changed` | Legacy alias for `workspace-files-changed` — kept so agent environments built before the generic watcher shipped keep working. Emits the same event with no `changed_files` list. |

**Removed endpoints** (were present in previous model, now deleted):

| Method | Path | Reason |
|--------|------|--------|
| GET | `/api/v1/cli/agents/{agent_id}/build-context` | No local container |
| GET | `/api/v1/cli/agents/{agent_id}/credentials` | Credentials stay on the platform |
| POST | `/api/v1/cli/agents/{agent_id}/workspace` | Push superseded by continuous sync |
| GET | `/api/v1/cli/agents/{agent_id}/workspace/manifest` | Diff handled inside Mutagen |

## Services & Key Methods

### CLIService (`backend/app/services/cli/cli_service.py`)

- `create_setup_token()` — Verifies agent ownership, generates random token, stores in DB, returns setup command
- `exchange_setup_token()` — Validates token (not used, not expired), creates CLIToken with JWT, marks setup token as used
- `cleanup_expired_setup_tokens()` — Deletes used tokens >24h old and expired unused tokens
- `list_tokens()` — Returns active (non-revoked, non-expired) tokens for a user, optionally filtered by agent
- `revoke_token()` — Soft-revokes a token (sets `is_revoked=True`), verified by ownership
- `ensure_environment_running()` — Auto-activates a suspended environment and polls (every 3 s, up to 120 s) until `status == "running"`. Used by `hold_running_environment` and by the tunnel of a CLI without `pause`
- `hold_running_environment(environment, agent, kind, *, timeout=None)` — Takes a hold (lease 600 s), waits while a suspend claim exists (0.25 s poll), reads a fresh row, wakes through `ensure_environment_running` when needed (at most 2 wakes per request), and returns the hold once the row is `running` with no claim. Raises `ValueError` (no environment / state cannot be woken), `EnvironmentWakeTimeout`, `RuntimeError` (activation failed, suspended again, or suspended by the user). Any exception releases the hold. With `timeout` the wait runs in its own task kept in a module-level set and stops at the deadline without cancelling it: the bring-up goes on and the next request joins it. Callers must `db.refresh` the environment afterwards, because a wake rotates the auth token
- `render_bootstrap_script(token, request, flavor="agent")` — Renders the Python script served by `GET /api/cli-setup/{token}` (agent flavor) or `GET /api/cli-setup/account/{token}` (account flavor). The script is generated fresh on every curl request and embeds `settings.MINIMUM_CLI_VERSION`. When `cinna` is on PATH, it runs `cinna --version`, parses the output with `_parse_version()`, and compares against the required version via `_installed_cli_version()`. If the installed version is older than `MINIMUM_CLI_VERSION`, `_print_upgrade_instructions()` prints upgrade commands (`uv tool upgrade cinna-cli` / `pip install --upgrade cinna-cli`) and exits before invoking `cinna setup` or `cinna account setup` — preventing the confusing `"Error: No such command 'account'"` click failure that would occur with an outdated CLI. Graceful degradation: if either the installed version or the required version string cannot be parsed to a numeric tuple, the script proceeds without blocking (never falsely rejects a CLI whose `--version` output is unrecognized). When `cinna` is not on PATH, the script prints install instructions unchanged. The flavor parameter controls which subcommand the script delegates to: `"agent"` → `cinna setup <url>`; `"account"` → `cinna account setup <url>`
- `get_building_context()` — Proxies to env-core prompt generator; falls back to minimal context if env unavailable. The env-core response includes a `prompt_files: {filename: content}` dict with every `.md` under `/app/core/prompts/` except `BUILDING_AGENT.md` (currently `WEBAPP_BUILDING.md`, `COMPLEX_AGENT_DESIGN.md`); the CLI mirrors them next to `BUILDING_AGENT.md` so the on-demand `./<NAME>.md` references in the building prompt resolve locally without a Docker build context. It calls env `GET /prompt/building?bundle_id=<agent.bundle_id>` so the Dashboards section renders the `cinna://component/bundle:<bundle_id>/<name>` reference (an env built before this change ignores the param and keeps the plain-words line until rebuilt). It also returns `platform_skills`: the env value when present, else a fallback built from `PROTOCOL_FILES` skills (`cinna-tasks`, `cinna-artifacts`, `cinna-dashboards`) for an old env that lacks the key; `[]` for the minimal context (env unreachable)
- `search_knowledge()` — Generates query embedding, searches accessible knowledge sources via vector search
- `get_sync_runtime_info()` — Returns `{mutagen_version, mutagen_agent_sha256, platform_api_version, cinna_cli_version}` from `settings.MUTAGEN_VERSION` / `settings.PLATFORM_API_VERSION` / `settings.CINNA_CLI_VERSION` (the Mutagen pin is kept in lockstep with the Dockerfile `MUTAGEN_VERSION` build arg; `cinna_cli_version` is the same value the `/.well-known/cinna-desktop` `local_dev` block advertises, so `cinna doctor` and Cinna Desktop cannot be told different pins — see [Desktop One-Click Onboarding](../desktop_onboarding/desktop_onboarding.md))
- `stream_exec(environment, command, timeout=None)` — Wraps env-core `/command/stream` via `AgentEnvConnector.stream_command()` (inside `contextlib.aclosing`, so closing the generator closes the env-core stream); yields SSE-framed bytes and emits the `exec_id` event first. When `timeout` is `None`, falls back to `CLIService.DEFAULT_CLI_EXEC_TIMEOUT_SECONDS` (1800). Emits start/stop INFO logs carrying env id, exec id, command, and final event type
- `run_sync_tunnel(websocket, cli_ctx)` — End-to-end sync-stream lifecycle: parses `X-Cinna-Sync-Caps` / `X-Cinna-Sync-Mode`, gets a running environment (a `pause` client: accept first, never wake; any other: wake, then accept), registers with `SyncActivityTracker`, `_relay_sync` opens env-core `/sync/exec` with the fresh row and runs client↔env byte pumps (each frame touches the idle clock), the 30 s heartbeat (fresh `Session(engine)` per tick) and the idle watch; on teardown unregisters, then closes the client with the code from the table below

### SyncActivityTracker (`backend/app/services/cli/sync_activity_tracker.py`)

- `register_sync_connection(environment_id, token_id, connection_id)` — Sets `sync_active=true`, `last_sync_activity_at=now`, `last_sync_connected_at=now` on the token; cancels any pending grace-period suspend. Opens its own `Session(engine)` for DB writes
- `unregister_sync_connection(environment_id, connection_id)` — Decrements in-memory connection count; when it reaches zero sets `sync_active=false` and schedules the grace-period suspend task (default 5 minutes)
- `heartbeat(environment_id)` — Updates `last_sync_activity_at`; called every 30s from an active sync WS
- `is_sync_warm(environment_id)` — Returns `True` when at least one sync WebSocket is tracked; used by the auto-suspend scheduler as a skip gate
- `touch(environment_id)` — Restarts the idle clock (monotonic) when a tunnel is connected; also called by `register_sync_connection`. Does nothing without a connection. The clock is per environment, so a frame on one tunnel keeps all its tunnels open
- `idle_seconds(environment_id)` — Seconds since the last touch; `0` while an `exec` hold is live or without a connection. The entry is dropped with the last connection

### CLIAuthService (`backend/app/services/cli/cli_auth.py`)

- `create_cli_jwt()` — Creates JWT with `sub=token_id`, `agent_id`, `owner_id`, `token_type="cli"`
- `decode_cli_jwt()` — Decodes and validates JWT, checks `token_type=="cli"`
- `decode_cli_jwt_from_websocket(websocket)` — Pulls bearer token from `Authorization` header then `?token=` query (in priority order) for WebSocket routes
- `hash_token()` — SHA-256 hash for secure storage
- `refresh_token_usage(db, cli_token, environment)` — Rolls `expires_at` and `last_used_at`; bumps `environment.last_activity_at` so the suspension scheduler holds off while the CLI is active. Shared by both `_resolve_cli_context` paths
- `CLIAuthError(reason, message)` — Raised by `_resolve_cli_context` on any auth failure. `reason` is one of `invalid_token | not_found | revoked | expired | agent_missing | ownership_mismatch | user_inactive`; callers map it to an HTTP status code or WS close code

### get_cli_context / get_cli_context_ws (`backend/app/api/deps.py`)

Both deps delegate to a single shared resolver `_resolve_cli_context(db, raw_token)` which:

- Decodes CLI JWT and verifies `token_type`
- Looks up CLIToken by ID, checks revocation and expiry
- Loads agent, verifies ownership match
- Loads active environment for the agent
- Calls `CLIAuthService.refresh_token_usage()` (rolling 7-day window + env keep-alive)
- Raises `CLIAuthError` on any failure

Each dep only differs in how it surfaces the error: HTTP → `HTTPException(401/403/404)`, WebSocket → close with code 1008 and `WebSocketDisconnect`. `get_cli_context_ws` additionally extracts the raw JWT from the WS handshake (Authorization header or `?token=` query) before calling the resolver.

## CLI-side Layout

> The `cinna-cli` code lives in a separate repository. Files below are for orientation only; consult that repo for current source. <!-- nocheck -->

- `src/cinna/main.py` — `click` command group: `setup`, `exec`, `status`, `dev`, `sync` (with `status` / `conflicts` subcommands), `list`, `disconnect`, `disconnect-all`, `mcp-proxy` (hidden) <!-- nocheck -->
- `src/cinna/bootstrap.py` — `cinna setup` flow: token exchange, Mutagen install check, workspace clone, `CLAUDE.md` / `BUILDING_AGENT.md` / companion prompt-file materialisation, sync session start, foreground TUI attach <!-- nocheck -->
- `src/cinna/sync_session.py` — wraps `mutagen sync create/list/terminate/flush`; stores session state and parses Mutagen's `--template '{{json .}}'` output (Mutagen 0.18.1 has no `--json` flag) <!-- nocheck -->
- `src/cinna/sync_tui.py` — Textual two-tab TUI (Tab 1 = friendly status + activity log, Tab 2 = raw `mutagen sync list --long`); Ctrl-C / `q` terminate the session on exit <!-- nocheck -->
- `src/cinna/sync_ssh_shim.py` — `cinna-sync-ssh` binary that Mutagen invokes as an SSH transport. Parses the fake `cinna-agent-<uuid>` host, looks up credentials in `~/.cinna/agents.json` (registry wins over env vars so rotated tokens propagate without restarting the Mutagen daemon), opens a WebSocket to `/api/v1/cli/agents/{id}/sync-stream`, pumps stdin/stdout/stderr <!-- nocheck -->
- `src/cinna/context.py` — generates `CLAUDE.md` and `BUILDING_AGENT.md`, mirrors companion `/app/core/prompts/*.md` files referenced by the building prompt: prefers the inline `prompt_files` dict from the building-context response, falls back to legacy `.cinna/build/app/core/prompts/` if the dict is absent <!-- nocheck -->
- `src/cinna/config.py` — `CinnaConfig` dataclass (per-workspace `.cinna/config.json`) + global `~/.cinna/agents.json` registry helpers (`upsert_agent_registry`, `remove_agent_registry`, `list_agent_registry`, `lookup_agent_registry`) <!-- nocheck -->

## Agent Registry (`~/.cinna/agents.json`)

Per-user JSON file mapping `agent_id` → `{platform_url, cli_token, frontend_url, workspace_path}`. Written in file-permission mode `0o600`. Two primary consumers:

1. **`cinna-sync-ssh` shim** — Mutagen spawns the shim for every SSH connection it opens. A single shared Mutagen daemon may serve multiple agents, and the daemon captures env vars once at start — so per-agent credentials must come from a fresh source on each invocation. The shim resolves them by `agent_id` from the registry.
2. **`cinna list`** — lists every registered agent with UI link (built from `frontend_url`), workspace path, and live sync state (looked up once via `mutagen sync list --template '{{json .}}'` and indexed by session name).

Entries are upserted on every `cinna setup` (refreshing the token) and removed by `cinna disconnect` / `cinna disconnect-all`.

## Env-Core Additions

### POST /command/stream (inside the container)

- File: `backend/app/env-templates/app_core_base/core/server/routes.py`
- Encapsulated by the `_StreamingExec` class — owns subprocess spawn, the stdout/stderr drain loop, deadline tracking, output-byte cap enforcement, and kill protocol in one place. The route function is a thin wrapper that builds a streamer, registers it in `_active_execs`, and converts the yielded event dicts into SSE frames
- `_StreamingExec.run()` yields one `tool` event, zero or more `tool_result_delta` events (stdout/stderr chunks emitted as they arrive — no batching), then exactly one terminal event: `done` (with `exit_code` and optional `timed_out: true`), `interrupted` (output truncated at `max_output_bytes`), or `error` (subprocess spawn failure)
- `_StreamingExec.kill()` — SIGTERM, then SIGKILL after 2 s; called by `POST /command/interrupt/{exec_id}` looking up the streamer in `_active_execs` (keyed by `exec_id`). Idempotent and safe to call before the subprocess starts or after it has exited
- Drain loop uses a 1 s asyncio `wait_for` cap as a deadline-check heartbeat (NOT an EOF signal — output gaps longer than 1 s do not terminate the stream). The real cutoff is the `CommandStreamRequest.timeout` deadline
- Post-EOF reaper: after both stdout and stderr hit EOF, `_StreamingExec` waits up to 5 s for `proc.wait()` and force-kills the subprocess if it's still alive — prevents orphaned subprocesses from continuing to run after the CLI has detached

### WS /sync/exec (inside the container)

- File: `backend/app/env-templates/app_core_base/core/server/routes.py`
- Internal-only — not publicly routed; reachable only from the backend's internal Docker network
- Accepts WebSocket handshake; reads a JSON preamble frame describing the `mutagen-agent` invocation args
- Spawns `mutagen-agent <args>` with `cwd = WORKSPACE_ROOT`
- Three concurrent tasks: WS → stdin pump, stdout → WS pump, stderr → container log
- On WS close or process exit: SIGTERM the subprocess, SIGKILL after 2s grace, close WS cleanly

### GET /prompt/building (building context assembly)

- File: `backend/app/env-templates/app_core_base/core/server/routes.py`
- Returns `{building_prompt, building_prompt_parts, prompt_files, platform_skills, settings}`
- Optional query param `bundle_id`: `routes.py` / `PromptGenerator` build `session_context={"bundle_id": ...}` so the Dashboards section renders the `cinna://component/bundle:<bundle_id>/<name>` reference; no Session Context section is emitted. Old envs ignore it.
- `platform_skills` — `[{name, kit_path}]`, found by scanning `/app/core/skills` filtered by `PLATFORM_SKILL_NAMES`; `kit_path` is `skills/<name>` inside the local kit. Platform skills are projected into `/root/.claude/skills`, outside `/app/workspace`, so a CLI workspace never syncs them; the CLI points its assistant at `context/local-kit/<kit_path>/` of the account context package instead of hard-coding the list
- `building_prompt` — fully assembled building-mode system prompt (built by `PromptGenerator.generate_building_mode_prompt()`); still contains `/app/core/prompts/<NAME>.md` references that the CLI rewrites to `./<NAME>.md` after materialising the companions
- `building_prompt_parts` — individual raw parts (BUILDING_AGENT.md body, scripts README, workflow prompt, entrypoint prompt, refiner prompt, credentials README, knowledge topics, handover config) used for diffing in future tooling
- `prompt_files` — dict `{filename: content}` for every `.md` file under `/app/core/prompts/` except `BUILDING_AGENT.md` itself. Shipped inline so the CLI can write them next to `BUILDING_AGENT.md` at the workspace root — this replaces the legacy behaviour of extracting them from the Docker build context tarball (no longer produced in live-sync mode)

### Workspace files watcher

- Lightweight mtime-poll watcher in `core/main.py` (`_workspace_files_watcher`) monitors `docs/WORKFLOW_PROMPT.md`, `docs/ENTRYPOINT_PROMPT.md`, `docs/REFINER_PROMPT.md`, `docs/CLI_COMMANDS.yaml`, `app-data/storage/STATUS.md` under `WORKSPACE_ROOT` <!-- nocheck -->
- Polls every 5 s; fires when a file is stable for at least one polling interval after a change (debounces Mutagen transfer bursts)
- POSTs the list of changed paths to `POST /api/v1/environments/{id}/workspace-files-changed` (bearer auth + `X-Agent-Env-Id` header)
- Route (`backend/app/api/routes/environments.py`) shares a `_emit_workspace_files_changed_callback()` helper that handles the env-id mismatch guard and service delegation; both `POST /{id}/workspace-files-changed` and the legacy `POST /{id}/prompt-file-changed` alias call it as one-liners (the alias passes `changed_files=None`)
- `EnvironmentService.emit_workspace_files_changed()` (`backend/app/services/environments/environment_service.py`) looks up the agent (raises `AgentNotFoundError` if missing), emits `EventType.WORKSPACE_FILES_CHANGED` with `environment_id`, `agent_id`, and optional `changed_files` in meta, and logs the emission
- Event subscribers (registered in `backend/app/main.py`): `EnvironmentService.handle_workspace_files_changed_event` (prompt resync), `CLICommandsService.handle_post_action_event` (CLI_COMMANDS.yaml cache), `AgentStatusService.handle_post_action_event` (STATUS.md snapshot)

### Docker image

- `mutagen-agent` binary baked into the agent env Dockerfile at the pinned `MUTAGEN_VERSION` build arg (see `backend/app/env-templates/general-env/Dockerfile`, `platform-knowledge-env/Dockerfile`, `python-env-advanced/Dockerfile`)
- Installed at `/usr/local/bin/mutagen-agent`; version recorded at `/etc/mutagen-agent.version`
- The Dockerfile build arg and `settings.MUTAGEN_VERSION` must stay in lockstep — the CLI fails fast when `GET /sync-runtime` reports a version the local Mutagen can't speak

## Configuration

| Setting | File | Default | Purpose |
|---------|------|---------|---------|
| `MUTAGEN_VERSION` | `backend/app/core/config.py` | `"0.18.1"` | Pinned Mutagen version served by `/sync-runtime`; must match the Dockerfile `MUTAGEN_VERSION` build arg |
| `CINNA_CLI_VERSION` | `backend/app/core/config.py` | `"0.10.0"` | Pinned cinna-cli version served by `/sync-runtime` and by the `/.well-known/cinna-desktop` `local_dev` block. An **install target advertised to clients, enforced nowhere** — distinct from `MINIMUM_CLI_VERSION`, which the Local Agent Kit bootstrap script actually enforces. A pin, not "latest" — bump when a newer CLI release is verified against this instance; it may not go below `0.4.0`, which is where `--no-input` landed |
| `PLATFORM_API_VERSION` | `backend/app/core/config.py` | `"1.0"` | Platform API version advertised alongside the Mutagen pin |
| `MINIMUM_CLI_VERSION` | `backend/app/core/config.py` | `"0.2.3"` | Minimum `cinna` CLI version required by the bootstrap script. Embedded into every generated bootstrap script; bump this when a setup-flow change requires a newer CLI. The gate fires before the `cinna setup` / `cinna account setup` subcommand is invoked; unparseable version strings on either side degrade gracefully (never block) |
| `CLI_TOKEN_EXPIRY_DAYS` | `backend/app/services/cli/cli_auth.py` | `7` | Rolling-expiry window applied by `CLIAuthService.refresh_token_usage()` on every CLI call and WS connect |
| `SETUP_TOKEN_EXPIRY_MINUTES` | `backend/app/services/cli/cli_service.py` | `15` | Short-lived setup-token TTL |
| `CLI_SYNC_IDLE_TIMEOUT_SECONDS` | `backend/app/core/config.py` | `900` | Seconds without data on any of an environment's tunnels before a `pause` client in background mode is closed with `4408`. `0` = off. Served as `sync_idle_timeout_seconds` |
| `HOLD_LEASE_SECONDS` | `backend/app/services/cli/cli_service.py` | `600` | Lease of a new hold; an exec lease is its timeout + 120 s, a transfer renews 600 s per chunk |
| `WAKE_TIMEOUT_SECONDS` | `backend/app/api/routes/cli.py` | `120` | How long `wake`, `entries`, `archive` and `file` wait for a running environment |
| `SYNC_GRACE_PERIOD_SECONDS` | `backend/app/services/cli/sync_activity_tracker.py` | `300` | Time between the last WS disconnect and auto-suspend |
| `SYNC_HEARTBEAT_INTERVAL_SECONDS` | `backend/app/services/cli/sync_activity_tracker.py` | `30` | Sync WS keep-alive cadence |

## Frontend Components

### LocalDevCard (`frontend/src/components/Agents/LocalDevCard.tsx`)

- **Setup button** — Triggers `CliService.createSetupToken`, displays curl command
- **Command display** — Readonly input with three inline icon buttons: Regenerate (refresh), Copy Token (key icon — copies raw `setupToken.token`), Copy Command (clipboard — copies the full `setup_command`); each copy shows a 2s green-check confirmation via `copiedId` state
- **Expiry countdown** — `useEffect` + `setInterval`, renders "Expires in Xm Ys" while `secondsLeft > 0`; hidden once expired
- **Active sessions list** — `useQuery` with key `["cli-tokens", agentId]`, shows machine_info/name/prefix + sync status indicator (via `LocalDevSyncStatus`)
- **Disconnect control** — Icon-only destructive button (`Unplug` lucide icon) with tooltip "Disconnect"; opens an AlertDialog that uses `onOpenAutoFocus={(e) => e.preventDefault()}` plus `autoFocus` on the destructive `AlertDialogAction` so Enter triggers disconnect (Escape cancels); calls `revokeCliToken` and invalidates the query on success

### LocalDevSyncStatus (`frontend/src/components/Agents/LocalDevSyncStatus.tsx`)

- Embedded in each session row
- Reads `last_sync_connected_at` from the `["cli-tokens", agentId]` query (no additional query)
- Shows "Synced <relative time>" (green dot) when `last_sync_connected_at` is recent (<5min); "Idle <relative time>" (gray) otherwise

## Sync Lifecycle State Machine

```
suspended ──(WS connect, no pause)──▶ running + sync_active=true   (wakes first, then accepts)
suspended ──(WS connect, pause)─────▶ accepted, closed 4409        (never wakes)

running + sync_active=true
   │
   ├─(30s heartbeat)──▶ updates last_sync_activity_at
   ├─(no data for CLI_SYNC_IDLE_TIMEOUT_SECONDS, pause, background)──▶ close 4408 ──▶ unregister
   ├─(environment suspended under the tunnel, pause)──▶ close 4409 ──▶ unregister
   └─(WS disconnect, last one)──▶ running + sync_active=false + grace timer
                                      │
                                      ├─(new WS within grace)──▶ running + sync_active=true
                                      └─(grace elapsed, no other activity)──▶ normal auto-suspend path
```

## Sync Tunnel Headers and Close Codes

Request headers on `WS .../sync-stream`, both optional and case-insensitive:

| Header | Meaning |
|--------|---------|
| `X-Cinna-Sync-Caps` | Comma-separated capabilities. `pause`: the client pauses on `4408` / `4409` and calls `wake` before it resumes |
| `X-Cinna-Sync-Mode` | `foreground` (`cinna dev`) is exempt from `4408`. Anything else is background |

| Close | Reason | When |
|-------|--------|------|
| `1000` | none | Plain close: a side disconnected, the token was revoked, or the environment is `activating` again after an explicit wake. The client reconnects |
| `1008` | none | Token not scoped to this agent, or any auth failure (before accept) |
| `1013` | none | No environment, not `running`, env-core unreachable, or a state other than `suspended`. A user's Stop ends here as well |
| `4408` | `idle` | `pause` client, background mode, timeout above 0, no data for the whole timeout |
| `4409` | `suspended` | `pause` client and the row is `suspended` (at connect, while waiting for `activating`, when env-core cannot be opened, or after the tunnel ended) |

Rules:

- A `pause` client is accepted first and every close, `1013` included, comes after the accept. A close before accept is an HTTP 403, which the CLI reads as a refused token. A client without `pause` keeps the old order: wake, accept, and `1013` before accept (so HTTP 403) when the wake fails
- A `pause` client never wakes anything. It waits up to 120 s for an `activating` row (1 s poll), then closes `1013`. It calls `POST .../wake` itself
- Both pumps touch the idle clock for every data frame. WebSocket pings never reach the pumps, so they do not count. Heartbeats do not count either
- After the pumps end the backend reads the row before it closes the client. `4408` is sent only if the clock is still at or above the timeout then, so a command or a frame on another tunnel that arrived during the teardown wins. Then `4409` if the row is `suspended`, else `1000`
- A suspend commits `suspended` before it stops the container, so a tunnel broken by a suspend always finds `suspended`

## Use Holds

`backend/app/services/environments/use_holds.py` is an in-process registry (one backend worker, like `bring_up_lock`) behind one `threading.Lock`, never held across an await or a DB call. The suspension scheduler runs in a thread, so it must be thread-safe.

- `take(env_id, kind, lease_seconds)` returns a `Hold`; kinds `exec` (a running command), `transfer` (clone, listing, archive, upload) and `wake`. Never refused. `renew(seconds)` sets the expiry to now + seconds; `release()` is idempotent. Expired holds do not count
- `is_held(env_id, kind=None)` is read by `is_due_for_suspension` (any kind) and by `SyncActivityTracker.idle_seconds` (`exec`)
- `claim_suspend(env_id, automatic=...)` is a context manager that announces a suspend for the block. `automatic=True` yields `False`, with nothing announced, while a live hold exists. `automatic=False` (a user's own suspend) always claims and marks every live hold `superseded`
- `suspend_claimed(env_id)` tells whether a claim exists
- Invariant: a hold taken before an automatic claim refuses it. A hold taken after a claim sees it, waits for it, and then reads `suspended`. A hold taken before a user's claim is `superseded`: `hold_running_environment` then ends with an error instead of waking the environment, so a waiting CLI request does not undo the user's suspend. A request that arrives after the claim wakes as usual
- Where claims are made: `EnvironmentLifecycleManager.suspend_environment` (automatic: inside `exclusive(...)`, claim, `db_session.refresh`, then the status and `still_due` check; user's: the claim goes around `exclusive(...)`, so it covers the wait for the lock) and the suspension scheduler's pre-suspend bundle update (`apply_update` runs under an automatic claim; a refused claim skips the environment for this pass)
- Not covered: a user's stop, restart, rebuild or delete, and the separate bundle auto-update sweep

`HeldStreamingResponse` (`held_response.py`) owns a hold. On every end of the response (normal, disconnect before the body starts, parked at a `yield`, mid-await) it closes the body iterator, then its `on_close`, each under a shielded 5 s limit, then records activity (`last_activity_at`, and the idle clock for `exec` and `wake`) and releases the hold. Between taking the hold and returning the response, a route releases on `BaseException`; if the response is never called, the lease ends the hold. A hold's `end_use` always records activity before it releases.

Known limit: env-core does not kill a command when its client vanishes (only `/command/interrupt` or the timeout does). Such an orphan no longer counts as an exec.

## Workspace File Routes

All routes check the token's agent scope first (`403`, string `detail`). The three file routes (`entries`, `archive`, `file`) wake with `timeout=120` and answer errors with a coded `detail` object `{"code", "message", ...}`. `workspace` (clone) and `exec` keep string `detail`, because old CLIs print it. Framework errors keep their shape: 401/403 (string), 422 (list).

| Route | Success | Errors (status `code`) |
|-------|---------|------------------------|
| `GET .../workspace?exclude=` | `200` zip, `Content-Disposition: attachment; filename="workspace.tar.gz"` (the body is a zip). `X-Cinna-Scope-Applied: 1` only if env-core applied `exclude` | `400 invalid_pattern` (coded); `404` no environment, `409` state, `502` activation or upstream failure (all string) |
| `GET .../workspace/entries?path=&depth=1&since=&exclude=` | `200` `WorkspaceEntries {path, total_size, total_files, truncated, entries[]}`; entry `{path, type: file\|dir, size, files, modified_at}`; `depth` 0 to 20 | `400 invalid_path`, `invalid_pattern`, `invalid_since`; `403 path_not_allowed`; `404 path_not_found`; `409 environment_unavailable`; `501 environment_update_required`; `502 environment_unreachable`; `504 wake_timeout` |
| `GET .../workspace/archive?path=&since=&max_bytes=&exclude=` | `200` `application/zip`, names relative to the workspace root; no match gives an empty zip | as `entries`, plus `413 too_large` with `total_size` and `total_files` when the uncompressed total is above `max_bytes` |
| `PUT .../workspace/file?path=&overwrite=false` | `200` `WorkspaceFileWritten {path, size}` | `400 invalid_path`; `403 path_not_allowed`; `409 file_exists` (no `overwrite`), `409 environment_unavailable`; `413 too_large` with `max_bytes`; `501`, `502`, `504` as above |

Details:

- **Paths** are workspace-relative; `""` and `.` are the root. Refused with `403 path_not_allowed`: a leading `/`, any `..`, and `credentials/` at the root in any spelling (`./credentials`, `//`, `Credentials`, a link into it). NUL or non-UTF-8: `400 invalid_path`. A link that stays inside the workspace works, one that leaves it is refused. A nested `files/credentials/` is allowed
- **Order and totals** of `entries`: shallow first, then folders before files, then path; cut at 1000 entries. Totals cover the whole subtree even when `truncated`. A folder's `size` and `files` are recursive; its `modified_at` is the newest counted file, or its own time when it has none. `since` (ISO 8601, no timezone = UTC) counts only files modified at or after it and lists only folders holding such a file
- **Clone** sends the zip while it is built and has no `Content-Length`. Without `exclude` it holds what the old zip held: no dot-named file or folder, no `__pycache__`, no empty folders, `credentials/` included, file symlinks followed. With `exclude`: the same dot and `__pycache__` rules plus the patterns, symlinks left out. `credentials/` is left out only if a pattern says so. An old env-core ignores `stream` and `exclude`, answers without the header, and the CLI filters the zip itself
- **Archive** pre-walks in a thread, compares the total with `max_bytes` (before sending anything), then streams that list. Reads at most the size seen in the pre-walk, so a growing log cannot run on. A read error mid-file breaks the transfer, so a short archive never looks complete
- **Upload** is refused up front for a `Content-Length` above 100 MiB (`104857600`), before the environment is woken, and again while counting bytes. It is written to `.mutagen-temporary-cinna-<uuid>` in the target's folder (same mount; Mutagen ignores that prefix), then moved into place: `os.replace` with `overwrite`, otherwise a hard link plus unlink so that a file created meanwhile gives `409`. Mode: the replaced file's, else 0644. Missing parent folders are created at the commit, so a failed upload leaves none. Any failure or disconnect removes the temporary file. A client that disconnects gets `499` (nobody reads it)
- **Backend proxy** (`WorkspaceFilesService`): checks `exclude` before waking anything (at most 200 patterns, 1024 characters each, not empty after removing `!` and a trailing `/`, no unescaped `[` or `{`, no trailing lone `\`). Env-core checks again and also refuses a pattern that cleans to the workspace root (`.`, `/`). Streams (clone, archive) open the upstream before answering, so upstream errors keep proper statuses; they pass the raw bytes (`Accept-Encoding: identity`, no proxy from the process environment). Timeouts: connect 30, read 600 (an old env-core builds its whole zip first), write 60, pool 30, no total. Responses carry `X-Accel-Buffering: no`. A `404`/`405` from env-core whose `detail` is not an object with a `code` becomes `501 environment_update_required` on `entries`, `archive` and `file`; a coded `detail` is passed through with its status; any other upstream failure is `502 environment_unreachable`. No message contains env-core's URL or token
- **Upload forwarding**: the request body is forwarded as it arrives, counted against the same cap, and the hold is renewed per chunk. A client disconnect aborts the upstream request. Once env-core has answered (for example `409` or `413` before the end of the body), the backend stops sending and returns that answer, so the client does not upload 100 MiB for a refusal. This works for a direct `http://` connection to env-core only
- **Holds**: kind `transfer`; lease 600 s, renewed per chunk, so a stalled client loses it. Listing and upload release in `finally`; clone and archive release through `HeldStreamingResponse`

### Exclude pattern syntax

One matcher, in env-core `workspace_access.py` (`ExcludeMatcher`); the backend only checks validity. It follows Mutagen's default ignore syntax (a port of the `doublestar` v4.7.1 glob that Mutagen 0.18 uses), without `[...]` and `{...}`.

- Patterns are evaluated in order; the **last match wins**; no match = included. A leading `!` re-includes
- A leading `/` anchors to the workspace root. A trailing `/` matches directories only. A pattern with a `/` in the middle is anchored too. Any other pattern is also tried against the last path component, so it matches at any depth. Matching is case-sensitive against the whole workspace-relative path. The pattern is cleaned first (`./a//b` is `a/b`)
- `*`: any run of characters except `/`, also empty, also a leading dot. `?`: one character except `/`. `**` as a whole component: zero or more components (`a/**` also matches `a` itself). `**` inside a component: same as `*`. `\x`: literal `x`
- Invalid (`400 invalid_pattern`): empty, targets the workspace root, contains an unescaped `[` or `{`, ends in a lone `\`, more than 200 patterns, or longer than 1024 characters
- The patterns apply below the requested folder, not to it
- Patterns travel in the URL: the practical limit is a request line under 32 KB (`large_client_header_buffers 4 32k`; an outer proxy may allow less), well below 200 x 1024 characters
- An excluded folder is not entered, so nothing below it can be re-included. Use `app-data/*` plus `!app-data/memory`, not `app-data/` plus `!app-data/memory`. Two levels: `app-data/*`, `!app-data/a`, `app-data/a/*`, `!app-data/a/b`

## Notes for CLI authors

- **Symlinks**: `entries`, `archive` and a clone with `exclude` leave them out; their `type` is only `file` or `dir`. A followed link would turn into a regular file that Mutagen then reports as a conflict. Mutagen syncs the link itself. A clone without `exclude` follows file links (old behaviour)
- **Dot files**: `entries` and `archive` count them, because Mutagen syncs them. A clone never contains dot-named files or folders, nor `__pycache__`. Names that are not valid UTF-8 and `.mutagen-temporary-*` are never listed
- **Empty folders**: a zip holds files only, so the clone and the archive have none
- **File dates**: the clone and the archive write each entry's date in **UTC** (the zip format has no timezone, 2-second resolution, 1980 to 2107), so read them as UTC. An env-core below `1.1.0` writes the container's local time
- **`credentials/`**: not listed, not archived, `403` as a path; the first clone includes it unless a pattern excludes it
- **Upload names**: the temporary file is invisible to Mutagen, so a half-written upload never syncs. The final file appears at once. Owner is root, as for everything in the container
- **Size guard**: pass the same `exclude` list to `entries` as to the sync, otherwise a folder's size includes `node_modules/` and `.venv/`, which never sync
- **Cap**: 100 MiB per upload; `413 too_large` carries `max_bytes`
- **Waiting**: `wake`, `entries`, `archive` and `file` wait at most 120 s (`504 wake_timeout`); the bring-up goes on and the next request joins it

### Old and new together

| Client | Platform / environment | Result |
|--------|------------------------|--------|
| Old CLI (no `pause`) | New platform | Wakes at connect (HTTP 403 when the wake fails), never sees `4408` / `4409`, is never closed for being idle. Its data frames still touch the clock, so a `pause` tunnel of the same environment stays open |
| New CLI | Old platform | No `sync_idle_timeout_seconds` in `sync-runtime`; `wake` answers 404, which the CLI reads as an old server; no `4408` / `4409` |
| New CLI | New platform, old env-core (core below `1.1.0`) | `entries`, `archive`, `file`: `501 environment_update_required`. Clone: no `X-Cinna-Scope-Applied`, the CLI filters the full zip |
| Any | Environment with a running `exec` | The environment is not suspended, and tunnels are not idle |

## Security

- Setup tokens: 15-minute TTL, single-use, token value is a 32-char URL-safe random string
- CLI tokens: JWT with HS256, 7-day rolling expiry, hash-stored in DB
- Token value shown only once at creation (same pattern as A2A access tokens)
- Every CLI API call validates: JWT signature, DB lookup, revocation check, ownership check
- Agent scope enforced per-endpoint via `_verify_cli_agent_scope()` helper
- Credentials never written to the user's machine
- Sync WebSocket connection rate-limited per token (guard against reconnect loops)
- Exec endpoint inherits rate limits from the in-session `/run:*` path
- Env-core `/sync/exec` is only reachable on the internal Docker network; never publicly routed

## Reverse Proxy Requirements

The sync WebSocket (`WS /api/v1/cli/agents/{agent_id}/sync-stream`) and the SSE exec stream (`POST /api/v1/cli/agents/{agent_id}/exec`) both need a reverse-proxy location that enables WebSocket upgrade headers, disables buffering, and sets a long read/send timeout (so idle Mutagen tunnels and streaming exec output aren't severed). The `frontend/nginx.conf` ships a dedicated `location /api/v1/cli/` block; the production reverse proxy needs the same.

`PUT /api/v1/cli/agents/{agent_id}/workspace/file` also needs a body limit of at least 101 MiB (`client_max_body_size 101m`) and `proxy_request_buffering off`. nginx's 1 MB default refuses most uploads with an HTML `413`. `frontend/nginx.conf` has a regex location for this path, not for the whole `/api/v1/cli/` block, whose JSON routes read bodies into memory. A server with its own proxy in front needs the same limit on that path.

See [Nginx Setup — `/api/v1/cli/`](../../infrastructure/nginx_setup.md#cinna-cli-apiv1cli) for the exact directives and rationale.
