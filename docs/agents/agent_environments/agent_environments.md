---
feature: agent_environments
domain: agents
one_liner: "Provides the isolated Docker container runtime each agent executes in, split into a system layer and a user-workspace layer so platform updates never destroy user work."
docs:
  tech: agent_environments_tech.md
  multi-image: agent_multi_image_environments.md
  credential rebuild: affected_environments_rebuild.md
  sdk session persistence: sdk_session_persistence.md
---
# Agent Environments

## Purpose

Provide isolated Docker container runtimes where AI agents execute tasks, with a two-layer architecture that separates system code from user data so system updates never destroy user work.

## Core Concepts

### Two-Layer Architecture

Each agent environment is a Docker container with two distinct layers:

- **Core Layer** (`/app/core/`) - System code (FastAPI server, SDK adapters, API routes). Shared across all environment templates via `app_core_base`. Mounted read-only into every container at runtime — not baked into the image. Immutable at runtime. Updated only via rebuild
- **Workspace Layer** (`/app/workspace/`) - User-generated content (scripts, files, credentials, databases, logs, knowledge base). Mounted as a Docker volume. Persists across all lifecycle operations (restarts, rebuilds, suspensions)
- **Template Files** (`/app/`) - Static configuration files copied during initialization (e.g., `BUILDING_AGENT.md`). Not updated during rebuilds

### Why Separation Matters

**Problem**: Updating system code (bug fixes, new features) previously required destroying and recreating environments, losing all user work.

**Solution**: System updates only affect the core layer; workspace remains untouched. Users keep their scripts, files, credentials, and databases through any number of system updates.

### Environment Modes

- **Building Mode** - Agent uses Claude Sonnet for development tasks: creating scripts, configuring integrations, updating documentation
- **Conversation Mode** - Agent uses Claude Haiku for executing pre-built workflows: processing tasks, generating reports, interacting with APIs

### Multi-Image Templates

The platform supports multiple Docker base images for different agent use cases. The template is selected when creating an environment and determines the base OS, pre-installed tooling, and image size. See [Multi-Image Environments](./agent_multi_image_environments.md) for details on available templates and selection guidance.

### Four-Layer Dependencies

- **Template dependencies** (`pyproject.toml`) - System-level Python packages baked into the Docker image. Updated via rebuild
- **Workspace Python dependencies** (`workspace_requirements.txt`) - Integration-specific Python packages installed by the agent. Persist across rebuilds; installed on every new container and on the next start or resume after a change
- **Workspace system packages** (`workspace_system_packages.txt`) - OS-level packages (e.g., ffmpeg, imagemagick) installed via `apt-get`. Persist across rebuilds; installed on every new container and on the next start or resume after a change. Available in both templates but most useful with the `general-env` template which has the full Debian package ecosystem
- **Workspace setup script** (`agent_env_setup.sh`) - Post-install steps pip and apt cannot express (e.g. `python -m playwright install --with-deps chromium`). Runs as root with `bash` in `/app/workspace`, output to `logs/agent_env_setup.log`. Must be idempotent (it re-runs often), must not edit the three files or need credentials or plugins; the building agent is told to start it with `set -euo pipefail`

The three workspace files sit at the top of `/app/workspace/` and are applied in this order: apt packages, then pip packages, then the script. The script is skipped when the apt or pip step failed. They run on every new container (create, rebuild, bundle install) and, on an existing container, on the next start or resume after any of the three files changed (see [Workspace setup](#workspace-setup-on-start-and-resume)). The auth token is delivered as a read-only file rather than compose env, so a plain stop → start or suspend → activate keeps the container and the marker: an unchanged start costs one exec. The container is recreated only on rebuild, image change, or other compose/env changes (AI keys, models), and setup then runs again (reason `new_container`). Rebuild always re-runs setup.

## User Stories / Flows

### 1. Environment Creation

1. User creates a new agent
2. System copies the environment template to an instance directory (excludes `Dockerfile`, `pyproject.toml`, `uv.lock` — those stay in the template directory)
3. Shared template image built (or reused from cache) by `TemplateImageService`; tag injected into generated compose file
4. Instance-specific configuration files generated (docker-compose.yml, .env, auth tokens)
5. Environment is in `stopped` state, ready to start

### 2. Environment Start

1. User opens a session or sends a message
2. System checks if a Docker container already exists
3. Configuration files regenerated (fresh auth token written to a read-only mounted token file, AI credentials resolved). The token is not in the compose file, so the existing container is kept; it is recreated only when the image or its env config changes (rebuild, new image version, AI keys/models)
4. Docker container started (`docker-compose up`)
5. If **new container**: run the workspace setup (apt → pip → `agent_env_setup.sh`). If the container id is unchanged across `up`: re-run only when the setup fingerprint differs from the marker. If `up` replaced the container (id changed or unknown; rebuild, image or env-config change): forced setup, reason `new_container`, no marker read
6. **Always**: Sync dynamic data (agent prompts to `workspace/docs/`, credentials)
7. Environment status set to `running`
8. `ENVIRONMENT_ACTIVATED` event emitted to process any pending sessions

### 3. Environment Rebuild

1. User triggers rebuild (or admin pushes system update)
2. Status set to `rebuilding` and held there for the entire operation; if running, the container is stopped first **without** flipping the status to `stopped` (so a status poll mid-rebuild never shows the env as down)
3. Old container removed completely (`docker-compose down`)
4. Shared template image rebuilt (or reused from cache) by `TemplateImageService`; tag injected into regenerated compose file
5. Compose template overwritten from template dir; old core directory deleted, fresh core copied from shared `app_core_base`
6. Knowledge base files synced from template (add/update only, no deletions)
7. If was running: new container started with full setup (packages + dynamic data)
8. Environment returns to previous state: `running` (with `ENVIRONMENT_ACTIVATED`) if it was running, `suspended` stays `suspended`, otherwise `stopped`

A rebuild you start while the environment is still starting cancels that start and ends with the environment running. If another rebuild is already running, the request is refused (409).

### 4. Environment Suspension (Automatic)

1. Scheduler runs every 10 minutes, checks all `running` environments
2. For each environment, checks against agent's configured inactivity threshold
3. If inactive beyond threshold AND (user is offline OR environment is not the active one):
   - Status set to `suspended` first, then the container is stopped but NOT removed (`docker-compose stop`)
   - `ENVIRONMENT_SUSPENDED` WebSocket event sent to user

### 5. Environment Activation (From Suspended)

1. User opens a session or sends a message to a suspended environment
2. `ENVIRONMENT_ACTIVATING` event emitted, status set to `activating`
3. Configuration files regenerated (fresh auth token)
4. Existing stopped container started (`docker-compose up`) - no rebuild. If the shared `agent-bridge` network was deleted and recreated meanwhile (`docker compose down` of the backend with no environment running), the container is recreated instead; see [Production Deployment](../../infrastructure/deployment.md)
5. Same container id before and after `up`: re-run only when the setup fingerprint differs from the marker (one `cat` exec when unchanged). Container replaced by `up` (image or env-config change; the rotated token alone does not replace it): forced setup, reason `new_container`
6. **Only sync** dynamic data (prompts and credentials)
7. Status set to `running`, `ENVIRONMENT_ACTIVATED` event emitted
8. Typical activation time: < 10 seconds

### 6. Manual Suspension

1. User clicks "Suspend" button on environment card
2. Confirmation dialog shown
3. Same process as automatic suspension, except that it cancels a start in progress instead of waiting for it (see [Concurrent Operations](#concurrent-operations))

### 7. Environment Health Monitoring (Automatic)

1. Scheduler runs every 10 minutes, checks all environments with `status == "running"`
2. For each environment, calls health check endpoint on the Docker container
3. If health check returns unhealthy, performs a second check on container status to guard against transient issues
4. If container is confirmed down (not just slow):
   - Status set to `error`
   - `status_message` set to describe the failure
   - `ENVIRONMENT_STATUS_CHANGED` WebSocket event sent to owner
5. `last_health_check` timestamp updated for every checked environment regardless of outcome

### Workspace Setup on Start and Resume

- **Fingerprint**: sha256 over the byte content of `workspace_system_packages.txt`, `workspace_requirements.txt` and `agent_env_setup.sh` plus a protocol version. Any byte edit (including a comment) changes it. A missing file counts as absent; so does a top-level symlink, directory or FIFO (the workspace is agent-controlled, the backend must not read host files through it).
- **Replacement detection**: the lifecycle reads the container id before and after `up` (`get_container_id`); a changed or unknown id forces setup (`new_container`) and skips plugin and prompt reconcile (plugins live under the workspace, nothing is lost). Replacement is the safety net for real recreations; a plain start or resume keeps the container because the rotated token lives in a mounted file (see [tech](./agent_environments_tech.md)).
- **Marker**: `/var/lib/cinna/workspace_setup.fingerprint` inside the container. It dies with the container, so a recreated container always runs setup. It survives plain stop/start and suspend/resume, because those keep the container. It means "the last run with exactly these inputs fully succeeded": it is cleared before an existing container's setup re-run starts installing, and written only after every step succeeded or had nothing to do.
- **Failure**: apt and pip each run regardless of the other; a failed step on a live container puts the environment in [critical state](./agent_env_critical_state.md) (cause per step) and the next start retries. A failed re-run leaves the previously installed packages in place (`uv` resolves all-or-nothing).
- **First start after deploy**: containers created before this feature have no marker, so each runs one full install on its first start.
- **Script context**: root, cwd `/app/workspace`, env `CINNA_SETUP_REASON=new_container|files_changed`, `CINNA_WORKSPACE=/app/workspace`, `DEBIAN_FRONTEND=noninteractive`. Each step is capped at `WORKSPACE_SETUP_STEP_TIMEOUT_SECONDS` (480 s).
- **Output**: the last 64 KiB of each step goes into the environment action-log row (success and error); the script's full log is `logs/agent_env_setup.log` in the workspace.
- **Trust**: no approval gate. A publisher can already run code as root in a consumer's container through pip sdists and apt maintainer scripts; every setup run is recorded in the action log.

## Business Rules

### Environment Status Lifecycle

```
creating → building → stopped ──→ starting → running
                                                │
                                    running ←── ┤
                                                │
                        rebuild ← running/stopped
                        rebuilding → running/stopped
                                                │
                               running → suspended
                          suspended → activating → running
                                                │
                                     Any → error
                                     Any → deprecated
```

**Status values**: `stopped`, `creating`, `building`, `initializing`, `starting`, `running`, `rebuilding`, `suspended`, `activating`, `error`, `deprecated`

**Status stability during rebuild**: the persisted status stays `rebuilding` from the first step until the env is back up. The internal container-stop step does not write `stopped` — otherwise the ~30s rebuild window would persist a `stopped` status that the frontend's fallback poll (every 10s) could catch and surface as a spurious "stopped → running" flicker. Only the terminal transition writes the real end state (`running`/`stopped`).

### Inactivity Period Configuration

Each agent has a configurable inactivity threshold (agent-level setting, not per-environment):

| Setting | Behavior |
|---------|----------|
| `None` (default) | Suspend after 10 minutes of inactivity |
| `"2_days"` | Suspend after 2 days |
| `"1_week"` | Suspend after 1 week |
| `"1_month"` | Suspend after 30 days |
| `"always_on"` | Never auto-suspend |

### Suspension Criteria (ALL must be true)

1. Environment status is `running`
2. Agent's `inactivity_period_limit` is not `"always_on"`
3. Last activity exceeds the agent's configured threshold
4. EITHER: user is offline (no active WebSocket) OR environment is not the active one for its agent
5. `sync_active` is `false` — an active CLI sync WebSocket keeps the environment warm, until the tunnel has had no data for `CLI_SYNC_IDLE_TIMEOUT_SECONDS` (default 15 minutes; a CLI that can pause is then disconnected). When the last sync WebSocket disconnects, a grace period (default 5 minutes) starts; only after that elapses without a new connection or session does the environment become a suspension candidate. See [Cinna CLI Integration](../../application/cinna_cli_integration/cinna_cli_integration.md)
6. No attached environment console — an open Logs or Terminal console marks the environment warm via `EnvConsoleActivityTracker.is_console_warm()`. Normal inactivity rules resume once the last console detaches. See [Agent Environment Console](./agent_env_console.md)
7. No chat session is streaming on the environment or waiting for it to come up
8. Not in use by a CLI command — a running `cinna exec` or a workspace transfer holds the environment (`use_holds`). An automatic suspend that finds a hold does nothing and writes no audit row. A user's own Suspend ignores holds, and a CLI request that was waiting for the environment then fails instead of waking it again

### Activity Tracking

`last_activity_at` timestamp updated when:
- User sends a message to the environment
- User opens a session with the environment
- The agent's [Agent API](../agent_api/agent_api.md) is called, and about once a minute while a response is still streaming data
- User sends a message to an environment that is already running
- Owner/admin start, restart and rebuild (when the environment ends `running`) stamp it to now (`EnvironmentService._bump_activity_after_manual_op`), so the idle check does not suspend a just-started environment
- Frontend calls `POST /environments/{id}/usage-intent` REST endpoint (primary path — works even when WebSocket is disconnected); the `agent_usage_intent` WebSocket event is a legacy fallback that delegates to the same service function

### Data Preservation Rules

**Always preserved** (across all operations including rebuild):
- All workspace data (scripts, files, docs, credentials, databases, logs)
- App Data (`app-data/storage/`, `app-data/uploads/`, `app-data/cache/`) — persistent per-user, per-bundle volume; survives uninstall
- User-created knowledge files (not in template)
- Workspace dependencies (`workspace_requirements.txt`)
- Setup script (`agent_env_setup.sh`)
- System packages (`workspace_system_packages.txt`)
- Docker volumes
- Environment configuration and agent prompts

**Replaced on apply-update** (bundle-owned folders):
- `scripts/`, `docs/`, `knowledge/`, `files/`, `workspace_requirements.txt`, `workspace_system_packages.txt`, `agent_env_setup.sh` (pruned when the new snapshot lacks it) — replaced from the new bundle revision snapshot; `app-data/` and `credentials/` are never touched

**Updated during rebuild**:
- Docker compose template (overwritten from template dir)
- Core server code (all modules, replaced from `app_core_base`)
- Template image (rebuilt by `TemplateImageService` if build inputs changed)
- Knowledge base files from template (add/update only, never delete)

### Docker Operations Mapping

| Operation | Docker Command | Container Effect |
|-----------|---------------|-----------------|
| **Start/Activate** (UP) | `docker-compose up` | Creates or starts the container; replaces it only when its compose config changed (image, AI keys/models); the rotated auth token lives in a mounted file and does not |
| **Stop/Suspend** (STOP) | `docker-compose stop` | Stops container, keeps it intact |
| **Rebuild** (DOWN → UP) | `docker-compose down` then `up` | Removes container completely, new one created; image built/reused by `TemplateImageService` before compose runs |
| **Delete** (DOWN -v) | `docker-compose down -v` | Removes container and volumes |

Deleting an environment **detaches** its sessions (sets `session.environment_id = NULL`) rather than deleting them. On the next message the session auto-rebinds to the agent's current active environment — see [Detaching and Rebinding](../../application/agent_sessions/agent_sessions.md#detaching-and-rebinding) in the Agent Sessions docs.

### Concurrent Operations

Only one lifecycle operation runs on an environment at a time: start, wake, stop, suspend, restart, rebuild, delete, creation, bundle update, git pull and status repair take turns. A request that only needs a running environment uses the one a first request brought up instead of starting it again.

**Your own Stop, Suspend, Restart, Rebuild and Delete go first.** If the environment is still starting (or waking, restarting or rebuilding), they cancel that and take over; the cancelled start leaves the environment `stopped`, with no error shown. Messages sent meanwhile are not lost: after a Stop or Suspend they bring the environment up again. What the request does next:
- Stop, Suspend and Delete also cancel start requests that were still queued, so nothing brings the environment back up behind them.
- Restart and Rebuild leave queued starts waiting and serve them with their own result. A Rebuild that cancelled a start leaves the environment running.
- The request is refused with **409** if the environment is being created, if a Restart or Rebuild meets a running rebuild or a switch to this environment that has not copied the workspace yet, if a bundle update or git pull is in progress and does not end within about a minute, or if the cancelled operation does not unwind within about six minutes. Try again later. Delete during creation goes ahead, and the build cleans up after itself. A Reconfigure answered with 409 has already saved its settings.
- Delete answers **409** while the environment holds work that a switch has not yet copied to the agent's new active environment.
- Delete answers **503** when the container could not be removed. The environment then stays, as `error`, and is still the agent's active one; delete again once Docker works. Deleting an agent or account does not stop for this: the container is removed in the background, retried for about 10 minutes, then reported in the log.

**Automatic work gives way.** The idle suspension, status repair, scheduled updates and similar jobs skip a busy environment and try again on their next run, and the idle suspension also skips one that has a start waiting or a chat in use. Work that must happen (a wake for a new message, a restart to apply changes) waits its turn, for up to two hours.

### Container Setup Logic

- **New container** (first start or after rebuild): Install workspace Python packages + system packages + sync dynamic data
- **Surviving container** (restart or activation where `up` kept the container): only the fingerprint check, then sync dynamic data (prompts, credentials)
- **Replaced container** (today's normal case, see [Workspace setup](#workspace-setup-on-start-and-resume)): treated as new, full setup

### AI Credential Resolution

1. If `conversation_ai_credential_id` or `building_ai_credential_id` set on environment → use those credentials only (supports owned and shared credentials via `AICredentialShare`)
2. If no credentials assigned → fall back to user's default profile credentials
3. Anthropic credential type auto-detected by prefix: `sk-ant-api*` → API key, `sk-ant-oat*` → OAuth token

## Architecture Overview

```
User → Frontend → Backend API → Environment Lifecycle Manager → Docker Adapter → Docker Container
                                        │                                            │
                                        ├── Configuration Generator                  ├── /app/core/ (system code, read-only)
                                        ├── Credential Resolver                      ├── /app/workspace/ (user data, read-write)
                                        ├── Suspension Scheduler                     └── FastAPI Server → SDK Adapters → AI Provider
                                        └── Status Scheduler (health checks)
```

## Integration Points

- **[Agent Environment Console](./agent_env_console.md)** - Live log tailing and interactive web terminal (PTY shell) surfaced per environment card; console keep-warm gates auto-suspension; full SecurityEvent audit on terminal open/close
- **[Agent Sessions](../../application/agent_sessions/agent_sessions.md)** - Sessions connect users to environments; environment must be running for message streaming; `ENVIRONMENT_ACTIVATED` event triggers processing of pending sessions
- **[Agent Prompts](../agent_prompts/agent_prompts.md)** - Prompts synced to `workspace/docs/` on every start; building mode reads comprehensive prompt set, conversation mode reads workflow prompt
- **[Session Recovery](../agent_commands/session_recovery_command.md)** - SDK session IDs stored for resumption after container restarts; recovery handles lost connections after rebuilds
- **[Multi SDK](../agent_environment_core/multi_sdk.md)** - Environment adapter configuration determines which SDK (Claude, OpenAI, etc.) is used per mode
- **[Agent Environment Data Management](../agent_environment_data_management/agent_environment_data_management.md)** - Workspace data cloning, syncing, and file transfer operations between environments
- **[Credential Management](../agent_credentials/agent_credentials.md)** - Credentials synced to `workspace/credentials/` on environment start
- **[AI Credentials](../../application/ai_credentials/ai_credentials.md)** - AI provider keys resolved and injected as environment variables
- **[Affected Environments Rebuild](./affected_environments_rebuild.md)** - Credential-triggered rebuild flow: how environments are detected and rebuilt after AI credential changes
- **[File Upload](../agent_file_management/agent_file_management.md)** - Files uploaded to backend transferred into workspace via Docker adapter
- **[Event Bus](../../application/realtime_events/event_bus_system.md)** - WebSocket events for environment status changes (activating, activated, suspended, error)
- **[Knowledge Management](../../application/knowledge_sources/knowledge_sources.md)** - Knowledge base files in `workspace/knowledge/` synced from template during rebuild
- **[Environment Audit Log](./agent_env_audit_log.md)** - Every lifecycle operation writes an audit row; callers set `env_action_context` so the row records who or what triggered it
- **[Multi-Image Environments](./agent_multi_image_environments.md)** - Template selection guidance: `python-env-advanced` (lightweight) vs `general-env` (full Debian with system package support)

