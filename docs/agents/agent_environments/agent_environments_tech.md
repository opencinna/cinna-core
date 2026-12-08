# Agent Environments - Technical Details

## File Locations

### Environment Templates (source of truth)

- `backend/app/env-templates/app_core_base/` - **Shared core** — single source of truth for `app/core/` across all templates
- `backend/app/env-templates/python-env-advanced/` - Python template (lightweight, `python:3.11-slim`)
- `backend/app/env-templates/general-env/` - General purpose template (full Debian, `python:3.11-bookworm`)

**Shared core** (`backend/app/env-templates/app_core_base/core/`):
- `server/routes.py` - HTTP endpoints, `_store_session_context()` helper, webapp endpoints
- `server/models.py` - Pydantic request/response models
- `server/sdk_manager.py` - Multi-adapter SDK orchestration
- `server/prompt_generator.py` - System prompt generation for building/conversation modes
- `server/agent_env_service.py` - Business logic for workspace file operations
- `server/sdk_utils.py` - Logging, debugging, message formatting
- `server/active_session_manager.py` - Session tracking, HMAC-verified per-session context store
- `server/adapters/base.py` - `SDKEvent`, `SDKConfig`, `BaseSDKAdapter`, `AdapterRegistry`
- `server/adapters/claude_code_sdk_adapter.py` - `ClaudeCodeAdapter` for `claude-code/*` variants
- `server/adapters/claude_code_event_transformer.py` - `ClaudeCodeEventTransformer` — Claude SDK message → SDKEvent
- `server/adapters/opencode_sdk_adapter.py` - `OpenCodeAdapter` for `opencode/*` variants
- `server/adapters/opencode_event_transformer.py` - `OpenCodeEventTransformer` — OpenCode ACP update → SDKEvent
- `scripts/get_session_context.py` - Stdlib-only helper for agent scripts to query session context
- `prompts/BUILDING_AGENT.md` - Building mode system prompt
- `prompts/AGENT_DESIGN_PATTERNS.md` - Agent design patterns, generated from `docs/local_agent_kit/guides/13-design-patterns.md` by `make sync-platform-knowledge` (read on demand)
- `prompts/COMPLEX_AGENT_DESIGN.md` - Multi-skill layout, cache and SQLite state, side-effect guards, OK pattern (read on demand)
- `prompts/REST_API_BUILDING.md` - Producer agent API and response design (read on demand)
- `prompts/WEBAPP_BUILDING.md` - Webapp building instructions (read by agent on demand)
- `main.py` - FastAPI entry point

**Per-template files** (template-specific, NOT shared):
- `backend/app/env-templates/<template-name>/` - Template root <!-- nocheck -->
  - `app/workspace/` - Workspace template (scripts/, files/, docs/, credentials/, databases/, knowledge/, logs/)
  - `app/BUILDING_AGENT_EXAMPLE.md` - Template for building mode prompt
  - `Dockerfile` - Image definition (different base image per template)
  - `docker-compose.template.yml` - Container configuration template
  - `pyproject.toml` - Python dependencies (system-level)

### Environment Instances (per-environment)

- `backend/data/environments/{env_id}/` - Instance root
  - `app/core/` - Copied from `app_core_base`; mounted read-only into container (not baked into image). The Cinna Task Protocol files (`protocols/tasks.schema.json`, `skills/cinna-tasks/`) are added from the Local Agent Kit snapshot by `backend/app/services/environments/platform_protocol_files.py` (`install_platform_protocol`) — see [Cinna Task Tools](../agent_environment_core/cinna_tasks_tools.md)
  - `app/workspace/` - User data, Docker volume mounted
  - `app/BUILDING_AGENT.md` - Instance-specific building prompt
  - `app/.env` - Application environment variables
  - `docker-compose.template.yml` - Copied from template (overwritten during rebuild)
  - `docker-compose.yml` - Generated from template; `${TEMPLATE_IMAGE_TAG}` substituted with the image tag returned by `TemplateImageService`
  - `.env` - Docker compose variables

Note: `Dockerfile`, `pyproject.toml`, and `uv.lock` are NOT copied into per-env instance dirs. They remain exclusively in the template directory and are consumed only by `TemplateImageService` when building the shared image.

### Backend - Models

- `backend/app/models/environments/environment.py` - `AgentEnvironment`, `AgentEnvironmentBase`, `AgentEnvironmentPublic`, `AgentEnvironmentCreate`, `AgentEnvironmentUpdate`
- `backend/app/models/agents/agent.py` - `Agent` model (includes `inactivity_period_limit` field)

### Backend - Routes

- `backend/app/api/routes/environments.py` - Environment CRUD, rebuild, suspend endpoints
- `backend/app/api/routes/workspace.py` - Workspace tree and download proxy endpoints

### Backend - Services

- `backend/app/services/environments/environment_console_service.py` - `EnvironmentConsoleService` - web terminal and logs-follow lifecycle; see [Agent Environment Console tech](./agent_env_console_tech.md)
- `backend/app/services/environments/env_console_activity_tracker.py` - `EnvConsoleActivityTracker` singleton — keep-warm gate, concurrency cap, open-rate cap; see [Agent Environment Console tech](./agent_env_console_tech.md)
- `backend/app/services/environments/environment_lifecycle.py` - `EnvironmentLifecycleManager` - core lifecycle operations
- `backend/app/services/environments/environment_service.py` - `EnvironmentService` - route-level orchestration
- `backend/app/services/environments/template_image_service.py` - `TemplateImageService` - shared per-template Docker image management (content-hash tagging, build, cache)
- `backend/app/services/environments/environment_suspension_scheduler.py` - APScheduler background job (inactivity suspension)
- `backend/app/services/environments/environment_status_scheduler.py` - APScheduler background job (health monitoring)
- `backend/app/services/environments/adapters/base.py` - `EnvironmentAdapter` abstract interface, `LocalFilesAccessInterface` optional mixin
- `backend/app/services/environments/adapters/docker_adapter.py` - `DockerEnvironmentAdapter` - Docker-specific implementation (implements `LocalFilesAccessInterface`)
- `backend/app/services/sessions/session_context_signer.py` - HMAC signing/verification for session context

### Frontend - Components

- `frontend/src/components/Agents/AgentEnvironmentsTab.tsx` - Environments tab with inactivity period selector
- `frontend/src/components/Environments/EnvironmentCard.tsx` - Environment card with rebuild/suspend actions
- `frontend/src/components/Environment/EnvironmentPanel.tsx` - Workspace file browser panel
  - `TabHeader.tsx`, `WorkspaceTabContent.tsx`, `TreeItemRenderer.tsx`, `StateComponents.tsx`, `FileIcon.tsx`
  - `types.ts`, `utils.ts`
- `frontend/src/routes/_layout/session/$sessionId.tsx` - Session UI with activation status, WebSocket event listeners
- `frontend/src/services/eventService.ts` - `sendAgentUsageIntent()`, event subscriptions

### Migrations

- `backend/app/alembic/versions/813b0bf363af_add_last_activity_at_to_agent_.py` - Added `last_activity_at` and suspension statuses

## Database Schema

### AgentEnvironment model (`backend/app/models/environments/environment.py`)

Key fields:
- `id` (UUID) - Primary key
- `agent_id` (UUID, FK) - Parent agent
- `status` (str) - One of: `stopped`, `creating`, `building`, `initializing`, `starting`, `running`, `rebuilding`, `suspended`, `activating`, `error`, `deprecated`
- `status_message` (str, nullable) - Human-readable status detail
- `last_activity_at` (datetime, nullable) - Last user activity timestamp
- `conversation_ai_credential_id` (UUID, nullable, FK) - AI credential for conversation mode
- `building_ai_credential_id` (UUID, nullable, FK) - AI credential for building mode
- `config` (JSON) - Runtime configuration including `auth_token`

### Agent model (`backend/app/models/agents/agent.py`)

Relevant field:
- `inactivity_period_limit` (str, nullable) - Controls auto-suspension threshold. Values: `None` (10 min default), `"2_days"`, `"1_week"`, `"1_month"`, `"always_on"`

## API Endpoints

### Backend API (routes: `backend/app/api/routes/environments.py`)

- `POST /api/v1/environments/{id}/rebuild` - Trigger environment rebuild
- `POST /api/v1/environments/{id}/suspend` - Manually suspend environment
- `GET /api/v1/environments/{id}` - Get environment details
- `PUT /api/v1/environments/{id}` - Update environment settings

### Backend Workspace Proxy (routes: `backend/app/api/routes/workspace.py`)

- `GET /api/v1/environments/{env_id}/workspace/tree` - Proxy workspace tree request to agent-env
- `GET /api/v1/environments/{env_id}/workspace/download/{path}` - Stream file/folder downloads from agent-env

### Agent-Env Internal API (routes: `backend/app/env-templates/.../core/server/routes.py`)

- `POST /chat/stream` - Streaming chat (SSE) with AI agent
- `POST /chat` - Synchronous chat (non-streaming)
- `GET /config/agent-prompts` - Get current prompts from workspace
- `POST /config/agent-prompts` - Update prompts in workspace
- `GET /health` - Health check (Docker HEALTHCHECK, backend monitoring)
- `GET /session/context` - Get HMAC-verified session context metadata
- `GET /workspace/tree` - Complete workspace file tree
- `GET /workspace/download/{path}` - Download files or folders (ZIP for folders). For a folder, `stream=1` sends the zip while it is built, and a repeatable `exclude` applies Mutagen-style patterns (adds `X-Cinna-Scope-Applied: 1`); both are used by the CLI clone only
- `GET /workspace/entries` - List files and folders with recursive sizes (`path`, `depth`, `since`, `exclude`); CLI only
- `GET /workspace/archive` - Stream a file or folder as a zip (`path`, `since`, `max_bytes`, `exclude`); `413 too_large` above `max_bytes`; file dates in UTC; CLI only
- `PUT /workspace/file` - Write one file from the raw body, all or nothing, at most 100 MiB (`path`, `overwrite`); CLI only
  - These three and the streamed download are implemented in `core/server/workspace_access.py` and need core `1.1.0`. Errors have a `detail` object with a `code`. Details: [Cinna CLI Integration — workspace file routes](../../application/cinna_cli_integration/cinna_cli_integration_tech.md#workspace-file-routes)

## Services & Key Methods

### LocalFilesAccessInterface (`backend/app/services/environments/adapters/base.py`)

An optional mixin interface for adapters that can provide direct local filesystem access to workspace files without requiring the container to be running.

- `get_local_workspace_file_path(relative_path: str) -> Path | None` — returns absolute path to a workspace file, or None if not found or unsafe
- `list_local_workspace_files(subfolder: str = "files") -> list[str]` — lists files in a workspace subfolder, returns sorted relative paths
- Callers check `isinstance(adapter, LocalFilesAccessInterface)` to detect support — no configuration needed
- `DockerEnvironmentAdapter` implements this interface — workspace files are stored at `{env_dir}/app/workspace/` which is a Docker volume accessible directly on the host filesystem
- Adapters that do NOT implement it fall back to `download_workspace_item()`, which requires the container to be running
- Cloud/distributed adapters may implement this interface if they auto-sync workspace files to a local cache directory
- Used by `UserDashboardService` env-file methods: `list_env_files()` calls `list_local_workspace_files()`, `get_env_file_local_path()` calls `get_local_workspace_file_path()`
- Dashboard endpoints: `GET /api/v1/dashboards/{id}/blocks/{block_id}/env-files` (list) and `GET .../env-file` (stream)

### EnvironmentLifecycleManager (`backend/app/services/environments/environment_lifecycle.py`)

- `create_environment_instance()` - Copy template (excluding `TEMPLATE_ONLY_FILES`) + shared core + platform protocol files (sets `task_protocol_version` to 1 when the schema landed), call `TemplateImageService.ensure_template_image()`, generate configs with image tag, validate compose
- `start_environment()` - UP operation with smart container detection (new vs existing); calls `ensure_template_image()` before compose regeneration
- `stop_environment(only_if_running=False, on_busy="wait")` - STOP operation, keep container, under the lock. Writes `status="stopped"` before `compose stop` (a stopping container still answers health checks) and not again after. `_stop_environment_locked(update_status=True)` is the body for a caller already holding the lock; the rebuild path passes `update_status=False` so the stop does not clobber `rebuilding`. Once begun it runs to its end even if the calling task is cancelled (`run_to_end`). The error path stamps `status="error"` regardless of the flag. A user's stop passes `on_busy="cancel"` and afterwards calls `SessionService.resume_parked_sessions` for messages sent while it cancelled a bring-up
- `suspend_environment(still_due=None)` - STOP operation with `suspended` status, same order as stop (status first) and same run-to-end rule. Without `still_due` it is the user's suspend (`cancel`, then resumes parked sessions). With `still_due` it is automatic: `skip` mode, and it suspends only if the refreshed row is `running` and `still_due(env)` accepts it; returns False otherwise and writes nothing. Raises `EnvironmentBusy` when the lock is taken
- `_container_replaced(environment, id_before, id_after)` - True unless both ids are known and equal; `start_environment` and `activate_suspended_environment` read `adapter.get_container_id()` around `adapter.start()` and call `_ensure_workspace_setup(force=replaced, reason=new_container if replaced else files_changed)`. `DockerEnvironmentAdapter.get_container_id()` returns the container id or None (missing / Docker unreachable). The token is delivered as a mounted file, so `up` keeps the container on a plain start/resume and replaces it only on image or env-config changes (image 2.1.0 delivered the new template + core on the next start); plugin and prompt reconcile are not run for a replaced container
- `activate_suspended_environment()` - UP operation optimized for existing containers; calls `ensure_template_image()` before compose regeneration
- Start and activate always re-copy infra files (`_overwrite_infra_files`: `docker-compose.template.yml`, not part of the image hash, so compose-only changes such as the forwarded `BACKEND_URL=${BACKEND_URL:-http://backend:8000}` in general-env and python-env-advanced reach existing envs; the next start recreates the container once) and call `_replace_core` (then set the container up as new) when the image tag changed or the instance core lacks `app/core/agent_token.py` (`_core_outdated`), so a core replacement that failed after the tag was stamped is retried on the next start
- `rebuild_environment(on_busy="wait")` - DOWN → UP with full setup, under the lock; calls `ensure_template_image()` before compose regeneration; core replaced from shared `app_core_base` plus the platform protocol files (and `task_protocol_version` raised to 1 when the schema landed); no `docker-compose build` step. Holds `status="rebuilding"` for the whole operation: emits `ENVIRONMENT_STATUS_CHANGED{rebuilding}` up front, stops the old container via `stop_environment(update_status=False)` then re-asserts `rebuilding`, and only writes the terminal status at the end: `running` + `ENVIRONMENT_ACTIVATED` if the container was running (or the rebuild cancelled a bring-up, which it then completes), `suspended` if the row was `suspended`, otherwise `stopped`. `RebuildOutcome.was_running` reports which. A user's rebuild passes `cancel` (`EnvironmentService.rebuild_environment` defaults to it; the admin console passes `wait`); a rebuild that ends not running resumes parked sessions
- Environment lock (`backend/app/services/environments/bring_up_lock.py`): one lock per environment, held by start, wake, restart, rebuild, stop, suspend, delete, create, update (bundle update, git pull; from the stop to the restart) and status repair. Public methods (`start_environment`, `stop_environment`, ...) take it through `EnvironmentLifecycleManager.exclusive(db, env, kind, on_busy)`, which commits pending changes, waits, refreshes the row (raises `EnvironmentNotFoundError` if it was deleted meanwhile) and yields the `Holder`. Inside the block only the `_..._locked` methods may be called (they open the audit row); public ones would wait for themselves, as the lock is not re-entrant. A task holds one environment's lock at a time. In-process (single backend worker); waiters poll (0.25 s) on their own loop, so it works across threads and event loops; not fair, except that a canceller reserves the next turn. Holders must not run on a hand-made event loop that is just closed: the abandoned task keeps the lock.
  - `on_busy`: `wait` (default; automatic work that must happen; gives up after `BRING_UP_WAIT_TIMEOUT_SECONDS` = 2 h with `BringUpWaitTimeout`, no status written); `skip` (automatic work that can be dropped: `EnvironmentBusy` at once, also when the lock is free but a bring-up is queued); `cancel` (only a user's own request).
  - `cancel` cancels a running start, wake, restart or rebuild (`run_cancellable` runs those in a child task, so the caller itself is not cancelled; `no_cancel` protects a workspace copy) and goes next; the cancelled caller gets `BringUpCancelled` and writes no status. The settle step leaves `stopped` ("cancelled") instead of a transitional status and clears critical state the cancelled start set. It waits at most ~360 s, then `EnvironmentBusy`. Refused at once with `EnvironmentBusy`: a restart or rebuild against a running rebuild, and any user operation against `create`, except delete (it runs without the lock; the build cleans up after itself). An `update` or `repair` holder is not cancelled; the request waits 60 s, then `EnvironmentBusy`. Stop, suspend and delete also dismiss bring-ups that were queued when they were requested (taken at request time, applied once they get the lock; a refused one dismisses nothing) and set the sessions parked for those bring-ups idle; restart and rebuild leave them queued. `queued_bring_up()` lets Activate register its start before it stops the other environments, so a user's Stop can still dismiss it. A dismissed Activate still copies the workspace (`take_over_workspace`), unless the environment is running by then.
  - Switch to this environment without its workspace copy yet (`awaits_copy()`): only holders with `switching=True` get the lock for start, wake, restart, rebuild, update and repair. `wait` waits, `skip` and `cancel` raise `EnvironmentBusy`. A bring-up that waited gets `BringUpCancelled(by="switch")` if the agent has another active environment by then, and its messages go there.
  - `start_environment(reuse_if_running=True)` returns without a second bring-up when the row is `running` and `get_status()` is not "stopped" (`_is_already_up`), for callers that only need it running; leave it False to apply changes (restart, bundle update, git source). Wake and `restart_environment(reuse_if_running=)` use the same check; `restart_environment(only_if_running=True)` is the automatic restart (waits, then leaves a non-running environment alone). `wake_environment` returns True only if this call brought it up.
  - Callers map the outcome: `EnvironmentService` turns `EnvironmentBusy`, `BringUpWaitTimeout` and `BringUpCancelled` into a 409 `AgentEnvironmentError` (`_busy_as_conflict`); a reconfigure answered with 409 has already saved its settings. Callers of a public start or wake write no status on these exceptions, and on `BringUpCancelled.by == "delete"` do not set `active_environment_id`.
- `_delete_environment_instance_locked()` - DOWN operation with volume cleanup (`down -v`, run to its end), then folder and port. A failed `down`, or a container still found by name afterwards, raises `ContainerRemovalError` and keeps folder and port. `EnvironmentService.delete_environment` holds the lock in `cancel` mode (cancels a running bring-up or rebuild), stops a running container, then removes the instance; on `ContainerRemovalError` the row stays as `error` and the call answers 503, and `active_environment_id` is cleared only after the container is gone. `discard_instance(env_id, on_busy)` removes the leftovers of a row that is already gone (agent or account delete); `EnvironmentService.discard_deleted_environment` runs it in the background, never raises, and on failure retries after 5, 30, 120 and 600 s, then logs at ERROR naming the container (retries do not survive a backend restart)
- `_container_exists()` - Check if Docker container exists (stopped or running)
- `_sync_dynamic_data()` - Sync prompts and credentials to running environment
- `_setup_new_container()` - New containers only: forced `_ensure_workspace_setup(force=True, reason="new_container")`, then plugins and prompt-sync baseline
- `_ensure_workspace_setup(force, reason)` - Apply the workspace setup inputs. `force=False` (existing container that survived `up`; called by `start_environment` and `activate_suspended_environment`): compute the fingerprint (`workspace_setup.compute_setup_fingerprint`, off-loop), `adapter.read_setup_marker()`, return when equal, otherwise `adapter.clear_setup_marker()` and install. Steps apt → pip (each via `_run_setup_install_step`, cause `system_package_install_failed` / `package_install_failed`) → `_run_setup_script_step` (cause `setup_script_failed`; skipped, with a `skipped` action-log row, when apt or pip failed). `adapter.write_setup_marker(fingerprint)` only when all steps succeeded, then a `workspace_setup` success row
- `_update_environment_config(image_tag)` - Regenerate auth token (rotates `auth_token_hash`), write it atomically (tmp + `os.replace`) to `<instance_dir>/runtime_secrets/agent_auth_token` (dir 0700, file 0600), regenerate docker-compose.yml (with `${TEMPLATE_IMAGE_TAG}` substituted) and .env. The compose file mounts `runtime_secrets/` read-only at `/run/cinna-secrets` and sets `AGENT_AUTH_TOKEN_FILE`; the token is in neither compose env nor `.env`. Rootless Docker or userns-remap needs the agent container's user to be able to read the 0700 runtime_secrets directory.
- `_generate_compose_file(image_tag)` - Produce docker-compose.yml; substitutes `${TEMPLATE_IMAGE_TAG}` with the tag from `TemplateImageService`
- `_generate_auth_token(user_id, env_id, agent_id)` - Mint the scoped env JWT (`aud`/`token_type == "agent_env"`, `env_id`/`agent_id` claims, `sub` = owner id, TTL `AGENT_ENV_TOKEN_EXPIRE_DAYS`); caller stores `sha256(token)` on `auth_token_hash`
- Build vs delete: the build tail re-reads the environment row; if it was deleted mid-build, it runs compose down and removes the instance folder. An aborted build releases its port. A delete during a *rebuild* cancels the rebuild (see the environment lock).
- `_generate_env_file()` - Generate .env with AI credential auto-detection by prefix

**Constants**:
- `REBUILD_OVERWRITE_FILES = ["docker-compose.template.yml"]` — only the compose template is overwritten during rebuild
- `TEMPLATE_ONLY_FILES = {"Dockerfile", "pyproject.toml", "uv.lock"}` — excluded from per-env instance copy; owned by `TemplateImageService`

### TemplateImageService (`backend/app/services/environments/template_image_service.py`)

Manages one shared Docker image per template, tagged by a content hash of the build inputs. Exported as a module-level singleton (`template_image_service`) imported by `environment_lifecycle.py`.

- `ensure_template_image(env_name) -> str` — async; acquires per-template lock, computes tag, returns immediately on cache hit, otherwise runs `docker build` from the template directory; raises `FileNotFoundError` if template dir is absent, `RuntimeError` on build failure or when the build exceeds `BUILD_TIMEOUT_SECONDS` (30 minutes; the build process is killed)
- `compute_template_hash(env_name) -> str` — SHA-256 over `Dockerfile` + `pyproject.toml` + `uv.lock` (fixed order); returns first 12 hex characters; missing files contribute an empty-bytes sentinel
- `get_image_tag(env_name) -> str` — returns `cinna-agent-{env_name}:{hash12}` without building

**Tag format**: `cinna-agent-<env_name>:<sha256[:12]>` — e.g. `cinna-agent-python-env-advanced:a1b2c3d4e5f6`

**Concurrency**: one `asyncio.Lock` per template name; two concurrent calls for the same template serialize; the second caller finds the image already present and returns immediately without building.

**Image inspection**: uses Docker Python SDK (`docker.from_env().images.get(tag)`) via `asyncio.to_thread`; catches `docker.errors.ImageNotFound` to determine whether a build is needed.

**Build execution**: `asyncio.create_subprocess_exec` with command `docker build --tag <tag> <template_dir>`; build context is the template directory only (`backend/app/env-templates/<env_name>/`). <!-- nocheck -->

### DockerEnvironmentAdapter (`backend/app/services/environments/adapters/docker_adapter.py`)

- `initialize()` - Validates that `docker-compose.yml` exists in the instance directory; no longer runs `docker-compose build` (image is pre-built by `TemplateImageService`)
- `start()` - UP operation (`docker-compose up -d`), wait for health check. When `_has_stale_network()` finds a stopped container bound to a deleted `agent-bridge` id (main project `down`/`up` with no env running), it removes that container by id (no force) before `up`, which then creates a new one; see [Production Deployment](../../infrastructure/deployment.md)
- Compose commands (`_run_compose_command`) are bounded by `COMPOSE_TIMEOUT_SECONDS`; the process is terminated on timeout and on cancellation.
- `stop()` - STOP operation (`docker-compose stop`)
- `rebuild()` - DOWN + optional UP; no `docker-compose build` step (image is pre-built by `TemplateImageService`)
- `delete()` - DOWN with volumes (`docker-compose down -v --remove-orphans`); tolerates a missing `docker-compose.yml`
- `install_custom_packages(timeout=None)` - `uv pip install -r /app/workspace/workspace_requirements.txt`; presence and content are read from the host bind mount (`workspace_setup.read_setup_input`), so no exec runs when there is nothing to install
- `install_system_packages(timeout=None)` - `apt-get update && apt-get install -y --no-install-recommends <pkgs>` from `workspace_system_packages.txt`; one apt package per line (several per line allowed; `#` comments allowed, also inline after a space); each package is a plain name, optionally with `=version`, `:arch` or `/release`; any other token raises (the list is interpolated into `sh -c`)
- `read_setup_marker()` / `clear_setup_marker()` / `write_setup_marker(fp)` - The in-container marker (`cat` / `rm -f` / `mkdir -p` + `printf`); read returns None on any failure or malformed value, clear never raises, write raises on failure
- `run_workspace_setup_script(reason, timeout)` - `bash agent_env_setup.sh` under in-container `timeout --kill-after=10s`, output to `logs/agent_env_setup.log`, returns the tail as `CommandResult.stdout`; None when the script is absent
- `execute_command(command, timeout)` - Runs `timeout --kill-after=10s <timeout> sh -c <command>` in the container inside a worker thread (`asyncio.to_thread`), abandoned after `timeout + 30` s. Exit 124 = the in-container timeout fired; `CommandResult.exec_failed=True` = the exec itself could not run (container missing, Docker error, backstop fired)
- `install_system_packages()` - Install OS-level packages from `workspace_system_packages.txt` via `apt-get`
- `set_agent_prompts()` - Sync prompts via HTTP API to agent-env
- `set_credentials()` - Sync credentials via HTTP API to agent-env
- `get_container()` - Get Docker container object for existence check
- `get_workspace_tree()` - HTTP proxy to agent-env `/workspace/tree`
- `download_workspace_item()` - HTTP streaming proxy to agent-env `/workspace/download/{path}`
- `get_local_workspace_file_path(relative_path)` - Returns the absolute local filesystem path for a workspace file, or None if not found or unsafe. Rejects `..` and absolute paths. Resolves symlinks and validates the result stays within `{env_dir}/app/workspace/`. (`LocalFilesAccessInterface` implementation)
- `list_local_workspace_files(subfolder)` - Lists files under `{env_dir}/app/workspace/{subfolder}/` recursively. Returns sorted relative paths from the subfolder root. (`LocalFilesAccessInterface` implementation)

### EnvironmentSuspensionScheduler (`backend/app/services/environments/environment_suspension_scheduler.py`)

- `start_scheduler()` - Initialize APScheduler background job (10-minute interval)
- `shutdown_scheduler()` - Clean shutdown
- `run_suspension_check()` - Check all running environments against inactivity thresholds
- `is_due_for_suspension(agent, env)` - The eligibility rule, shared with the CLI sync grace period (`SyncActivityTracker`). Returns False while `is_sync_warm` or `use_holds.is_held` (a CLI exec or transfer). The pre-suspend bundle update runs under `use_holds.claim_suspend(automatic=True)`; `suspend_environment(still_due=...)` claims again, refreshes the row and rechecks, so a request that began meanwhile is not cut off. See [Cinna CLI Integration — use holds](../../application/cinna_cli_integration/cinna_cli_integration_tech.md#use-holds)

### EnvironmentStatusScheduler (`backend/app/services/environments/environment_status_scheduler.py`)

- `start_scheduler()` - Initialize APScheduler background job (10-minute interval)
- `shutdown_scheduler()` - Clean shutdown
- `run_status_check()` - Check all running environments via health check; mark crashed ones as `error`
- `_check_environment_statuses()` - Async implementation: queries running envs, calls `health_check()` + `get_status()`, updates `last_health_check`, emits `ENVIRONMENT_STATUS_CHANGED` event on failure

### EventService (`backend/app/services/events/event_service.py`)

- `is_user_online(user_id)` - Check active WebSocket connections
- `agent_usage_intent` handler - Delegates to `register_usage_intent()` in `services/environments/usage_intent.py` (shared with the REST route); updates `last_activity_at`, triggers background activation if suspended

### AgentEnvService (inside container: `core/server/agent_env_service.py`)

- `get_agent_prompts()` - Read WORKFLOW_PROMPT.md and ENTRYPOINT_PROMPT.md
- `update_agent_prompts()` - Write prompts to workspace/docs/
- `validate_workspace()` - Verify workspace exists and is writable
- `validate_workspace_path()` - Security: prevent directory traversal, validate symlinks

### SDKManager (inside container: `core/server/sdk_manager.py`)

- `send_message_stream()` - Route to appropriate adapter based on ENV config, convert SDKEvent to dict
- `_get_adapter(mode)` - Select adapter from `SDK_ADAPTER_{MODE}` environment variable

## Frontend Components

### AgentEnvironmentsTab (`frontend/src/components/Agents/AgentEnvironmentsTab.tsx`)

- Inactivity period selector (Select dropdown)
- Environment list with cards

### AddEnvironment (`frontend/src/components/Environments/AddEnvironment.tsx`)

- Environment template selector (Python / General Purpose)
- SDK selectors for conversation and building modes
- AI credential configuration (default or custom)

### EnvironmentCard (`frontend/src/components/Environments/EnvironmentCard.tsx`)

- Template badge (Python / General Purpose) alongside SDK badges
- Active + Running → "Suspend" button (Pause icon)
- Inactive → "Delete" button
- Rebuild button for all environments

### Session UI (`frontend/src/routes/_layout/session/$sessionId.tsx`)

- `isEnvActivating` state tracks in-flight activation (`activating` / `starting` / `rebuilding`) → "Activating..." button with spinner
- `isEnvSuspended` state tracks genuinely suspended/stopped env → "Suspended" muted static button (tooltip: "will wake on next message")
- Running → normal "App" button
- Both states cleared when status becomes `running`; `isEnvSuspended` set on `suspended`/`stopped`; `isEnvActivating` set on `rebuilding`/`activating`/`starting`
- Usage intent sent once via `EnvironmentsService.registerEnvironmentUsageIntent()` (REST) rather than WS emit; guard reset on failure for retry
- WebSocket event listeners: `ENVIRONMENT_ACTIVATING`, `ENVIRONMENT_ACTIVATED`, `ENVIRONMENT_ACTIVATION_FAILED`, `ENVIRONMENT_SUSPENDED`, `ENVIRONMENT_STATUS_CHANGED`

### EnvironmentPanel (`frontend/src/components/Environment/EnvironmentPanel.tsx`)

- Workspace file browser with tree view
- React Query with 5-second cache, conditional fetching (panel open + env ID available)
- Download via Axios interceptor with blob handling

## Configuration

### Environment Variables (inside Docker container)

**Required**:
- `ENV_ID` - Environment UUID
- `AGENT_ID` - Agent UUID
- `CLAUDE_CODE_WORKSPACE` - Path to workspace (`/app/workspace`)
- `AGENT_AUTH_TOKEN_FILE` - path of the mounted token file (`/run/cinna-secrets/agent_auth_token`); the core reads the JWT from it at use time

**AI Credentials** (one set, auto-detected by prefix):
- `ANTHROPIC_API_KEY` - Set when credential prefix is `sk-ant-api*`
- `CLAUDE_CODE_OAUTH_TOKEN` - Set when credential prefix is `sk-ant-oat*`

**SDK Adapter Configuration**:
- `SDK_ADAPTER_BUILDING` - Adapter ID for building mode (default: `claude-code/anthropic`)
- `SDK_ADAPTER_CONVERSATION` - Adapter ID for conversation mode (default: `claude-code/anthropic`)
- Adapter ID format: `<adapter-type>/<provider>` (e.g., `claude-code/minimax`, `opencode/openai`)

**Optional**:
- `CLAUDE_CODE_PERMISSION_MODE` - Permission mode for SDK (default: `acceptEdits`)
- `DUMP_LLM_SESSION` - Enable session logging (`true`/`false`)
- `ENV_NAME` - Human-readable environment name
- `PYTHONPATH` - Set to `/app` for imports

### Docker Configuration

Each template has its own Dockerfile and docker-compose template. Both share the same build structure:

**Dockerfile** (`backend/app/env-templates/<template>/Dockerfile`): <!-- nocheck -->
- Base image: `python:3.11-slim` (python-env-advanced) or `python:3.11-bookworm` (general-env)
- Installs system deps (curl, git, Node.js for Claude Code)
- Installs uv package manager and Claude Code CLI globally
- Copies `pyproject.toml`, installs template dependencies
- Does NOT copy `app/core` — core is bind-mounted read-only at container runtime
- CMD: `fastapi run core/main.py`

**docker-compose.template.yml** (`backend/app/env-templates/<template>/docker-compose.template.yml`): <!-- nocheck -->
- No `build:` block — image is pre-built by `TemplateImageService` and referenced by tag
- Volume mounts: `core:/app/core:ro` (read-only), `workspace:/app/workspace` (read-write)
- Networks: only `agent-bridge` (external, owned by the main compose project and shared with the backend); no template defines a per-environment network
- Variables substituted: `${ENV_ID}`, `${AGENT_ID}`, `${AGENT_PORT}`, `${TEMPLATE_IMAGE_TAG}`

### Rebuild Overwrite Files

Infrastructure files overwritten from template during rebuild (defined in `REBUILD_OVERWRITE_FILES` in `environment_lifecycle.py`):
- `docker-compose.template.yml`

`Dockerfile`, `pyproject.toml`, and `uv.lock` are no longer overwritten during rebuild — they are not present in per-env instance dirs. Image rebuild is triggered automatically by `TemplateImageService` when their content hash changes.

### Shared Core Directory

The `app/core/` directory is maintained in a single shared location (`backend/app/env-templates/app_core_base/core/`) and is:
- Copied into environment instances during creation (overlaid after template-specific files)
- Used as the source during rebuild (replaces the instance's `app/core/` entirely)
- Defined by `APP_CORE_BASE_DIR_NAME` constant in `backend/app/services/environments/environment_lifecycle.py`

### Agent-Level Settings

- `inactivity_period_limit` on `Agent` model - Updated via `PUT /api/v1/agents/{id}` (`AgentUpdate` schema)
- UI: Select dropdown in Agent Config → Environments tab

## Security

### JWT Authentication

- All agent-env HTTP endpoints require `Authorization: Bearer {token}` header
- Token: **scoped, audience-restricted JWT** bound to one `(env_id, agent_id, owner_id)` triple (`token_type`/`aud == "agent_env"`), signed with `settings.SECRET_KEY` (HS256), TTL `AGENT_ENV_TOKEN_EXPIRE_DAYS` (default 365). `sub` is still the owner id (HMAC role + owner resolution), but it is **rejected by `get_current_user`** so it cannot impersonate the owner on general routes — container→backend callbacks authenticate only via the scoped `AgentEnvContextDep`. See [Agent Environment Core](../agent_environment_core/agent_environment_core_tech.md#jwt-authentication-scoped-env-token) for the full scoping model.
- Regenerated on every rebuild and start operation; `sha256(token)` stored on `agent_environment.auth_token_hash` as the immediate revocation anchor
- Stored in `environment.config["auth_token"]` and `.env` file

### Session Context HMAC Verification

- Backend signs `session_context` with `AGENT_AUTH_TOKEN` using HMAC-SHA256 before sending
- Agent-env verifies signature before storing context - forged context rejected
- Canonical JSON (`sort_keys=True, separators=(',',':')`) for deterministic signing
- Per-session context store keyed by `backend_session_id` supports parallel sessions
- Cleanup: explicit on stream end + TTL-based (24h) fallback
- Signing module: `backend/app/services/sessions/session_context_signer.py`

### Workspace Isolation

- Agent operates in `/app/workspace` only
- `/app/core` mounted read-only (`:ro`) - LLM cannot modify server code or HMAC verification logic
- `AgentEnvService.validate_workspace_path()` prevents directory traversal: rejects absolute paths, `..` references, validates symlinks stay within workspace boundary

### Credential Security

- API keys stored in `/app/workspace/credentials/` (encrypted)
- Not logged or exposed in responses
- Agent can read but frontend cannot access directly

### Backend Proxy Authorization

- Workspace proxy endpoints (`/api/v1/environments/{env_id}/workspace/*`) require user to own the agent
- Environment must be running for proxy requests to succeed
- Streaming downloads: 64KB chunks, no buffering, direct proxy from agent-env to client

## WebSocket Events

| Event | Direction | Purpose |
|-------|-----------|---------|
| `ENVIRONMENT_ACTIVATING` | Backend → Frontend | Activation started |
| `ENVIRONMENT_ACTIVATED` | Backend → Frontend | Activation successful, ready for use |
| `ENVIRONMENT_ACTIVATION_FAILED` | Backend → Frontend | Activation failed |
| `ENVIRONMENT_SUSPENDED` | Backend → Frontend | Environment suspended |
| `ENVIRONMENT_STATUS_CHANGED` | Backend → Frontend | Environment status changed (e.g., health check detected crash → error) |
| `agent_usage_intent` | Frontend → Backend | Legacy WS fallback; delegates to `register_usage_intent()`. Frontend now uses `POST /environments/{id}/usage-intent` (REST) as the primary path |

Event types defined in `backend/app/models/events/event.py`

### Background Activation

Activation of a suspended environment runs as an asyncio task (`create_task_with_error_logging` in `register_usage_intent()`), so the Socket.IO event loop is not blocked while Docker operations run.

## Workspace Setup (`workspace_setup.py`)

`backend/app/services/environments/workspace_setup.py` is the only place the setup constants live (pure, no DB): file names `workspace_system_packages.txt`, `workspace_requirements.txt`, `agent_env_setup.sh` (`SETUP_INPUT_FILES`, in step order), `SETUP_PROTOCOL_VERSION` (bump whenever the install commands change meaning), `SETUP_MARKER_PATH` (`/var/lib/cinna/workspace_setup.fingerprint`, 64 lowercase hex, no newline), `SETUP_LOG_REL` (`logs/agent_env_setup.log`, written inside the container only), `SETUP_REASONS`, `OUTPUT_TAIL_BYTES` (64 KiB).

- `compute_setup_fingerprint(workspace_dir)` - composite sha256 over the protocol version and each file's sha256 (or `absent`); the image tag is not an input (a new image recreates the container, which forces setup).
- `setup_input_present()` / `read_setup_input(max_bytes)` - same presence rules: a top-level symlink, directory, FIFO or anything resolving outside the workspace counts as absent; opened `O_NOFOLLOW | O_NONBLOCK` and re-checked with `fstat`. Files over 1 MiB raise.
- `tail_output(text, script=False)` - last 64 KiB with a truncation marker.

Setting: `WORKSPACE_SETUP_STEP_TIMEOUT_SECONDS` (default 480, min 30, `core/config.py`) caps each step; it must stay under `STATUS_REPAIR_ENV_ACTIVATING_MAX_AGE_MINUTES` because progress is touched between steps. Script exit 124 summarises as "timed out after N s", exit 137 as "timed out or was killed (exit 137) after N s". Action-log actions: `system_package_install`, `package_install`, `workspace_setup_script`, `workspace_setup`. Classification needs no change: a new top-level file is bundle-owned and carried by ENV_MIGRATION through the denylist design. Frontend: one label in `EnvironmentCriticalBadge.tsx` `CAUSE_LABELS` (`setup_script_failed`).
