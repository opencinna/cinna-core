# Multi-SDK Support — Technical Reference

## File Locations

**Backend — Models:**
- `backend/app/models/users/user.py` — `User`, `UserUpdateMe`, `UserPublic` (SDK default fields), `AIServiceCredentials`, `AIServiceCredentialsUpdate`, `UserPublicWithAICredentials`
- `backend/app/models/environments/environment.py` — `AgentEnvironment`, `AgentEnvironmentCreate`, `AgentEnvironmentPublic` (SDK selection fields)

**Backend — Services:**
- `backend/app/services/environments/environment_service.py` — SDK constants, default cascade logic, credential validation
- `backend/app/services/environments/environment_lifecycle.py` — env file generation, settings file generation, rebuild regeneration

**Backend — Routes:**
- `backend/app/api/routes/users.py` — AI credential endpoints, SDK default update
- `backend/app/api/routes/agents.py` — environment creation with SDK fields

**Migrations:**
- `backend/app/alembic/versions/776395044d2b_add_agent_sdk_fields_to_environment.py`
- `backend/app/alembic/versions/c8d9e0f1a2b3_add_default_sdk_fields_to_user.py`
- `backend/app/alembic/versions/f0920ee2eeab_add_model_override_fields_to_environment.py`
- `backend/app/alembic/versions/a1b2c3d4e5f7_add_default_credential_fields_to_user.py`

**Frontend — Components:**
- `frontend/src/components/UserSettings/AICredentials/SdkPreferencesCard.tsx`
- `frontend/src/components/Environments/AddEnvironment.tsx`
- `frontend/src/components/Environments/EnvironmentCard.tsx`

**Frontend — Client:**
- `frontend/src/client/` (auto-generated OpenAPI types and service classes)

**Agent Environment (inside container):**
- `backend/app/env-templates/app_core_base/core/server/sdk_manager.py`
- `backend/app/env-templates/app_core_base/core/server/sdk_utils.py` — `SessionEventLogger` (shared JSONL logger for all adapters)
- `backend/app/env-templates/app_core_base/core/server/adapters/base.py`
- `backend/app/env-templates/app_core_base/core/server/adapters/claude_code_sdk_adapter.py`
- `backend/app/env-templates/app_core_base/core/server/adapters/claude_code_event_transformer.py` — `ClaudeCodeEventTransformer`
- `backend/app/env-templates/app_core_base/core/server/adapters/opencode_sdk_adapter.py` — ACP driver (`opencode acp` over stdio)
- `backend/app/env-templates/app_core_base/core/server/adapters/acp_client.py` — JSON-RPC client for ACP stdio
- `backend/app/env-templates/app_core_base/core/server/adapters/usage_metadata.py` — per-turn usage metadata shared by both adapters
- `backend/app/env-templates/app_core_base/core/server/adapters/opencode_event_transformer.py` — `OpenCodeEventTransformer`
- `backend/app/env-templates/app_core_base/core/server/adapters/tool_name_registry.py` — unified lowercase tool name convention: maps, pre-approved set, `normalize_tool_name()`
- `backend/app/env-templates/app_core_base/core/server/tools/mcp_bridge/knowledge_server.py`
- `backend/app/env-templates/app_core_base/core/server/tools/mcp_bridge/cinna_server.py`
- `backend/app/env-templates/app_core_base/core/server/tools/mcp_bridge/collaboration_server.py` <!-- nocheck -->

**Dockerfiles (engine pins, `LABEL env.version` and the manifest block are identical in all three):**
- `backend/app/env-templates/general-env/Dockerfile`
- `backend/app/env-templates/platform-knowledge-env/Dockerfile`
- `backend/app/env-templates/python-env-advanced/Dockerfile`

## Database Schema

**User table** (`backend/app/models/users/user.py`):
- `default_sdk_conversation` — nullable string, SDK ID for conversation mode default (e.g., `claude-code/anthropic`)
- `default_sdk_building` — nullable string, SDK ID for building mode default
- `ai_credentials_encrypted` — encrypted JSON blob containing all AI provider credentials (legacy; still used for backward compat when no named credential is set)
- `default_ai_credential_conversation_id` — UUID FK to `ai_credential.id` (nullable, `ondelete=SET NULL`); user's preferred named credential for new environments in conversation mode
- `default_ai_credential_building_id` — UUID FK to `ai_credential.id` (nullable, `ondelete=SET NULL`); user's preferred named credential for new environments in building mode
- `default_model_override_conversation` — nullable string (max 255); optional model override saved as part of user's conversation mode default preference
- `default_model_override_building` — nullable string (max 255); optional model override saved as part of user's building mode default preference

**AgentEnvironment table** (`backend/app/models/environments/environment.py`):
- `agent_sdk_conversation` — string, SDK ID selected at creation, immutable
- `agent_sdk_building` — string, SDK ID selected at creation, immutable
- `model_override_conversation: str | None` — optional model override for conversation mode (e.g., `gpt-4o-mini`)
- `model_override_building: str | None` — optional model override for building mode (e.g., `claude-opus-4`)

**Schema constants & helpers** (`backend/app/services/environments/sdk_constants.py`):
- `SDK_ANTHROPIC` (`claude-code/anthropic`), `SDK_MINIMAX` (`claude-code/minimax`)
- `SDK_ENGINE_CLAUDE_CODE`, `SDK_ENGINE_OPENCODE` — engine-only prefix constants
- `VALID_SDK_ENGINES` — list of the two valid engine prefixes
- `SDK_CREDENTIAL_COMPATIBILITY` — engine → list of credential types. Used only for two non-validating purposes: forward-compat fallback when an SDK id isn't in the strict map, and as the candidate set for `resolve_default_credential_for_sdk`'s priority ranking
- `SDK_TO_CREDENTIAL_TYPE` — full SDK ID → `AICredentialType` mapping. Single source of truth for strict provider matching
- `sdk_expected_credential_type(sdk_id)` — returns the exact `AICredentialType` a full SDK id requires, or `None` for SDK strings outside the strict map
- `is_credential_compatible_with_sdk(sdk_id, cred_type)` — strict boolean check using the helper above; returns `True` when the SDK id is unmapped so callers can pre-validate the SDK with `is_valid_sdk` if they want hard rejection

## API Endpoints

**User credentials and SDK defaults** (`backend/app/api/routes/users.py`):
- `GET /api/v1/users/me` — returns `default_sdk_conversation`, `default_sdk_building`, `default_ai_credential_conversation_id`, `default_ai_credential_building_id`, `default_model_override_conversation`, `default_model_override_building`
- `PATCH /api/v1/users/me` — updates SDK default fields including `default_ai_credential_*_id` and `default_model_override_*`; SDK ID values validated against `VALID_SDK_OPTIONS`
- `GET /api/v1/users/me/ai-credentials/status` — boolean key presence flags + all SDK default fields (used by frontend to pre-populate both the Settings panel and Add Environment dialog)
- `GET /api/v1/users/me/ai-credentials` — full credentials including `openai_compatible_base_url`, `openai_compatible_model`
- `PATCH /api/v1/users/me/ai-credentials` — updates credential fields (partial update, non-empty fields only)

**Environment creation** (`backend/app/api/routes/agents.py`):
- `POST /api/v1/agents/{id}/environments` — accepts `agent_sdk_conversation`, `agent_sdk_building`

## Services & Key Methods

**`backend/app/services/environments/environment_service.py`:**
- `SDK_API_KEY_MAP` — maps legacy SDK ID to required credential field name (for backward compat)
- `_validate_sdk_credential_compatibility(sdk_id, credential)` — strict full-SDK-id match via `sdk_expected_credential_type`. Raises `EnvironmentCredentialError` with a "SDK 'X' requires a 'Y' credential, got 'Z'" detail when types don't match. Falls back to the engine-level `SDK_CREDENTIAL_COMPATIBILITY` list only when the SDK id is unmapped (forward-compat)
- `create_environment()` — applies default SDK cascade, validates SDK ↔ credential compatibility, passes credential params to background task. `POST /agents/{id}/environments` wraps the call with `try/except AgentEnvironmentError` so the validation surfaces as HTTP 400 (not 500)

**`backend/app/services/environments/environment_lifecycle.py`:**
- `create_environment_instance()` — accepts all credential params for supported provider types
- `_update_environment_config()` — fetches user credentials and triggers env file generation
- `_generate_env_file()` — writes `.env`; conditionally includes `ANTHROPIC_API_KEY`; calls settings generators for MiniMax, OpenAI Compatible, and OpenCode
- `_generate_minimax_settings_files()` — writes JSON settings to `app/core/.claude/`
- `_generate_opencode_config_files()` — writes `opencode.json` to `app/core/.opencode/{mode}/` for each mode that uses `opencode/*`; embeds model selection, provider registration with API key, permission rules, tool flags, MCP bridge server commands, and the absolute `instructions` AGENTS.md path; called at environment creation and rebuild. Uses the `OPENCODE_RUNTIME_DIR_TEMPLATE` / `OPENCODE_AGENTS_MD_FILENAME` constants mirrored from the adapter
- `rebuild_environment()` — after core replacement, regenerates settings files for all adapter types including OpenCode

### Credential resolution into the environment

Which AI key reaches each mode is resolved in two phases. Both fill a **credential bag** (`make_empty_credential_bag` / `apply_credential_to_bag` in `sdk_constants.py`, keyed by `CREDENTIAL_TYPE_TO_BAG_KEY`).

**Create-time (one-shot)** — `environment_service.py:create_environment()`:
- `use_default_ai_credentials=True`: seeds the bag from the legacy profile, then per mode applies the user's per-mode default credential (`default_ai_credential_conversation_id` / `default_ai_credential_building_id`) when type-compatible, else the type-level default (`get_default_for_type`).
- `use_default_ai_credentials=False`: applies the explicit `conversation_ai_credential_id` / `building_ai_credential_id`, else the type-level default for the mode's SDK.
- A credential id is **persisted on the environment only when it came from an explicit pick or a per-mode default**. Type-level-default fallbacks fill the bag value but persist NO id (so `building_ai_credential_id` / `conversation_ai_credential_id` stay `null`).
- Validates every required bag key for the chosen SDKs is present, else raises `EnvironmentCredentialError` (HTTP 400).
- The computed bag is passed through `create_environment_instance()` → `_update_environment_config()` → `_generate_env_file()`.

**Reconfigure (start / restart / rebuild)** — re-resolves with NO bag passed in, using only the ids stored on the environment plus a per-mode fallback. Two code paths share the same helpers:
- `_update_environment_config()` — runs on every `start_environment()` (and restart).
- `rebuild_environment()` — runs on rebuild.

Shared helpers on `EnvironmentLifecycleManager` (in `environment_lifecycle.py`):
- `_usable_assigned_credential(db_session, user, credential_id, sdk_id)` — an id counts as "assigned" only if it exists AND is type-compatible with the mode's SDK; a mismatched/poisoned id is ignored so the fallback can self-heal the slot.
- `_resolve_assigned_credential_into_bag(db_session, user, environment, bag, credential_id, sdk_id, label)` — files an assigned credential into the bag by its ACTUAL type, skipping incompatible ids, filling empty slots only.
- `_fallback_fill_bag_for_sdk(db_session, user, bag, sdk_id)` — for a mode with no usable assigned id, fills its slot from the user's named type-default, then the legacy encrypted profile (anthropic / minimax / openai_compatible only; openai / google are named-credential-only).

**Per-mode fallback rule:** the fallback is gated PER MODE (`if not conv_assigned: ...; if not build_assigned: ...`), never all-or-nothing. A mode whose id was never persisted (resolved from a type-level default at create time) still re-resolves on every reconfigure, even when the OTHER mode pins a credential. An earlier all-or-nothing gate dropped the unpinned mode's key — e.g. left `ANTHROPIC_API_KEY=` empty for a `claude-code/anthropic` building mode paired with a pinned `opencode/openai` conversation mode.

**Key delivery quirks:**
- `OPENAI_API_KEY` / `GOOGLE_API_KEY` are written to `.env` but the docker-compose templates do NOT forward them into the container — only `ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN` are passed through (see each template's `environment:` block). OpenCode reads its key from `opencode.json` (`provider.<id>.options.apiKey`), not an env var, so "no OpenAI env var in the container" is expected.
- `ai_credentials_service.py:_sync_default_to_user_profile()` mirrors only anthropic / minimax / openai_compatible defaults into the legacy `ai_credentials_encrypted` profile; openai / google live solely as named credentials.

Regression tests: `backend/tests/api/agents/core/agents_ai_credential_slot_mismatch_test.py` — mismatch self-heal plus mixed-SDK per-mode fallback on both rebuild and reconfigure paths.

## Frontend Components

**`frontend/src/components/UserSettings/AICredentials/SdkPreferencesCard.tsx`:**
- Two-panel layout: AI Credentials list (left) and Default SDK Preferences (right)
- Default SDK Preferences panel renders two bordered sections (Conversation Mode, Building Mode), each with three cascading controls: SDK Engine select, Credential select, Model Override input
- SDK Engine options: `claude-code` ("Claude Code"), `opencode` ("OpenCode")
- Credential dropdown filtered via `SDK_CREDENTIAL_COMPATIBILITY` map; first option is "Use Default" (`__default__` sentinel)
- Model Override input uses `<datalist>` for type-specific suggestions (`SUGGESTED_MODELS` map)
- All three values per mode saved together via a single "Save Preferences" button (`handleSavePreferences`)
- Engine change cascades: resets credential to `__default__` and clears model override
- Initializes from `status.default_sdk_*`, `status.default_ai_credential_*_id`, `status.default_model_override_*` on first load
- `updateSdkMutation` sends `default_sdk_*`, `default_ai_credential_*_id`, and `default_model_override_*` in one `PATCH /users/me` call

**`frontend/src/components/Environments/AddEnvironment.tsx`:**
- Cascading SDK Engine → Credential → Model Override per mode (same three-step pattern as User Settings)
- Credential dropdown is always visible inline (no "Use Default AI Credentials" toggle)
- First credential option is "Default (use account default)" (`__default__` sentinel); text hint shown below: "Will use your default credential for this provider type."
- Pre-populated on dialog open from `credentialsStatus.default_sdk_*`, `default_ai_credential_*_id`, `default_model_override_*`
- `composeSDKId(engine, credential)` builds the full SDK ID sent to the backend (`engine/credentialType`)
- Submit logic: if both modes use `__default__` sentinel → sends `use_default_ai_credentials: true`; otherwise sends explicit credential IDs, with `undefined` for modes still on "Default"

**`frontend/src/components/Environments/EnvironmentCard.tsx`:**
- SDK badges with MessageCircle (conversation) and Wrench (building) icons
- `getSDKDisplayName()` converts SDK ID to display label

**React Query hooks:**
- `useQuery(["aiCredentialsStatus"])` — boolean flags + SDK defaults including `default_ai_credential_*_id` and `default_model_override_*`; used by AICredentials and AddEnvironment
- `useQuery(["aiCredentialsList"])` — list of `AICredentialPublic` objects for credential dropdowns in both components
- `useMutation` in AICredentials — SDK preference update: sends `default_sdk_*`, `default_ai_credential_*_id`, `default_model_override_*` together via `PATCH /users/me`; invalidates `aiCredentialsStatus` + `currentUser`

## Adapter Architecture (inside container)

### SDKEvent — Unified Event Format

`SDKEvent` dataclass (`adapters/base.py`) — the only event format the backend processes:
- `type: SDKEventType` — see event type table below
- `content: str` — human-readable text (assistant reply, tool description, error message)
- `session_id: str | None` — SDK session identifier; `None` only before session creation
- `metadata: dict` — event-specific additional data
- `tool_name: str | None` — populated only for `TOOL_USE` events
- `error_type: str | None` — populated only for `ERROR` events
- `session_corrupted: bool` — `True` signals backend should treat session as unrecoverable
- `stderr_lines: list[str]` — captured stderr from subprocess (Claude Code adapter)
- `data: dict | None` — payload for `SYSTEM` events with `subtype="tools_init"`
- `subtype: str | None` — secondary classification for `SYSTEM` events (e.g., `"tools_init"`, `"permission_asked"`)

### SDKEventType Values

| Value | When Emitted |
|-------|-------------|
| `session_created` | New SDK session was created; carries the `session_id` |
| `session_resumed` | Existing SDK session was resumed |
| `system` | Infrastructure events: tools list initialization, permission requests |
| `assistant` | Text chunk from the LLM |
| `thinking` | Chain-of-thought / reasoning text (e.g., OpenCode reasoning parts, Claude extended thinking) |
| `tool` | Tool invocation started — carries `tool_name` and input in `metadata` |
| `tool_result` | Tool completed — carries result or error in `metadata` |
| `done` | Session completed successfully |
| `interrupted` | Session was interrupted by user request |
| `error` | Fatal error; `error_type` field describes the category |

### SDKManager — Adapter Routing

`sdk_manager.py` (`SDKManager` class):
- On first `send_message_stream()` call for a mode, reads `SDK_ADAPTER_{MODE}` env var
- Splits adapter ID into `adapter_type` / `provider` (e.g., `opencode` / `anthropic`)
- Looks up adapter class in `AdapterRegistry` by `adapter_type`
- Instantiates and caches one adapter per mode; subsequent calls reuse the cached instance
- If adapter type is unknown, falls back to `claude-code/anthropic`
- Converts each `SDKEvent` to a dict via `event.to_dict()` for backward compatibility with the backend streaming protocol
- `ClaudeCodeSDKManager` is a deprecated alias for `SDKManager`

### AdapterRegistry — Decorator-Based Registration

`AdapterRegistry` (`adapters/base.py`):
- Class-level dict mapping `adapter_type` string → adapter class
- `@AdapterRegistry.register` decorator registers a class at import time
- `create_adapter(config)` instantiates the correct class; logs a warning (not error) if the provider is not in `SUPPORTED_PROVIDERS` (allows forward-compatible extensions)

### BaseSDKAdapter — Contract

All adapters must implement:
- `send_message_stream(message, session_id, backend_session_id, system_prompt, mode, session_state) -> AsyncIterator[SDKEvent]`
- `interrupt_session(session_id) -> bool`

Class-level declarations required:
- `ADAPTER_TYPE: str` — must match the prefix used in SDK IDs
- `SUPPORTED_PROVIDERS: list[str]` — providers this adapter handles

### ClaudeCodeAdapter (`adapters/claude_code_sdk_adapter.py`)

- Handles `claude-code/*` variants (anthropic, minimax)
- Settings file detection: checks `/app/core/.claude/{mode}_settings.json`; if present, passes path via `options.settings`
- Falls back to `ANTHROPIC_API_KEY` env var if no settings file found
- Uses Claude SDK Python library directly (subprocess-based streaming)
- Delegates all message-to-`SDKEvent` translation to `ClaudeCodeEventTransformer`
- Logs all sent/received events via `SessionEventLogger` (JSONL format, same as OpenCode)

### ClaudeCodeEventTransformer (`adapters/claude_code_event_transformer.py`)

Stateful translator from raw Claude Agent SDK messages to `SDKEvent` objects. Mirrors the `OpenCodeEventTransformer` pattern — a dedicated translator class that can be instantiated and tested in isolation.

- `translate(message_obj, session_id, interrupt_initiated)` — maps Claude SDK message types to `SDKEvent`
- `_handle_system_message()` — skips `init` subtype; forwards other system events
- `_handle_assistant_message()` — extracts `TextBlock`, `ThinkingBlock`, `ToolUseBlock`; normalizes tool names via `tool_name_registry`. **Synthetic messages** (`model == "<synthetic>"`, emitted by the CLI for failures like "Invalid API key · Please run /login") are translated to `ERROR` events (not normal `ASSISTANT` replies), with the raw text humanized via `_humanize_error_text()`
- `_handle_result_message()` — emits `INTERRUPTED` (user interrupt), `ERROR`, or `DONE`, in that precedence. A `ResultMessage` with `is_error=True` maps to `ERROR` **even when `subtype == "success"`** (Claude Code reports invalid/expired key, billing, and max-turns failures this way); without this the run would otherwise be reported as a silent `DONE`. Error text comes from `_extract_result_error_text()`
- `_handle_user_message()` — forwards interrupt notifications, skips other user messages

### OpenCodeAdapter (`adapters/opencode_sdk_adapter.py`)

Drives OpenCode 2.2.5 over ACP (Agent Client Protocol, JSON-RPC 2.0, one message per line) on the stdio of a managed `opencode acp` subprocess. No ports, no HTTP, no SSE. The JSON-RPC client is `adapters/acp_client.py` (`AcpClient`; errors `AcpError`, `AcpProcessExited`).

**Per-mode engine isolation:**

| | Building | Conversation |
|---|---|---|
| Config source | `/app/core/.opencode/building/opencode.json` | `/app/core/.opencode/conversation/opencode.json` |
| Runtime dir | `/tmp/.opencode_building/` | `/tmp/.opencode_conversation/` |
| Adapter instance | Separate (cached per mode by SDKManager) | Separate |

Each mode has its own `opencode acp` process; the model is baked into the config. The engine is started with env `OPENCODE_CONFIG` (materialized runtime `opencode.json`), `OPENCODE_CONFIG_DIR`, `OPENCODE_DB` (`/root/.local/share/opencode/opencode.db`, the `opencode_sessions` volume), `OPENCODE_DISABLE_PROJECT_CONFIG=1`, `OPENCODE_DISABLE_AUTOUPDATE=1`, `CINNA_SESSION_CONTEXT_PATH`, `CINNA_OPENCODE_MODE`. The `/tmp/.opencode_{mode}` path and `AGENTS.md` filename are the module constants `OPENCODE_RUNTIME_DIR_TEMPLATE` / `OPENCODE_AGENTS_MD_FILENAME`, mirrored by `environment_lifecycle.py` (which runs on the host and cannot import them).

**Engine lifecycle:**
- `_ensure_process()` starts the engine when it is not alive (under `_start_lock`); `_spawn()` runs `initialize` (protocol 1, client capability `elicitation.form`) and retries early exits up to `OPENCODE_SPAWN_RETRIES = 3`. Spawns are serialised across both modes by a module-level lock (`_get_spawn_lock()`), because concurrent first starts on a fresh database lost one start in two.
- Version gate: `agentInfo.version` major below `OPENCODE_MIN_MAJOR = 2` stops the process and raises `OpenCodeVersionUnsupported` (`OPENCODE_UNSUPPORTED_MESSAGE`); the turn ends with an `ERROR` event, `error_type="OpenCodeVersionUnsupported"`.
- `stop()` (SIGTERM to the process group, SIGKILL after `OPENCODE_STOP_TIMEOUT = 10 s`, then reap leftovers). `opencode acp` runs its own child (`opencode serve --stdio`) in a separate process group, so `AcpClient` makes the core process a child subreaper (Linux) and `reap_orphaned_engine_children()` reaps the zombies it leaves. `stop()` is also invoked by `routes.install_plugins` via `sdk_manager.stop_opencode_servers()`.
- A skills change (`skills_changed` on the turn) sets `_restart_wanted`; `_restart_if_wanted()` restarts the engine once no turn of the mode is streaming (OpenCode keeps its skill index per process).
- A process that exits mid-turn yields `ERROR` with `error_type="OpenCodeExited"`; `_watch_process` drops parked questions of a dead generation.

**Config (`_native_config`)**: the backend writes native 2.x (see [Agent Environment Core](agent_environment_core_tech.md)); `_native_config()` also upgrades a leftover 1.x config (drops `$schema`/`server`/`tools`; `permission` to an ordered `permissions` list with `bash→shell`, `write|patch→edit`, `task→subagent`; `provider` to `providers`, `npm→package`, `options→settings`; `skills` root `/root/.claude/skills` prepended; `plugins` gets `-opencode.config.compatibility`; `policies` gets the deny of provider `opencode`; `update: disable`). `_materialize_opencode_config()` merges the active plugins' MCP servers (with Code Mode off, so tools stay `<server>_<tool>`), plugin skill dirs and command files. Plugin servers and MCP-provider entries under a reserved core server name never reach either engine's config; see [Tools Approval Management Tech](tools_approval_management_tech.md).

**Message flow per `send_message_stream()` call (`_stream_turn`):**
1. Resolve the per-mode dir via `_resolve_mode(mode)`; apply a pending skills restart; ensure the engine is running.
2. Resolve the system prompt and write it as `AGENTS.md` to the runtime dir **before** `session/new` / `session/load` (OpenCode 2 reads the file when the session opens; the config's `instructions` entry points at it).
3. If a question is parked for this session, this message answers it (see below); otherwise `_open_session(session_id, session_protocol)`: no id → `session/new` (`SESSION_CREATED`); id without the `acp` protocol marker → `session/new` and a `SYSTEM` event `subtype="engine_session_reset"` (`metadata.reason="pre_acp_session"`, `previous_session_id`, `session_protocol="acp"`); marked id not yet live in this process → `session/load` with the replay dropped (`_loading`), `SESSION_RESUMED`; a load error or timeout → new session with reason `load_failed`. Every event with a session id carries `metadata.session_protocol="acp"`; the backend stores it (see [Agent Sessions](../../application/agent_sessions/agent_sessions_tech.md)).
4. Register the old and new session id with `active_session_manager` for interrupt support.
5. Write `session_context.json` plus a per-session copy under `session_context/<id>.json` for the MCP bridges.
6. Yield `SYSTEM` `tools_init` (and `plugin_capability_warning` when a plugin capability is unsupported).
7. Start `session/prompt` (`_start_prompt`) and stream (`_stream_run`) from a per-session queue fed by `session/update` notifications and inbound requests.
8. The final `session/prompt` answer decides the terminal event: `DONE` (with `stopReason`), `INTERRUPTED` (`stopReason: "cancelled"` after a user interrupt, or `reason="engine_cancelled"`), or `ERROR` (`OpenCodeError`).

**Inbound requests:** `session/request_permission` is rejected once with the engine's `reject_once` option, surfaced as `SYSTEM` `subtype="permission_asked"` ("Permission requested and denied: ..."); when the prompt then ends `cancelled`, the adapter re-prompts with `OPENCODE_DENY_REPROMPT_TEXT` up to `OPENCODE_DENY_REPROMPT_LIMIT = 3` times and sums the usage across the prompts. `elicitation/create` becomes the `askuserquestion` events (see [OpenCode Interactive Questions](opencode_interactive_questions_tech.md)). Any other method (`fs/*`, `terminal/*`) gets `-32601` and OpenCode acts itself.

**Progress timeout (`OPENCODE_PROGRESS_TIMEOUT = 120s`):** no session update for 120 s cancels the prompt and yields `ERROR` with `error_type="ProgressTimeout"`.

**Interrupt handling:** `interrupt_session()` sets the `active_session_manager` flag; the stream loop sees it, sends `session/cancel` (`_request_cancel`) and waits up to `OPENCODE_CANCEL_GRACE = 10 s` for the prompt to answer `cancelled`, then yields `INTERRUPTED`. If the backend stream is cancelled (`asyncio.CancelledError`), `_abandon_run` cancels the generation in the background so it does not run on as an orphan.

**Workspace binding:** `session/new` and `session/load` pass `cwd = workspace_dir` (`/app/workspace`) so file tools resolve relative paths there; the engine process itself runs with the runtime dir as cwd and project config disabled (`OPENCODE_DISABLE_PROJECT_CONFIG=1`), so nothing under the workspace or in personal skill folders is read.

**Session id for the cinna MCP bridge:** `cinna_session_plugin.js` is no longer used (it would not load under 2.x). OpenCode 2 sends the calling session id with every MCP `tools/call` as `_meta["ai.opencode/sessionID"]`; `cinna_server.py` reads it (`_meta_session_id`) and picks `session_context/<id>.json`.

**Per-turn metadata:** `_turn_metadata()` builds the DONE/ERROR/INTERRUPTED metadata through `usage_metadata.build_turn_metadata` (see [Per-turn usage metadata](#per-turn-usage-metadata)).

### OpenCodeEventTransformer (`adapters/opencode_event_transformer.py`)

Stateful translator from ACP `session/update` payloads to `SDKEvent` objects. One instance per prompt run (the adapter's own instance holds the shared event logger); `translate(update, session_id)`, `flush(session_id)`, `question_events(...)`.

**ACP `sessionUpdate` kinds handled (shapes watched on OpenCode 2.2.5):**

| `sessionUpdate` | SDKEvent Output |
|---|---|
| `agent_message_chunk` | buffered per `messageId`, flushed on newline / end → `ASSISTANT` |
| `agent_thought_chunk` | same buffering → `THINKING` |
| `tool_call` | remembered (name, kind, title); no event yet (`rawInput` is often empty) |
| `tool_call_update` (`in_progress`, `completed`, `failed`) | one `TOOL_USE` per call at the first `in_progress` (or at the terminal update), then `TOOL_RESULT` (error flag in metadata on `failed`). An update whose `tool_call` was never seen is named from its ACP `kind` only when the update's `title` confirms a built-in of that kind (`execute` → `bash` always; `read` → `read`; `edit` → `edit`/`write`; `fetch` → `webfetch`). OpenCode 2.2.5 derives `kind` from the lowercased tool name and sets an in_progress/failed update's `title` to that name (the command for shell, `"<child title>: "` prefixed in a child session); MCP tools carry no MCP marker, and the MCP name `apply_patch` (server `apply`, tool `patch`) gets kind `edit`, so kind alone would name it `edit`. `search` is never mapped (OpenCode gives it to Context7's MCP tools). Otherwise it is `tool` with `tool_name_unknown: true` in metadata, which the backend never flags in `tools_needing_approval` |
| `plan` | `TOOL_USE` `todowrite` |
| `usage_update` | not translated; the adapter reads `cost.amount` |
| `available_commands_update`, `user_message_chunk`, `current_mode_update`, `config_option_update`, `session_info_update` | ignored |
| inbound `elicitation/create` | `question_events()`: `TOOL_USE` (`askuserquestion`, Claude-Code-compatible input) + `DONE`; `opencode_question_request_id` in metadata |

**Text/reasoning buffering strategy:**
- Deltas are accumulated per `partID` in `_text_buffers`
- When the buffer contains a newline, everything up to and including the last newline is flushed as an event; the remainder stays buffered
- When the part finishes (`time.end` present), the buffer remainder is flushed
- This produces natural streaming without extra paragraph spacing from many small deltas

**Assistant-event coalescing (finalize, host-side):**
- Because OpenCode flushes assistant text on every newline, a multi-line markdown block (code fence, table, list) arrives as one `assistant` event per line. The web chat renders each `assistant` streaming event as its own markdown block, so a code fence split across events shatters into "empty code block / plain text / empty code block".
- `backend/app/services/sessions/message_service.py:_coalesce_assistant_events()` merges runs of **consecutive** `assistant` events (stopping at any other event type to preserve tool / webapp_action / attachment interleaving) and renumbers `event_seq` contiguously. It runs as the first step of the `stream_message_with_events` finalize block (before webapp_action splitting and attachment processing).
- Adapter-agnostic and applied only to the **persisted** trace (web re-render + A2A replay); the live stream still carries per-line deltas (clients concatenate). Claude Code emits whole text blocks per turn, so coalescing is a no-op there. Tests: `backend/tests/unit/test_coalesce_assistant_events.py`.

**State management:**
- `reset()` — clears the per-run tool-call memory and text buffers

**Raw event logging (`SessionEventLogger` from `sdk_utils.py`):**
- Enabled when `DUMP_LLM_SESSION=true`
- Shared JSONL logger used by all adapters (Claude Code and OpenCode); each adapter passes a prefix (`"claude_code_session"` or `"opencode_session"`) to distinguish log files
- Writes JSONL to `{workspace_dir}/logs/{prefix}_{timestamp}.jsonl`
- Each line: `{"ts": "...", "dir": "recv"|"send", "event": {...}}`
- Used for test development and offline debugging; cross-adapter format enables side-by-side comparison

### Per-turn usage metadata

`adapters/usage_metadata.py` (`build_turn_metadata`, `usage_from_claude`, `usage_from_acp`, `add_usage`) builds one metadata block for every `DONE`, `ERROR` and `INTERRUPTED` event of both adapters. Every key is present; `null` means unknown.

| Key | Claude Code | OpenCode 2 (ACP) |
|---|---|---|
| `usage.input` / `output` | `usage.input_tokens` (uncached) / `output_tokens` | prompt answer `usage.inputTokens` / `outputTokens` |
| `usage.cache_read` / `cache_write` | `cache_read_input_tokens` / `cache_creation_input_tokens` | `cachedReadTokens` / `cachedWriteTokens`; 0 when the usage object exists without them |
| `usage.reasoning` | null | `thoughtTokens` if reported, else null |
| `cost_usd`, `cost_source` (`"reported"` or null) | `total_cost_usd` (per turn, a fresh `ClaudeSDKClient` per message) | growth of the running session total from `usage_update.cost.amount` (title request included); null on the first reading of a session loaded in a new process, when the total is 0, fell or is unchanged |
| `model` | model with most output tokens in `model_usage`, else init model, else configured | the model selected for the agent: the config model for built-in providers (`openai/gpt-5.6-luna`); for `openai_compatible` the selected id the backend keeps as the `custom` model's key and `name` (the endpoint's full id, e.g. OpenRouter's `openai/gpt-5.6-luna`; the config model is `custom/openai/gpt-5.6-luna`), never `custom/...` (ACP names none) |
| `engine`, `engine_version`, `image_version` | `claude-code`, CLI version, manifest image version | `opencode`, manifest/`--version`, manifest image version |
| `duration_ms` | `duration_ms` | adapter wall clock, prompt sent to answer |
| `num_turns` | `num_turns` | null |

OpenCode adds `stop_reason` (the ACP `stopReason`, or `question`). On a mid-stream cancel the prompt answer carries no usage, so every usage key is null; the same on the `DONE` that parks a question. Tokens cover every model request of the turn (the deny re-prompt sums its prompts). An OpenCode turn that ends in an exception (engine exit, timeout, stream cancelled, any other error) still reports the usage gathered so far and its cost growth; reporting moves the cost baseline to the current reading and clears the run's usage, so no turn's cost or tokens land on a later turn. `total_cost_usd` and `claude_code_version` stay emitted (`MessageBubble.tsx` reads `cost_usd`, falling back to `total_cost_usd`). At most one row per turn carries these keys (agent row, else error row, else the canceled user row); usage-telemetry must find usage rows by the presence of the `engine` key, not by role. Uncovered: a done with no streaming events, and a backend exception before any agent row. See [Agent Sessions](../../application/agent_sessions/agent_sessions_tech.md).

### MCP Bridge Servers (OpenCode only)

Located in `tools/mcp_bridge/`. Each is a standalone Python MCP stdio server registered in `opencode.json`. OpenCode spawns them as child processes when needed.

Bridge servers read `session_context.json` to get `backend_session_id` at call time. They prefer the absolute path in the `CINNA_SESSION_CONTEXT_PATH` env var (set by the adapter on the engine subprocess and inherited by the spawned bridges), falling back to the cwd-relative `session_context.json` for older environments. This indirection is required because, once sessions bind to `/app/workspace`, opencode spawns the bridges with `cwd = /app/workspace` rather than the runtime dir (see **Workspace project binding**). `cinna_server.py` reads context; `knowledge_server.py` is env-var-configured and does not.

- `knowledge_server.py` — exposes `query_integration_knowledge` tool; calls backend knowledge API
- `cinna_server.py` — the Cinna Task Protocol's `cinna` server: the eight `tasks_*` tools, specs read from `/app/core/protocols/tasks.schema.json` (see [Cinna Task Tools](cinna_tasks_tools.md))

MCP tool names visible to the agent follow `mcp__{server}__{tool}` under Claude Code (e.g., `mcp__cinna__tasks_create`) and `{server}_{tool}` under OpenCode (e.g., `cinna_tasks_create`); `tool_name_registry.py` lists both forms.

## Configuration

**Environment variables injected into container:**
- `SDK_ADAPTER_BUILDING` — SDK ID for building mode (e.g., `claude-code/anthropic`)
- `SDK_ADAPTER_CONVERSATION` — SDK ID for conversation mode
- `MODEL_BUILDING` — resolved building-mode model string (tier word for claude-code/anthropic; concrete ID otherwise). Computed by the host via `model_catalog.resolve_model`. Read by the claude-code adapter.
- `MODEL_CONVERSATION` — resolved conversation-mode model string (same semantics as `MODEL_BUILDING`)
- `DUMP_LLM_SESSION` — set to `true` to enable JSONL event logging for all adapters (Claude Code and OpenCode); log files are written to `{workspace}/logs/` with adapter-specific prefixes
- `OPENCODE_DISABLE_AUTOUPDATE` / `OPENCODE_DISABLE_PROJECT_CONFIG` — always `1` in the engine's env (no updates, nothing read from `/app/workspace`)
- `OPENCODE_CONFIG`, `OPENCODE_CONFIG_DIR`, `OPENCODE_DB` — (engine env) the per-mode runtime `opencode.json`, its directory, and the session database
- `CINNA_SESSION_CONTEXT_PATH` — (engine env, inherited by spawned MCP bridges) absolute path to the runtime-dir `session_context.json`; lets the bridges resolve it regardless of their `cwd`

**Settings file locations inside container:**
- `app/core/.claude/building_settings.json` — MiniMax building mode config
- `app/core/.claude/conversation_settings.json` — MiniMax conversation mode config
- `app/core/.opencode/building/opencode.json` — OpenCode building mode config
- `app/core/.opencode/conversation/opencode.json` — OpenCode conversation mode config

**OpenCode `opencode.json` fields (generated by `_generate_opencode_config_files`):**
- `model` — provider-qualified model string (e.g., `anthropic/claude-sonnet-4-5`, `openai/gpt-4o`); from `model_override_*` if provided, else per-provider mode defaults
- `instructions` — list with the absolute runtime-dir `AGENTS.md` path (`/tmp/.opencode_{mode}/AGENTS.md`); the only way the system prompt reaches the model
- `providers` — provider registration block; registers the selected model by ID and embeds the API key under `settings.apiKey` (file permissions `0o600`; 2.x does no env substitution)
- `permissions` — ordered list, last match wins: `*` allow first, then `skill` allow and `external_directory` allows for `/app/workspace/**`, `/app/**`, `/tmp/**`
- `policies` — deny `provider.use` of provider `opencode` (the engine's own free hosted models)
- `mcp.servers` — MCP bridge server entries (knowledge, task, collaboration, cinna); Code Mode off so tools stay `<server>_<tool>`
- `skills` — `["/root/.claude/skills"]` (the agent's projected skills); plugin skill dirs are appended at runtime
- `plugins` — `["-opencode.config.compatibility"]`; `update` — `"disable"`
- no `$schema`, `provider`, `permission`, `tools` or `server` keys (OpenCode 1.x shape, gone)

**Default models per engine/provider per mode:**

Defaults are managed by the central model catalog (`backend/app/services/environments/model_catalog.py`),
which is the single source of truth. The table below reflects the catalog's current values:

| Engine | Provider | Building (BALANCED) | Conversation (FAST) |
|--------|----------|---------------------|---------------------|
| `claude-code` | `anthropic` | `sonnet` *(tier word)* | `haiku` *(tier word)* |
| `claude-code` | `minimax` | `MiniMax-M3` | `MiniMax-M2.7-highspeed` |
| `opencode` | `anthropic` | `anthropic/claude-sonnet-5-5` | `anthropic/claude-haiku-4-5` |
| `opencode` | `openai` | `openai/gpt-5.6-terra` | `openai/gpt-6-luna` |
| `opencode` | `openai_compatible` | from credential config | from credential config |
| `opencode` | `google` | `google/gemini-3.1-pro-preview` | `google/gemini-3.8-flash` |

`claude-code/anthropic` stores tier **words** (`haiku`/`sonnet`) — the Claude Code CLI auto-resolves
these to the current model and they are never flagged as deprecated. See
[model_freshness_tech.md](../agent_environments/model_freshness_tech.md) for catalog details.

**Per-mode model env vars (injected by the backend, consumed by the claude-code adapter):**

- `MODEL_BUILDING` — resolved building-mode model (tier word or concrete ID)
- `MODEL_CONVERSATION` — resolved conversation-mode model

These are computed in `_generate_env_file` via `resolve_model(engine, provider, mode, override)`
and forwarded into the container through all three docker-compose templates
(`general-env`, `python-env-advanced`, `platform-knowledge-env`) with `${MODEL_BUILDING:-}`
/ `${MODEL_CONVERSATION:-}` syntax (empty-string default for backward compatibility).

The claude-code adapter (`claude_code_sdk_adapter.py`) reads `MODEL_{MODE.upper()}` and calls
`options.model = model_value`. This fixed a latent bug where `model_override_*` was silently
ignored by the claude-code engine. OpenCode bakes its model into `opencode.json` at config
generation time and does not use these env vars.

**MiniMax settings file fields:** `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, model mappings

## Tests

- `backend/tests/unit/test_opencode_acp_client.py` — `AcpClient` against `backend/tests/stubs/fake_opencode_acp.py` (framing, requests, process-group stop, reaping)
- `backend/tests/unit/test_opencode_event_transformer.py` — ACP `session/update` translation in isolation (no Docker)
- `backend/tests/unit/test_opencode_config_v2.py` — native 2.x config shape and `_native_config` upgrade
- `backend/tests/unit/test_opencode_session_filter.py`, `test_opencode_question_answers.py`, `test_opencode_mcp_bridge.py` — adapter session handling, question answers, bridge session id from `_meta`
- `backend/tests/unit/test_turn_usage_metadata.py`, `test_claude_code_event_transformer.py` — per-turn usage metadata
- `backend/tests/unit/test_skills_engine_enablement.py` — skills root and restart-on-change
- `backend/tests/unit/test_advanced_providers.py` — provider config generation tests

Run without Docker:

    cd backend && source .venv/bin/activate
    python -m pytest tests/unit/test_opencode_event_transformer.py -v --noconftest

## Security

- SDK values validated against `VALID_SDK_OPTIONS` before database write
- User must have required credentials before environment creation — checked via `SDK_API_KEY_MAP`
- AI credentials stored encrypted in `ai_credentials_encrypted` JSON blob; decrypted only during env generation
- Settings files are generated per-environment with the owning user's keys
- SDK selection is immutable post-creation — no runtime SDK switching
- API keys not accessible across users; credentials fetched by user ID in service layer
- OpenCode `opencode.json` files containing API keys are written with `0o600` permissions (owner-read-only)
- OpenCode runtime dirs (`/tmp/.opencode_{mode}/`) are writable only by the container process
