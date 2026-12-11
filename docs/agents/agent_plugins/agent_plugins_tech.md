# Agent Plugins — Technical Reference

## File Locations

**Backend**
- `backend/app/models/plugins/llm_plugin.py` — All database models and API schemas (`LLMPluginMarketplace`, `LLMPluginMarketplacePlugin`, `AgentPluginLink`, `PluginSource`, `PluginInstallResult`, `PluginSyncResponse`, `EnvironmentSyncStatus`)
- `backend/app/services/plugins/llm_plugin_service.py` — Main business logic service (`build_plugin_manifest`, `sync_plugins_to_agent_environments`, marketplace CRUD + sync)
- `backend/app/services/plugins/plugin_credential_slots.py` — slot helpers (they also carry an `api_token` slot's `auth`/`fields`; see [API Token Credentials tech](../agent_credentials/api_token_credentials_tech.md)) used by install/upgrade/uninstall and the directory (`merged_credential_slots`, `slots_to_specs`, `resolve_oauth_app`); details in [plugin_marketplaces_tech](../../application/plugin_marketplaces/plugin_marketplaces_tech.md)
- `backend/app/services/credentials/oauth_app_match.py` — the OAuth app match rule used for the matched app on install rows
- `backend/app/services/bundles/plugin_sync.py` — Bundle plugin snapshot/merge helpers (`snapshot_plugin_specs`, `materialise`, `merge`)
- `backend/app/services/bundles/publish_service.py` — `_collect_plugin_specs`, `_copy_plugins_tree` (bundle snapshot)
- `backend/app/services/bundles/install_service.py` — `_materialise_plugin_links` (bundle install), `apply_update` merge wiring
- `backend/app/services/environments/workspace_copy.py` — `_seed_plugins_tree` (overlay snapshot plugins onto consumer workspace)
- `backend/app/services/knowledge/git_operations.py` — Git clone/pull shared utilities (used by marketplace sync)
- `backend/app/services/environments/environment_lifecycle.py` — `_sync_plugins_to_environment`, `_surface_plugin_failures`, `_setup_new_container` wiring
- `backend/app/services/environments/adapters/docker_adapter.py` — `set_plugins(manifest)` — HTTP transport to agent-env `/config/plugins`
- `backend/app/services/notifications/notification_catalog.py` — `NotificationType.PLUGIN_SYNC_FAILED` entry
- `backend/app/api/routes/llm_plugins.py` — All API endpoints
- `backend/app/api/routes/plugin_needs.py` — the Finish setup checklist routes (`/agents/{agent_id}/plugin-needs`)
- `backend/app/models/plugins/plugin_needs.py` — wire shapes of the checklist (no tables)
- `backend/app/services/plugins/plugin_needs_service.py` — `PluginNeedsService`: `refresh`, `checklist`, `plugin`, `bind_repository`, `allow_again`, `require_owner`
- `backend/app/services/plugins/plugin_repositories.py` — database-only reading of needs and bindings: `link_needs`, `freeze_needs`, `link_repositories`, `agent_repositories`, `declares_repositories`, `repository_grant`, `standing_of`
- `backend/app/models/plugins/plugin_mcp_connection.py` — `PluginMcpConnection` (table `plugin_mcp_connection`, migration `a6d1c83e5b27`)
- `backend/app/services/plugins/plugin_mcp_service.py` — `PluginMcpService` (`managed_url`, `start_sign_in`, `sign_out`, `on_signed_in`), `state_of`, `checklist_rows`, probe refresh; `mcp_enabled()` reads `PLUGIN_MCP_ENABLED`
- `backend/app/services/plugins/plugin_mcp_proxy.py` — the proxy's rules: `find_target`, `PluginMcpExchange`, `ProxyRefusal`; the owner-run gate (`run_gate`), limits, and the cut of open streams
- `backend/app/api/routes/plugin_mcp_proxy.py` — `ANY /agent/plugin-mcp/{link_id}/{server}` for environments
- `backend/app/env-templates/app_core_base/core/server/plugin_mcp.py` — the relay inside the container; `plugin_staging.py` — staged plugin copies
- `backend/app/services/plugins/plugin_mcp_tokens.py` — `PluginMcpTokenService.get_access` / `replace_refused`: token refresh under a database claim, no connection held while the server is asked
- `backend/app/services/plugins/plugin_mcp_credentials.py` — `plugin_sign_in_ids()`, `is_plugin_sign_in()`: what every credential list, link, share, sync and sweep asks so the sign-in stays with its owner
- `backend/app/services/plugins/plugin_needs_errors.py` — `PluginNeedsError(status, code, message)`
- `backend/app/services/plugins/plugin_needs.py` — manifest parsing plus `clean_needs` and `confirmed_bindings`
- `backend/app/alembic/versions/e4b9d27f61a8_plugin_needs.py` — adds `snapshot_needs` and `repo_bindings`
- `backend/app/alembic/versions/2ca38822e945_resilient_plugins_plugin_source_bundle_.py` — Migration

**Agent-Env (inside Docker container)**
- `backend/app/env-templates/app_core_base/core/server/routes.py` — `POST /config/plugins` (repurposed: manifest + install, not base64)
- `backend/app/env-templates/app_core_base/core/server/agent_env_service.py` — `install_plugins()`, `_ensure_marketplace_plugin()`, `_ensure_bundle_plugin()`, `_prune_plugin_dirs()`, `_regenerate_plugin_settings()`, `get_active_plugins_for_mode()`, `get_opencode_plugin_artifacts()`
- `backend/app/env-templates/app_core_base/core/server/sdk_manager.py` — Plugin loading into Claude Code SDK at session start
- `backend/app/env-templates/app_core_base/core/server/adapters/opencode_sdk_adapter.py` — `_materialize_opencode_config()`, `_copy_plugin_commands()`, `plugin_capability_warning` system event

**Frontend**
- `frontend/src/components/Admin/MarketplacesCard.tsx` — Marketplace list card (admin; Server Configuration → Catalog; `admin/marketplaces.tsx` only redirects)
- `frontend/src/routes/_layout/admin/marketplace/$marketplaceId.tsx` — Marketplace detail with tabs (admin)
- `frontend/src/components/Admin/AddMarketplace.tsx` — Create marketplace dialog
- `frontend/src/components/Admin/MarketplaceConfigurationTab.tsx` — Edit marketplace settings
- `frontend/src/components/Admin/MarketplacePluginsTab.tsx` — View plugins in a marketplace
- `frontend/src/components/Agents/Addons/AgentAddonsTab.tsx` — the Addons tab; owns the `PLUGIN_SYNC_WARNING` banner and the sync-issues dialog (replaced `AgentPluginsTab.tsx`)
- `frontend/src/components/Agents/Addons/AddonsCard.tsx`, `AddonRow.tsx`, `AllAddonsSheet.tsx`, `useAddonRowMutations.ts` — the installed list and its mutations (replaced `InstalledPluginsCard.tsx`, `InstalledPluginRow.tsx`, `AllInstalledPluginsSheet.tsx`)
- `frontend/src/components/Agents/Addons/AddAddonDialog.tsx` and its step components — unified plugin + skill search and mode selection (replaced `PluginCard.tsx` and `InstallPluginModal.tsx`)
- `frontend/src/components/Chat/FinishSetupStrip.tsx`, `FinishSetupDialog.tsx`, `FinishSetupRepositoryRow.tsx`, `FinishSetupSlotRow.tsx` — the Finish setup line above the chat input (mounted in `routes/_layout/session/$sessionId.tsx`) and its dialog; `frontend/src/components/Agents/PluginAccessClosedNotice.tsx` — the "Allow it again" notice (Addons tab and dialog); `frontend/src/components/Catalog/RepositoryNeedRow.tsx` — the one repository row used by the catalog, Add addon, Addons tab and chat; `frontend/src/hooks/useAgentPluginNeeds.ts` (`useAgentPluginNeeds`, `useSetPluginRepository`, `useAllowPluginSignIns`); `frontend/src/utils/pluginNeeds.ts` — copy, counting and the query key
- `frontend/src/hooks/useMarketplaceSync.ts` — the one sync mutation shared by all three admin call sites
- `frontend/src/client/sdk.gen.ts` — Auto-generated `LlmPluginsService`

Surface details are in [agent_addons_tech.md](../agent_addons/agent_addons_tech.md#frontend--frontendsrccomponentsagentsaddons); the mutations they call are unchanged.

## Database Schema

**Table: `llmpluginmarketplace`** (`LLMPluginMarketplace`)

| Field | Purpose |
|-------|---------|
| `url`, `git_branch` | Git repository location |
| `ssh_key_id` | FK → `user_ssh_keys` for private repos |
| `public_discovery` | Whether other users can discover plugins |
| `status` | `pending` / `connected` / `error` / `disconnected` |
| `sync_commit_hash` | HEAD commit at last sync (for update detection) |
| `type` | Marketplace format (`"claude"` default) |
| `name`, `description` | Extracted from `marketplace.json` during sync |

**Table: `llmpluginmarketplaceplugin`** (`LLMPluginMarketplacePlugin`)

| Field | Purpose |
|-------|---------|
| `marketplace_id` | FK → marketplace |
| `source_type` | `local` (in marketplace repo) or `url` (external repo) |
| `source_path` | Relative path for local plugins |
| `source_url`, `source_branch` | Git URL/branch for external plugins |
| `source_commit_hash` | Pinned commit for external (url) plugins |
| `commit_hash` | Commit at which plugin config was last parsed |
| `config` | Full `plugin.json` stored as JSON for reference |

**Table: `agent_plugin_link`** (`AgentPluginLink`) — migration `2ca38822e945`

| Field | Purpose |
|-------|---------|
| `agent_id` | FK → `agent` (CASCADE) |
| `plugin_id` | FK → `llm_plugin_marketplace_plugin` (`ON DELETE SET NULL`); **nullable** — NULL for bundle-sourced links |
| `source` | `PluginSource` enum: `marketplace` \| `bundle` \| `catalog` |
| `snapshot_marketplace_name` | On-disk dir segment + manifest label (also used for display). Written on **every** source since [agent_addons](../agent_addons/agent_addons_tech.md#cascade-and-snapshots) — bundle, catalog (`cinna-skills`) **and marketplace** — and backfilled for existing rows by `c8d2e5b71a04_backfill_marketplace_link_name_snapshots` |
| `snapshot_plugin_name` | Plugin dir name; same rule |
| `snapshot_repository_url` | The git URL an install was actually made from — **security identity, not display**. Marketplace path only (bundle and catalog links have no upstream repo); backfilled from the live marketplace rows by `d7b41e0c9a35_add_agent_plugin_link_repository_snapshot`. Required to match before an orphan is re-adopted; see [agent_addons](../agent_addons/agent_addons_tech.md#cascade-and-snapshots) |
| `snapshot_config` | Bundle: frozen `plugin.json` JSON (for UI display when marketplace row unavailable) |
| `installed_version`, `installed_commit_hash` | Version pinning at install time |
| `installed_archive_sha256` | `String(64)`, nullable. Digest of the sync-time archive the install was made from (marketplace links); the env fetches exactly these bytes and snapshot pruning keeps the file. Backfilled by the migration for links installed at the plugin's current commit |
| `snapshot_credential_specs` | JSONB list, nullable. Credential specs frozen at install or upgrade (`slots_to_specs`), so uninstall releases exactly what install provisioned. NULL for pre-feature links |
| `snapshot_needs` | JSONB, nullable (migration `e4b9d27f61a8`). `{"repositories": [...], "mcp": [...]}` frozen at install and refreshed by `upgrade_agent_plugin` and by bundle `materialise`/`merge`, beside `snapshot_credential_specs`. NULL on an older link: `freeze_needs` (run by the first checklist read) fills it only when `installed_archive_sha256` equals the live entry's `archive_sha256`, else the link has no needs until Update |
| `repo_bindings` | JSONB, nullable (same migration). `{"<role>": {"url", "access"}}` for chosen and confirmed roles. Counts only while the role is still declared, a fixed URL still equals the binding's (case-insensitive) and the declared access is not wider than the bound one; unknown roles are ignored and dropped on the next PUT. **Never** copied by `snapshot_plugin_specs`, `materialise` or `merge` |
| `conversation_mode`, `building_mode` | Per-mode activation flags |
| `disabled` | Files on disk but excluded from `settings.json` when true |

Uniqueness: `idx_agent_plugin_unique(agent_id, plugin_id, UNIQUE)` covers marketplace links (plugin_id NOT NULL). Bundle links (plugin_id NULL) are deduped at service layer by `(agent_id, snapshot_marketplace_name, snapshot_plugin_name)` — Postgres treats NULLs as distinct in a unique index.

### The `plugin_id` cascade fix

`plugin_id` has always declared `ON DELETE SET NULL`, but the ORM never let it
fire: `LLMPluginMarketplacePlugin.agent_links` declared
`sa_relationship_kwargs={"cascade": "all, delete-orphan"}`, which deleted the
link rows in Python **before** the database rule applied. Deleting a marketplace
entry — or a whole marketplace — therefore silently **uninstalled** every user's
copy of that plugin (memory: `project_plugin_link_cascade_bug`).

The relationship is now `sa_relationship_kwargs={"passive_deletes": True}`, so
the FK's `SET NULL` applies and a deleted entry **orphans** the link instead. For
contrast, `LLMPluginMarketplace.plugins` still cascades — deleting a marketplace
*should* delete its entry rows, and that is precisely what NULLs the links.

Two mechanisms keep an orphan usable, both in `LLMPluginService` and both wrapped
so neither can fail a sync:

- `_rename_link_snapshots()` — follows a marketplace rename through to its live links.
- `_reattach_orphaned_links()` — re-points an orphan when its entry reappears
  upstream. Candidates are `plugin_id IS NULL` + `source == marketplace` + both
  snapshot names; adoption additionally requires **repository identity**
  (`_same_repository(link.snapshot_repository_url, marketplace.url)`, a NULL
  snapshot failing closed) and the **`link.created_at >= marketplace.created_at`**
  guard. The age guard alone covers one direction only — a *rename* can move a
  freed marketplace name onto an **older** row, which would otherwise adopt
  somebody else's orphans and deliver code from a repository the owner never
  chose. Links orphaned before migration `d7b41e0c9a35` have no URL and never
  re-attach; the remedy is uninstall and re-install. A `taken` set of existing
  `(agent_id, plugin_id)` pairs keeps `idx_agent_plugin_unique` intact.

Without the snapshot columns an orphaned link had no name left: it rendered as an
unknown plugin, and the skills the environment still loaded from its directory
landed on a *second*, synthetic row in the addons projection — one directory, two
rows, neither nameable.

**Table: `agent_bundle_revision`** — new column, migration `2ca38822e945`

| Field | Purpose |
|-------|---------|
| `plugin_specs` | JSON list of plugin snapshots (NOT NULL, default `[]`). Shape: `{marketplace_name, plugin_name, version, commit_hash, conversation_mode, building_mode, disabled, config, snapshot_subdir}` |

**`PluginSource` enum** (`backend/app/models/plugins/llm_plugin.py`)
```python
class PluginSource(str, Enum):
    marketplace = "marketplace"
    bundle = "bundle"
```

**`PluginInstallResult`** (response model, not a table)

| Field | Values |
|-------|--------|
| `plugin_name`, `marketplace_name`, `source` | Identity |
| `status` | `"installed"` \| `"skipped"` \| `"failed"` |
| `error_message` | Populated on `"failed"` |

`"skipped"` means the `.cinna_plugin_ref` marker already matches the pinned commit — re-clone was unnecessary.

**`EnvironmentSyncStatus`** — extended (non-table)

| Field | Purpose |
|-------|---------|
| `plugin_results` | `list[PluginInstallResult]` from the container install for this env |
| `partial_failures` | True when any `plugin_results` entry is `"failed"` |
| `status` | `"success"` \| `"error"` \| `"unsupported"` \| `"activated_and_synced"` \| `"skipped"`. `"unsupported"` is **not** a flavour of `"error"`: the container answered and simply has no plugin endpoint (`EndpointUnsupportedError`, raised on a 404 only). The link write succeeded either way; what differs is the remedy — rebuild, never restart |

**`PluginSyncResponse`** — extended (non-table)

| Field | Purpose |
|-------|---------|
| `plugin_results` | Aggregated, deduplicated `failed` entries across all synced envs |
| `partial_failures` | True when any plugin failed (env transport may still have succeeded) |
| `unsupported_syncs` | `int`, default `0`. Environments whose core predates the endpoint. Counted apart from `failed_syncs` so `success` stays `True` and a client can name the rebuild instead of the restart. `message` gains "(N need rebuilding to pick this up)" |
| `credential_provisioning` | `list[SkillCredentialProvisionPublic]`, default `[]`. Filled **only** by the catalog-skill install route: one entry per credential slot the installed revision declares, with its `outcome` (`already_linked`, `linked_publisher`, `linked_existing`, `template_materialised`, `placeholder_created`, `publisher_unavailable`). Set on the response after the sync, so the install dialog can report the link, the files and the credentials in one answer |

## API Endpoints

All routes in `backend/app/api/routes/llm_plugins.py`:

**Marketplace (admin)**
- `POST /api/v1/llm-plugins/marketplaces` — Create marketplace (returned `syncing`; the sync runs as a background task)
- `POST /api/v1/llm-plugins/marketplaces/check` — Connection check (see [plugin_marketplaces_tech](../../application/plugin_marketplaces/plugin_marketplaces_tech.md))
- `GET /api/v1/llm-plugins/marketplaces` — List marketplaces
- `GET /api/v1/llm-plugins/marketplaces/{id}` — Get marketplace detail
- `PUT /api/v1/llm-plugins/marketplaces/{id}` — Update marketplace
- `DELETE /api/v1/llm-plugins/marketplaces/{id}` — Delete marketplace (no cache to clean up)
- `POST /api/v1/llm-plugins/marketplaces/{id}/sync` — Trigger re-sync (temp-clone, parse, discard)

**Plugin Discovery**
- `GET /api/v1/llm-plugins/discover` — Discover plugins (search/filter across accessible marketplaces — reads Postgres, not disk); pass `marketplace_id` to scope the results to one marketplace
- `GET /api/v1/llm-plugins/plugins/{plugin_id}` — Get one plugin's detail by id

**Agent Plugin Management** (all return `PluginSyncResponse` except GET)
- `GET /api/v1/llm-plugins/agents/{agent_id}/plugins` → `AgentPluginLinksPublic` (includes `has_update`, `disabled` flags, `source`, snapshot fields)
- `GET /api/v1/llm-plugins/agents/{agent_id}/plugins/install-preview?plugin_id=` → `PluginInstallPreview {plugin_id, credentials[SkillCredentialProvisionPublic]}`; read-only, same access checks as install; declared before the `{link_id}` routes
- `POST /api/v1/llm-plugins/agents/{agent_id}/plugins` — Install plugin; the response's `credential_provisioning` is filled for marketplace and catalog installs. Body `AgentPluginLinkCreate.confirm_repositories` is a list of `{role, url, access}` (max 20) the caller was shown; `confirmed_bindings` binds only exact matches of the frozen needs, and only when the caller owns the agent
- `GET /api/v1/llm-plugins/env/plugins/{plugin_id}/archive?sha256=` — env-token (`AgentEnvContextDep`) download of the pinned archive; headers `X-Archive-Sha256` and `X-Content-SHA256`; 403 when the environment's agent holds no marketplace link to that entry pinning that digest, 404 `snapshot_missing`. Serves the same file as `/plugins/{id}/archive` without the discover visibility rule
- `DELETE /api/v1/llm-plugins/agents/{agent_id}/plugins/{link_id}` — Uninstall plugin
- `PUT /api/v1/llm-plugins/agents/{agent_id}/plugins/{link_id}` — Update mode/disabled flags
- `POST /api/v1/llm-plugins/agents/{agent_id}/plugins/{link_id}/upgrade` — Upgrade to latest version

**Plugin needs** (`backend/app/api/routes/plugin_needs.py`, tag `plugin-needs`, prefix `/api/v1/agents/{agent_id}/plugin-needs`, `CurrentUser`, `Cache-Control: no-store`; access via `LLMPluginService.verify_agent_access`: owner or superuser). Errors are `detail = {code, message}`.
- `GET ` → `AgentPluginNeedsPublic {github: {enabled, state: signed_out|connected|reconnect, login, closed_at}, plugins: [PluginNeedsItem {link_id, plugin, title, ready, credentials[], repositories[], mcp[]}]}`. Lists enabled marketplace/bundle links that need something; `repositories` is `[]` while `GITHUB_APP_CLIENT_ID` is empty. A repository row has `role, url, owner, access, description, fixed, status` (`ready|needs_choice|needs_sign_in|needs_reconnect|needs_access|unsupported_host|unknown`), `install_url`. `ready` is false only while a row is in a state the user can clear (`needs_choice`, `needs_sign_in`, `needs_reconnect`, `needs_access`) or a credential issue remains. The GET asks GitHub (`GitHubCoverageService.refresh_quietly`) only for the owner's reads, after committing so no connection is held. `closed_at` is `agent.outsider_ran_at` only when a listed plugin has a repository. A non-owner gets `login`, `url`, `owner`, `install_url` null and status `unknown`. `mcp` is a wire field that this code does not fill yet. The token endpoint that serves these repositories to `gh`/`git` is `POST /api/v1/agent/github/token`; see [GitHub Account tech](../../application/github_account/github_account_tech.md#agent-token-endpoint-backendappapiroutesagent_githubpy) and [Agent Environment Core tech](../agent_environment_core/agent_environment_core_tech.md#github-for-gh-and-git). `build_plugin_manifest` adds `github` (any enabled plugin declares a repository), which switches the in-container setup on.
- `PUT /{link_id}/repositories/{role}` — body `PluginRepositoryBind {url: str|null, access: read|write|null}`; `url: null` clears, otherwise `access` is required (422 from the model) and must equal what the plugin now declares, else 409 `changed`. Owner only (403 `owner_only`). Other errors: 404 `plugin_not_found`, 404 `unknown_role`, 422 `invalid_url`, 422 `fixed_repository` (a fixed role accepts only its own URL), 409 `busy` (the link row is locked by another change; `lock_timeout` 5 s). Answers the plugin's `PluginNeedsItem`.
- `POST /{link_id}/mcp/{server}/sign-in` — owner only; answers `PluginMcpSignInPublic {authorize_url, sign_in_host, server_host, cross_site, credential_id}`; the browser returns through `POST /api/v1/mcp-providers/oauth/callback` (needs a login). Errors: 404 `unknown_server`, 403 `owner_only`, 409 `not_needed` (not a managed server, or `PLUGIN_MCP_ENABLED` off), 502 `sign_in_unavailable` (the server did not let Cinna start; the row then reads `error`). `{server}` is a path parameter, so names with a slash are accepted.
- `DELETE /{link_id}/mcp/{server}/sign-in` — 204, owner only; deletes the sign-in's credential (all the owner's agents lose it), nothing happens when there is none.
- `POST /allow-again` — owner only; `run_gate.allow_again` clears `agent.outsider_ran_at`; 409 `run_live` while an outsider lease is live or shortly after a restart. Answers the whole checklist.

**Why it holds**: stamping and gating live in `services/agents/run_gate.py` (`message.acting_user_id`, `agent.outsider_ran_at`, in-memory leases); `/tasks/{id}/execute` stamps the clicking user, so the owner pressing Run on an agent-written task is an owner run, while `task_trigger_service` and `input_task_service` auto-execution use `run_gate.agent_stamp` (owner only if the writing agent is still open).

### Plugin MCP sign-in

`plugin_mcp_connection`: `id`, `user_id` (FK CASCADE), `server_url` (exactly as declared), `url_hash` (sha256, unique with `user_id`), `credential_id` (FK `credential`, SET NULL; NULL = signed out), `refresh_claim` / `refresh_claimed_until` (who refreshes the token, until when), `probe` (`unknown|open|oauth|unsupported`; `oauth` is kept), `probed_at`, `error`, timestamps. `state_of(need, sign_in)` is the table of which server is managed: `transport` http with a url, `auth` none or oauth, and `headers` known false; `auth` none is managed only when the probe said `oauth`. Config: `PLUGIN_MCP_ENABLED` (default true). A mismatch with the plan: the sign-in answer also carries `server_host` and `cross_site`.

#### Plugin MCP proxy

- Route: `GET|POST|DELETE /agent/plugin-mcp/{link_id}/{server}`, hidden from OpenAPI, authenticated by the environment token (`Authorization` + `X-Agent-Env-Id`), no database connection held while an answer streams. A call (POST) needs a run by the owner and nobody else having used the agent; a standing stream (GET) and a session end (DELETE) need only the second. Refusals are `{code, message}` with `X-Cinna-Plugin-Mcp: refused`: 401/404 (token), 403 `unavailable|not_declared|sign_in`, 413 `too_large`, 429 `busy`, 502 `unreachable`, 503 `unavailable`.
- Limits: request 4 MB, non-stream answer 20 MB, at most 20 open per environment, idle 300 s, total 30 min. Only `accept`, `content-type`, `last-event-id` and `mcp-*` headers go up; `content-type` and `mcp-session-id` come back. A stream Cinna cuts ends with the comment `: cinna-plugin-mcp cut`, which the relay drops and answers for the server.
- Container: the plugin manifest entry carries `mcp` = server to `{mode, link_id}`; `plugin_mcp.store` keeps it (and `/run/cinna/plugin_mcp.json`, 0600). Mode `proxy` relays to Cinna on `http://127.0.0.1:<AGENT_PORT>/plugin-mcp/{link_id}/{server}` with the environment token added; mode `hidden` answers as an empty server. An empty answer tells the next message to reopen the engine's servers (`take_answered_empty`).
- Staging: `plugin_staging.staged` copies a plugin that has such a server to `/run/cinna/plugins/<fingerprint>/<marketplace>/<plugin>/`, rewrites its `.mcp.json` and declared MCP files so the server is the relay (or left out), and gives that path to the engines. The fingerprint covers files and rewriting; a copy is built aside and renamed; unused copies are removed after 2 hours. Other plugins load from the workspace.
- Contract: the `mcp_provider` credentials injected through `user_mcp.json` are a separate path and unchanged.

## Services & Key Methods

**`backend/app/services/plugins/llm_plugin_service.py` — `LLMPluginService`**

Marketplace Management:
- `create_marketplace()` — Creates record, generates temp name from URL
- `sync_marketplace()` — Temp-clones to `tempfile.mkdtemp()`, parses plugins, updates metadata, writes git coordinates to Postgres, discards clone in `finally` block. No `MARKETPLACE_CACHE_DIR`.
- `_parse_claude_marketplace()` — Parses `.claude-plugin/marketplace.json`, handles local and URL source types
- `_upsert_plugins()` — Adds new, updates changed, removes deleted plugins from DB

Access & Route Helpers (added with route refactor):
- `verify_agent_access(session, agent_id, user)` — Verifies agent exists and caller is owner or superuser; raises `HTTPException(404)` / `HTTPException(403)`. Used by all agent-plugin routes as a thin shared guard, replacing inline ownership checks.
- `get_marketplace_with_access_check(session, marketplace_id, user, require_write=False)` — Fetches a marketplace and enforces access: read level (owner, public, or superuser) when `require_write=False`; write level (owner or superuser only — public does not grant write) when `require_write=True`. Raises `HTTPException(404)` / `HTTPException(403)`. Used by marketplace read routes (GET detail, GET plugins) and mutation routes (PUT, DELETE, sync).
- `get_plugin_public(session, plugin, marketplace_name=None)` — Projects a `LLMPluginMarketplacePlugin` to its `LLMPluginMarketplacePluginPublic` schema. When `marketplace_name` is omitted it is read from the plugin's relationship. Shared by `discover_plugins()` and the `GET /plugins/{id}` route to guarantee consistent projection.

Plugin Discovery:
- `discover_plugins()` — Returns plugins from accessible marketplaces with search/filter. Reads Postgres only — no disk access.

Agent Plugin Management:
- `install_plugin_for_agent()` — Returns `AgentPluginInstall {link, provisioning}`. Locks the plugin row (`refresh(with_for_update=True)`) so the digest it pins is the one pruning sees, writes `installed_archive_sha256` and `snapshot_credential_specs`, then `_provision_slots` (skill install policy, `publisher=None`) and commits once; any failure rolls back the link too. Creates `AgentPluginLink` with `source=marketplace`, version and commit pinning. Refuses before the link exists: `409 plugin_unsupported` for an unsupported entry, then `409 reserved_mcp_server_name` (`detail: {code, message, servers}`) via `_refuse_reserved_mcp_servers`
- `_refuse_reserved_mcp_servers(plugin)` — Reads the entry's MCP server names from `components["mcp_servers"]` and an inline `config["mcpServers"]` (`reserved_mcp_names.reserved_mcp_servers_of`) and raises on any reserved one. The set and its normalisation live in `app/services/plugins/reserved_mcp_names.py`, kept equal to the env-core's `tool_name_registry.RESERVED_MCP_SERVER_NAMES`; see [Tools Approval Management Tech](../agent_environment_core/tools_approval_management_tech.md)
- `uninstall_plugin_link()` — Removes a plugin link, and for a `source=catalog` link or a `source=marketplace` link with frozen specs first releases the skill's credential placeholders (`CredentialProvisioner.release_skill_slots`, driven by `SkillSlotIndex.specs_for_link` / `specs_except_link`) — all in one commit. Returns `PluginUninstallResult{deleted, credentials_changed}`; the route pushes credentials to the environments when `credentials_changed`, because plugin sync does not carry them. **This is the only path that releases slots**: any other code that deletes an `AgentPluginLink` would leak placeholders
- `uninstall_plugin_from_agent()` — Thin `bool`-returning wrapper over `uninstall_plugin_link()` (prune happens at next manifest apply)
- `get_agent_plugins()` — Returns plugins with computed `has_update` and display fields. Bundle plugins: `has_update=False` (updates arrive via bundle apply-update); display resolves from snapshot fields. Marketplace plugins: display resolves from live plugin row.
- `update_plugin_modes()` — Updates `conversation_mode`, `building_mode`, `disabled`
- `plugin_credential_specs(plugin)`, `install_preview(session, agent=, plugin=)`, `plugin_provisions_to_public(...)` (adds `source` and the ranked `oauth_app` to each provisioning row), `_reprovision_slots(session, link, old, new)`, `env_archive_for_link(session, agent_id=, plugin_id=, sha256=)`, `_marketplace_archive_coords(link, plugin, marketplace)` (the manifest's `archive`: `null` without a pin or when `MarketplaceSkillSnapshots.existing_archive` finds no file; URL built on `AGENT_ENV_BACKEND_URL`).
- `upgrade_agent_plugin()` — Returns `AgentPluginUpgrade {link, credentials_changed}`; re-pins the archive and re-freezes specs (provision added slots, release dropped ones, one commit). Updates link to latest version and commit hash; refuses with `409 reserved_mcp_server_name` when the latest version declares a reserved MCP server name (the link stays on its installed commit)

Manifest Builder (v2 — replaces old file-payload builder):
- `build_plugin_manifest(session, agent_id, allowed_tools)` → `{"plugins": [...], "allowed_tools": [...]}`. For `source=marketplace` links: resolves git URL + ref + subdir from live plugin/marketplace rows. For `source=bundle` links: emits `git: null`, identity from snapshot fields.
- `_resolve_plugin_git_coords(link, plugin, marketplace)` — Resolves `{url, ref, subdir}` per source type:
  - `local` plugin: `{url: _normalize_public_git_url(marketplace.url), ref: link.installed_commit_hash or plugin.commit_hash or marketplace.git_branch, subdir: source_path}`.
  - `url` plugin: `{url: _normalize_public_git_url(plugin.source_url), ref: plugin.source_commit_hash or plugin.source_branch, subdir: ""}`. The ref chain deliberately uses the **external repo's own** commit/branch fields. `plugin.commit_hash` is NOT used here — for `url` plugins that field holds the marketplace repo's commit, which does not exist in the external `source_url` repo and would cause `git checkout` to fail. Known limitation: until `source_commit_hash` is captured at install time (a documented follow-up), `url` plugins track the external branch tip rather than being commit-pinned.
- `_normalize_public_git_url(url)` — Rewrites SSH-form URLs for well-known public hosts (`github.com`, `gitlab.com`, `bitbucket.org`) to their HTTPS equivalents. The container has no SSH key for these hosts, so a URL like `git@github.com:org/repo.git` would fail with `Permission denied (publickey)` even for a fully public repo. Only the exact host set is rewritten — unknown or private hosts are returned unchanged so the private-marketplace SSH-key path (deferred follow-up) is never disrupted. Applied in `_resolve_plugin_git_coords` (primary, manifest build path).

Environment Sync:
- `sync_plugins_to_agent_environments(session, agent_id, user_id, plugin_link, message_prefix)` — Queries running/suspended environments, activates suspended ones, calls `adapter.set_plugins(manifest)`, collects `PluginInstallResult` lists, deduplicates failures across environments for the top-level `PluginSyncResponse`. The optional `message_prefix` param is prepended to the response `message` string so callers (e.g. the uninstall and upgrade routes) do not need to post-process it.
- `_coerce_install_results()` — Normalizes raw adapter output (list of dicts) into `PluginInstallResult` objects.
- `_add_unique_failure()` — Dedup key: `(marketplace_name, plugin_name, source)`.

**`backend/app/services/environments/environment_lifecycle.py`**
- `_sync_plugins_to_environment()` — Builds manifest, calls `adapter.set_plugins(manifest)`, returns raw result dicts. Transport failures are swallowed (logged) — never blocks env start.
- `_surface_plugin_failures()` — Best-effort: emits `PLUGIN_SYNC_WARNING` event and dispatches `PLUGIN_SYNC_FAILED` notification. Every sub-call is individually try/except so surfacing itself can never break env start.
- `_setup_new_container()` — After `install_custom_packages()` and `install_system_packages()`, calls `_sync_plugins_to_environment()` — the "like libraries" reinstall step for new/rebuilt containers.

**`backend/app/services/environments/adapters/docker_adapter.py`**
- `set_plugins(manifest)` — `POST /config/plugins` with manifest JSON; `timeout=300.0` (git clones can take time). Returns `body["results"]` (per-plugin dicts).

**`backend/app/services/bundles/plugin_sync.py`** (new module)
- `snapshot_plugin_specs(links)` — Projects `AgentPluginLink` rows into revision `plugin_specs` shape.
- `materialise(session, install, revision)` — Creates `source=bundle` links from `revision.plugin_specs` at install time. Collision-guards against existing `source=marketplace` links of the same `(mkt_name, plugin_name)`.
- `merge(session, install, revision)` — Reconciles bundle links on apply-update: unchanged signature → keep row and consumer toggles, refresh frozen metadata; signature gone → delete link; new/changed signature → create link. Never touches `source=marketplace` links. Commits at end.
- `sig(source)` — Behavioral signature `(snapshot_marketplace_name, snapshot_plugin_name)` for both rows and spec dicts.

**`backend/app/services/bundles/publish_service.py`**
- `_collect_plugin_specs(session, install)` — Calls `snapshot_plugin_specs` on publisher's `AgentPluginLink` rows; result stored in `AgentBundleRevision.plugin_specs`.
- `_copy_plugins_tree(src, dest)` — Copies publisher's `app/workspace/plugins/<mkt>/<plugin>/` file trees into the snapshot; skips top-level `manifest.json` and `settings.json` (regenerated per consumer).

**`backend/app/services/environments/workspace_copy.py`**
- `_seed_plugins_tree(src_plugins, dst_plugins)` — Overlays snapshot `plugins/` onto the consumer workspace: copies top-level marketplace dirs while leaving the consumer's own marketplace dirs untouched.

**Agent-Env: `agent_env_service.py`** (container-side)
- `install_plugins(manifest)` — Main install routine: write `manifest.json` → for each entry call `_ensure_marketplace_plugin` or `_ensure_bundle_plugin` → prune removed dirs → regenerate `settings.json` (files-present only) → return result dicts.
- `_normalize_public_git_url(url)` — Duplicated helper (mirrors `LLMPluginService._normalize_public_git_url`; the container cannot import backend code). Rewrites SSH-form URLs for `github.com`, `gitlab.com`, and `bitbucket.org` to HTTPS. The host set is kept in sync with the backend copy manually.
- `_ensure_marketplace_plugin(plugin_dir, entry)` — Dispatches: an entry with complete `archive` coordinates goes to `_ensure_marketplace_archive_plugin` (marker `.cinna_plugin_ref` = the digest; `_download_verified_archive` with the env token, sha256 check, `_safe_extract_tar`, strip the single top-level `<plugin-name>/` directory for `claude`/`codex`, keep the layout for `skills`, run `_ensure_plugin_manifest` before the swap); on failure with `git` present it falls back to `_ensure_marketplace_git_plugin` and reports both errors if that fails too; otherwise it uses the git path directly. Git path (`_ensure_marketplace_git_plugin`):  Checks `.cinna_plugin_ref` marker for idempotency (commit-hash refs only; branch refs always re-fetch). Calls `_normalize_public_git_url` on the incoming URL as a defensive measure — the backend manifest builder already normalizes, but a stale manifest or a direct caller could still carry an SSH-form URL. Runs `git clone --no-checkout --depth 1`, fetches pinned ref, checks out, copies subdir into `plugin_dir`, writes marker. Returns `(status, error_message)`.
- `_ensure_bundle_plugin(plugin_dir)` — Verifies snapshot-seeded files exist; returns `("installed", None)` or `("failed", "Bundle plugin files missing from workspace snapshot")`.
- `_prune_plugin_dirs(wanted)` — Removes `<mkt>/<plugin>/` dirs under `plugins_dir` not in the manifest; safe-segment validation guards against traversal.
- `_regenerate_plugin_settings(entries, allowed_tools)` — Builds `settings.json` only from entries where `disabled=False` AND `plugin_dir.exists()`. The existence guard is the belt-and-suspenders guarantee that the SDK never receives a missing path.
- `get_active_plugins_for_mode(mode)` — Reads `settings.json`, filters by `conversation_mode` or `building_mode`.
- `get_opencode_plugin_artifacts(mode)` — For each active plugin in the mode: reads `.mcp.json` or `.claude-plugin/plugin.json` for declared MCP servers; collects `commands/*.md` paths; collects a non-empty `skills/` dir; detects unsupported capabilities (agents/hooks dirs — `skills` left this list when OpenCode gained skills support). Returns `{mcp_servers, command_files, skill_dirs, unsupported}`. A declared server under a reserved name (`agent`, `agent_task`, `cinna`, `knowledge`) is dropped with a warning by `_read_plugin_mcp_servers`.
- `reserved_plugin_mcp_server_names(plugin_dir)` — The reserved names a plugin declares; `ClaudeCodeAdapter._loadable_plugins` skips such a plugin entirely, since Claude Code reads its `.mcp.json` itself.

**Agent-Env: `opencode_sdk_adapter.py`** (container-side)
- `_materialize_opencode_config(mode_config_dir)` — Calls `get_opencode_plugin_artifacts(mode)`, merges plugin MCP servers into `opencode.json` (namespaced `plugin_<mkt>_<plugin>_<server>` keys so they never clobber user-configured MCP servers), adds each plugin's `skills/` dir to `skills.paths` (object shape — OpenCode's schema is closed at both levels), copies plugin `commands/*.md` into the runtime command dir. The agent's own `skills/` is NOT listed here: it reaches both engines through the `/root/.claude/skills` projection.
- `plugin_capability_warning` SYSTEM event — Emitted when any plugin has unsupported capabilities (agents/hooks). Non-blocking; tells the owner rather than silently dropping.
- `stop()` — Terminates the per-mode `opencode acp` engine (process group). Invoked by `routes.install_plugins` (via `sdk_manager.stop_opencode_servers()`) only when the manifest actually changed something, since the engine reads its plugin-derived config once at start and a restart drops a stream in flight.

**Agent-Env: `sdk_manager.py`** (container-side)
- In `send_message_stream()`: calls `get_active_plugins_for_mode(mode)`, builds `[{"type": "local", "path": ...}]` array, passes to `ClaudeAgentOptions(plugins=...)`.

## Workspace Structure (Inside Agent-Env)

```
/app/workspace/plugins/
├── manifest.json          # Backend-authored SSOT (git coords + flags). Persisted in bind-mount.
├── settings.json          # Derived by install routine (active + files-present plugins only)
└── <marketplace_name>/
    └── <plugin_name>/     # Files materialized by install routine (or seeded from bundle snapshot)
        ├── .cinna_plugin_ref   # Idempotency marker: records the git ref at checkout
        ├── .claude-plugin/
        │   └── plugin.json
        ├── .mcp.json           # Plugin-declared MCP servers (optional)
        ├── commands/           # Slash commands (*.md) — copied into OpenCode runtime dir
        ├── skills/             # Agent skills (OpenCode: registered as a `skills.paths` entry)
        └── agents/             # Composed agents (OpenCode: unsupported, reported)
```

`settings.json` structure:
```json
{
  "active_plugins": [
    {
      "marketplace_name": "...",
      "plugin_name": "...",
      "path": "/app/workspace/plugins/<mkt>/<plugin>",
      "conversation_mode": true,
      "building_mode": false,
      "version": "...",
      "commit_hash": "..."
    }
  ],
  "allowed_tools": ["..."]
}
```

## Bundle Snapshot Layout

```
<BUNDLE_STORAGE_DIR>/<bundle_id>/<rev>/
├── manifest.json            # plugin_specs[] included
├── scripts/ docs/ knowledge/ files/
├── workspace_requirements.txt  workspace_system_packages.txt
└── plugins/                 # Plugin file trees (no settings.json or manifest.json)
    └── <marketplace_name>/<plugin_name>/
```

The snapshot `plugins/` is copied into the consumer's bind-mounted workspace by `workspace_copy._seed_plugins_tree`. The consumer's own `source=marketplace` plugin directories are left untouched (the overlay only writes top-level marketplace dirs from the snapshot).

## Plugin Manifest Format

`/app/workspace/plugins/manifest.json`:

```json
{
  "plugins": [
    {
      "marketplace_name": "claude-plugins-official",
      "plugin_name": "frontend-design",
      "source": "marketplace",
      "git": {
        "url": "https://github.com/anthropics/claude-plugins-official.git",
        "ref": "f1be96f0...",
        "subdir": "plugins/frontend-design"
      },
      "conversation_mode": true,
      "building_mode": true,
      "disabled": false,
      "version": "1.2.0",
      "commit_hash": "f1be96f0..."
    },
    {
      "marketplace_name": "acme-tools",
      "plugin_name": "pdf-helper",
      "source": "bundle",
      "git": null,
      "conversation_mode": true,
      "building_mode": false,
      "disabled": false,
      "version": "2.0.1",
      "commit_hash": null
    }
  ],
  "allowed_tools": null
}
```

## Marketplace File Format

Repository root: `.claude-plugin/marketplace.json`

Fields: `name`, `description`, `author` (name, email), `plugins` (array)

**Local plugin source**: `{"name": "plugin-name", "source": "./plugins/plugin-name", ...}`

**URL plugin source**: `{"name": "...", "source": {"source": "url", "url": "https://github.com/org/repo.git", "branch": "main"}, ...}`

External repos (URL type) must contain `.claude-plugin/plugin.json` with plugin configuration.

## Notification Catalog Entry

`NotificationType.PLUGIN_SYNC_FAILED` (`notification_catalog.py`):
- Label: "Plugin install failures"
- Template: `plugin_sync_failed.html`
- Default: email enabled
- Dedup scope: `environment_id` (prevents spam on flaky marketplace per start/rebuild within throttle window)
- Subject: `{PROJECT_NAME} — Plugin install failed for {instance_name}`

## Realtime Event

`EventType.PLUGIN_SYNC_WARNING = "plugin_sync_warning"` (`models/events/event.py`):
- Emitted by `_surface_plugin_failures` when any plugin result is `"failed"`
- Payload: `{agent_id, environment_id, instance_name, failures: [{marketplace_name, plugin_name, source, error_message}]}`
- Frontend: subscribes → shows amber banner on Plugins tab + invalidates plugin query

## Security

- Admin-only access for marketplace CRUD operations (superuser guard on routes)
- `public_discovery` flag gates plugin visibility to non-owners
- SSH key references use the shared `user_ssh_keys` table; private key material is never exposed via API
- Path safety: `_is_safe_plugin_segment(segment)` validates marketplace/plugin names are simple alphanumeric path segments (no separators, no traversal). Applied at manifest apply, plugin dir resolution, and prune enumeration.
- `_safe_plugin_dir()` confirms the resolved path is strictly contained within `plugins_dir` (defence in depth via `relative_to`).
- `settings.json` only contains plugins whose directories exist on disk — no missing paths ever reach the SDK.
- Plugin files never contain secret material; file contents are never logged.
- Container git clone is scoped to `/tmp` temp dirs; files are moved atomically after checkout.
- **Git fetch — public SSH URL normalization**: Marketplaces and external plugin repos may be registered with SSH-form URLs (`git@github.com:org/repo.git`). The agent-env container carries no SSH key for public hosts, so such a URL would fail with `Permission denied (publickey)` even for a fully public repo. `_normalize_public_git_url` in both `LLMPluginService` (backend, manifest build) and `AgentEnvService` (container, defensive) rewrites SSH URLs for `github.com`, `gitlab.com`, and `bitbucket.org` to their HTTPS equivalents. Only exact host-set membership triggers the rewrite — lookalikes and private hosts are left unchanged, preserving the (deferred) private-marketplace SSH-key injection path.
