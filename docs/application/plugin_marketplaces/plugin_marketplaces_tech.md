# Addon Marketplaces — Technical Reference

> The admin surface was renamed to **Addon Marketplaces**; the feature id, the route and every table name are unchanged. The `codex` / `skills` formats and the `supported` verdict came in with [agent_addons](../../agents/agent_addons/agent_addons_tech.md), which carries the parser details.

## File Locations

**Backend**
- `backend/app/models/plugins/llm_plugin.py` — `LLMPluginMarketplace`, `LLMPluginMarketplacePlugin`, and all related schemas
- `backend/app/api/routes/llm_plugins.py` — Marketplace CRUD + sync endpoints
- `backend/app/services/plugins/llm_plugin_service.py` — `create_marketplace()`, `sync_marketplace()`, `_parse_claude_marketplace()`, `_upsert_plugins()`, `discover_plugins()`
- `backend/app/services/knowledge/git_operations.py` — Shared git clone/pull utilities used during sync, plus `fetch_tree` / `ls_remote_commit` for snapshots
- `backend/app/services/plugins/plugin_access_service.py` — `PluginAccessService`: `entry_visible_clause()` (the SQL clause joined into discover, batch, archives, `GET /plugins/{id}`, directory and `visible_count`), `is_entry_visible`, `set_access`, `set_access_bulk`, `set_mode` (dry-run counts); each write bumps `AddonsDirectoryVersion`. Visible means `allow_all` and not banned, or `allowlist` and allowed. `LLMPluginService` keeps thin wrappers
- `backend/app/services/plugins/plugin_snapshot_source.py` — pure source resolution (`resolve_source`, source key)
- `backend/app/services/plugins/plugin_components.py` — pure tree analyser (`analyse_plugin_tree`); also reads `.cinna-plugin/plugin.json` (`_cinna_manifest` returns a `_CinnaManifest`: credentials, repositories, mcp, warnings, present; `CINNA_MANIFEST_SCHEMA = 1`) and each skill's credentials. The MCP servers are collected before the manifest, since `mcp` entries must name one
- `backend/app/services/plugins/plugin_needs.py` — pure parser of the manifest's `repositories` and `mcp` arrays (`parse_repositories`, `parse_mcp_needs`, `normalize_repo_url`, `mcp_public_url`; `MAX_NEEDS = 10`, description 300, repo url 300, MCP url 2048); returns entries plus warning messages, never raises
- `backend/app/services/plugins/plugin_credential_slots.py` — `credential_slots` (declarations → component slots with `source`), `merged_credential_slots` (deduped on `(type, slot)`, plugin first), `slots_to_specs` (frozen install specs), `resolve_oauth_app`; `OAUTH2_APP_TYPE`
- `backend/app/services/plugins/marketplace_check_service.py` — `MarketplaceCheckService.check` (the connection check; `_probe` is the only git network seam, `PROBE_TIMEOUT_SECONDS = 20`); uses `run_git_probe` in `git_operations.py`
- `backend/app/core/service_uri.py` — Service URI normalisation shared with the OAuth app match rule, plus the default Service URI derivation. Slot matching has two tiers in `oauth_app_match.rank_apps`: an enabled app whose `default_service_uri` equals the slot exactly ranks first, then `match_uris` URL matching for the rest
- Migration `backend/app/alembic/versions/a7c3e91f5d20_plugin_credential_slots.py` — `llm_plugin_marketplace.sync_started_at`, `agent_plugin_link.installed_archive_sha256` / `snapshot_credential_specs`, `oauth_app.issuer` / `match_uris`
- `backend/app/services/plugins/plugin_snapshot_worker.py` — `PluginSnapshotPlanner` (sync-time) and `PluginSnapshotWorker` (background drain)

**Frontend**
- `frontend/src/components/Admin/MarketplacesCard.tsx` — Addon Marketplaces card on Server Configuration → Catalog (list, `AddMarketplace` in the card header)
- `frontend/src/routes/_layout/admin/marketplaces.tsx` — redirect-only to `/admin/server-configuration#catalog`
- `frontend/src/routes/_layout/admin/marketplace/$marketplaceId.tsx` — Marketplace detail page (tabbed)
- `frontend/src/components/Admin/AddMarketplace.tsx` — Create marketplace dialog
- `frontend/src/components/Admin/MarketplaceConnection/` — `MarketplaceConnectionDialog.tsx` (check + edit from a saved marketplace), `ConnectionCheckResult.tsx`, `ProceedWithProblemsDialog.tsx`, `MarketplaceKeyField.tsx` (SSH key picker with **New key**, reusing `UserSettings/GenerateKeyModal.tsx` with `defaultName` / `closeOnGenerated`), `connectionValues.ts`
- `frontend/src/components/Admin/MarketplacePlugin/PluginCinnaManifestCard.tsx` (warnings plus Credentials / Repositories / MCP servers sections, each a first-rows preview and a "Show all" sheet), `PluginCinnaManifestSlotRow.tsx`, `PluginCinnaManifestMcpRow.tsx`, `PluginCinnaManifestNeedsSheet.tsx` (the shared sheet) — the plugin detail's Cinna manifest card; its repository rows are `frontend/src/components/Catalog/RepositoryNeedRow.tsx`, shared with the Add addon dialog, and the wording lives in `frontend/src/utils/pluginNeeds.ts`
- `frontend/src/components/Admin/MarketplaceRow.tsx` — compact list row (replaces the former `marketplaceColumns.tsx`)
- `frontend/src/components/Admin/MarketplaceActionsMenu.tsx` — Row-level actions (view, sync, delete) in the list table
- `frontend/src/components/Admin/MarketplaceConfigurationTab.tsx` — Configuration tab on the detail page
- `frontend/src/components/Admin/MarketplacePluginsTab.tsx` — Plugins tab on the detail page
- Access UI: `MarketplaceAccessModeField.tsx` (mode choice), `MarketplaceEntryActionsMenu.tsx`, `marketplaceEntryAccess.ts` (Allow / Ban, bulk, waiting filter)
- `frontend/src/client/sdk.gen.ts` — Auto-generated `LlmPluginsService`

## Database Schema

**Table: `llm_plugin_marketplace`** (`LLMPluginMarketplace`, `backend/app/models/plugins/llm_plugin.py`)

Defined via `LLMPluginMarketplaceBase`:

| Field | Purpose |
|-------|---------|
| `url` | Git repository URL (HTTPS or SSH) |
| `git_branch` | Branch to clone (default: `main`) |
| `ssh_key_id` | FK → `user_ssh_keys` (nullable, for private repos) |
| `public_discovery` | Whether all users can discover this marketplace's plugins |
| `status` | `pending` / `syncing` / `connected` / `error` / `disconnected` (`MarketplaceStatus`; unknown values read as `pending` by clients) |
| `sync_started_at` | When the running (or last) sync started; set with `syncing`, read by `repair_stale_status` |
| `status_message` | Human-readable error or status detail |
| `sync_commit_hash` | HEAD commit at last successful sync |
| `last_sync_at` | Timestamp of last sync |
| `type` | Marketplace format: `claude` (default) \| `codex` \| `skills`. Stored as a plain string; typed as a `Literal` on create/update, so an unknown value is a **422** |
| `name`, `description` | Extracted from `marketplace.json` during sync |
| `owner_name`, `owner_email` | Extracted from the top-level `owner` object in `marketplace.json` (the Claude Code schema's key — the official marketplace uses it), falling back to the older `author` spelling; a bare string under either is a name. **Rows synced before this fallback existed hold `NULL` until their next sync** |
| `plugin_count` | Cached count of plugins (updated on sync); `GET /marketplaces` reports the *visible* count to non-superusers |
| `access_mode` | `allow_all` \| `allowlist`. Required on create (422 if omitted), changed only through the `access-mode` route, not the generic update. Migration `48c3eee7b6cd_marketplace_access.py` sets existing rows to `allow_all` |

**Table: `llm_plugin_entry_access`** (`LLMPluginEntryAccess`): `marketplace_id` (FK, `ON DELETE CASCADE`), `entry_name` (String 255), `access` (`default` \| `allowed` \| `banned`), `reason`, `changed_by_id` (FK user, SET NULL), `changed_at`. Unique on `(marketplace_id, entry_name)`; no row means `default`. Keyed by name, not by plugin id, so it survives sync deletes and re-adds. Reset to `default` keeps the row for audit.

**Table: `llm_plugin_marketplace_plugin`** (`LLMPluginMarketplacePlugin`)

Defined via `LLMPluginMarketplacePluginBase`:

| Field | Purpose |
|-------|---------|
| `marketplace_id` | FK → `llm_plugin_marketplace` |
| `name`, `description`, `version`, `category` | Plugin metadata |
| `author_name`, `author_email` | Plugin author from `plugin.json` |
| `source_type` | `local` or `url` |
| `plugin_type` | Inherited from the marketplace `type` on every upsert: `claude` \| `codex` \| `skills` |
| `supported` | **New.** `bool`, not null, default `true`. Sync-time verdict: can our containers install this entry? Re-derived on every sync, never sticky |
| `unsupported_reason` | **New.** `String(64)`, nullable. One of `npm_source`, `app_connector_only`, `no_skill_md`, `unknown_source`, `unsafe_path`, `too_large` |
| `skill_archive_sha256` | `String(64)`, nullable. Digest of the entry's current skill snapshot (skills-format marketplaces only). NULL until the first sync after upgrade, for unsupported entries and for other formats. Migration `98e0bd120428` |
| `skill_archive_size` | `int`, nullable. Compressed bytes of that snapshot |
| `components` | `JSON`, nullable. Typed on the wire as `PluginComponents` (skills, commands, agents, MCP servers with transport/runtime/env/auth, hooks events, LSP servers, plus `credentials: [PluginCredentialSlot {slot, type, description, source}]`, `repositories: [PluginRepositoryNeed {role, url, owner, access, description}]`, `mcp: [PluginMcpNeed {server, description, transport, url, auth}]`, `has_cinna_manifest`, `warnings: [PluginComponentWarning {code, message}]`). Skills format: `{"skills":[…]}`; skills-format rows carry `credentials` from the skill's own block |
| `archive_sha256`, `archive_size` | Digest and compressed size of the entry's current snapshot, for every format. Skills rows are backfilled from `skill_archive_*`, which stay |
| `snapshot_status` | `pending` \| `ready` \| `failed`. Independent of `supported` |
| `snapshot_reason` | Why `failed`: `no_components`, `unsafe_path`, `too_large`, `fetch_failed`, `unknown_source` |
| `runs_code` | `bool`, nullable. True when any skill has scripts, hooks exist, a stdio/LSP server is declared, or a command / agent runs shell (a `` !`cmd` `` or line-leading `!` invocation, or an `allowed-tools` / `tools` frontmatter grant naming Bash); rows analysed before that last rule were corrected from their stored archives by migration `5b7e2f9c1a3d` (`plugin_runs_code_backfill.py`) |
| `snapshot_source_key`, `snapshot_commit`, `snapshot_ref`, `snapshot_at` | Queue/state columns: `local:<path>` or `<canonical https url>#<subdir>`; resolved commit; ref to resolve when no sha; last attempt time |
| `snapshot_attempts`, `snapshot_claim_id`, `snapshot_lease_until` | Worker bookkeeping: attempt counter, current claim, lease expiry. Partial index `ix_plugin_snapshot_pending` on the lease for `pending` rows. Migration `a2c161d383aa` |
| `source_path` | Relative path (local plugins) |
| `source_url`, `source_branch` | External repo details (url plugins) |
| `source_commit_hash` | Pinned commit from external repo (url plugins) |
| `commit_hash` | Commit hash when this plugin config was last parsed |
| `homepage` | Optional external link |
| `config` | Full `plugin.json` stored as JSON blob. `codex`: the whole entry verbatim, including `policy` (stored, **not enforced**) and the `.codex-plugin/plugin.json` `interface` block, plus a `skills` list of the plugin's own skill folders. `skills` format: `{"skill": {name, description, has_scripts, has_dashboards}}` |

These rows are the source of git coordinates consumed by `LLMPluginService.build_plugin_manifest()` at agent plugin install time. There is no companion cache directory on disk.

**API Schemas** (non-table, in `llm_plugin.py`)
- `LLMPluginMarketplaceCreate` — `url`, `ssh_key_id`, `git_branch`, `public_discovery`, `type` (name/description extracted from repo)
- `LLMPluginMarketplaceUpdate` — All fields optional; `public_discovery` is the most commonly edited field post-creation
- `LLMPluginMarketplacePublic` — Full public representation including `plugin_count`, `last_sync_at`, `owner_name/email`
- `LLMPluginMarketplacesPublic` — Paginated list wrapper
- `LLMPluginMarketplacePluginPublic` — Public plugin representation (includes `source_url`, `source_commit_hash`, and now `supported`, `unsupported_reason`, `skill_summary: PluginSkillSummary | None`, plus two discovery-time derivations: `marketplace_owner` (the marketplace's owner name, else email — the Add addon author badge's fallback for a blank manifest `author`) and `repository_url` (`homepage`, else a `url` source's `source_url`, else the marketplace `url` rewritten from SSH to HTTPS for public hosts and dropped otherwise — `LLMPluginService.plugin_repository_url`))
- `LLMPluginMarketplacePluginsPublic` — Paginated plugins list wrapper

## API Endpoints

All in `backend/app/api/routes/llm_plugins.py`. Marketplace create is superuser-only; update, delete and sync need the marketplace owner or a superuser; `discover`, `plugins/{id}`, `plugins` and `skill-archive` are open to any signed-in user (rules below):

| Method | Path | Request | Response | Purpose |
|--------|------|---------|----------|---------|
| `POST` | `/api/v1/llm-plugins/marketplaces` | `LLMPluginMarketplaceCreate` | `LLMPluginMarketplacePublic` | Create (row `syncing`) and schedule the initial sync with `BackgroundTasks` (`run_marketplace_sync`) |
| `POST` | `/api/v1/llm-plugins/marketplaces/check` | `MarketplaceCheckRequest {id?, url?, git_branch?, ssh_key_id?, type?}` | `MarketplaceCheckResult {ok, problems[{code, message, fix{field, value, label}?}], default_branch, branches}` | Connection check, superuser only (403). Declared before `/marketplaces/{id}`. 404 unknown `id`; 422 `url_required` |
| `GET` | `/api/v1/llm-plugins/marketplaces` | `?includePublic=bool` | `LLMPluginMarketplacesPublic` | List (owner's + optionally public); runs `repair_stale_status` per row |
| `GET` | `/api/v1/llm-plugins/marketplaces/{id}` | — | `LLMPluginMarketplacePublic` | Get single marketplace (also repairs a stale status) |
| `PUT` | `/api/v1/llm-plugins/marketplaces/{id}` | `LLMPluginMarketplaceUpdate` | `LLMPluginMarketplacePublic` | Update fields |
| `DELETE` | `/api/v1/llm-plugins/marketplaces/{id}` | — | `Message` | Delete marketplace and plugins (no cache cleanup) |
| `POST` | `/api/v1/llm-plugins/marketplaces/{id}/sync` | — | `LLMPluginMarketplacePublic` | Trigger re-sync (temp-clone, parse, discard) |
| `GET` | `/api/v1/llm-plugins/discover` | `?search=&category=` | `LLMPluginMarketplacePluginsPublic` | Discover plugins from accessible marketplaces |
| `GET` | `/api/v1/llm-plugins/plugins/{plugin_id}` | — | `LLMPluginMarketplacePluginPublic` | One entry. Own rule: owner, public marketplace **or superuser**, else 403 (differs from the two routes below) |
| `GET` | `/api/v1/llm-plugins/plugins/{plugin_id}/skill-archive` | `?sha256=` (64 lowercase hex, pattern-validated) | gzip file, header `X-Archive-Sha256` | Download a skill snapshot. 404 `not_found` (entry gone or not visible), 404 `snapshot_missing` (no file for that digest), 409 `not_a_skill` |
| `GET` | `/api/v1/llm-plugins/plugins/{plugin_id}/archive` | `?sha256=` | gzip file, header `X-Archive-Sha256` | Snapshot of any format. Same visibility as `skill-archive`. 404 `not_found` / `snapshot_missing`; 409 `snapshot_pending` / `snapshot_failed` (`detail.reason`) only when no digest exists. `skill-archive` is kept as an alias with its own `not_a_skill` gate |
| `GET` | `/api/v1/llm-plugins/marketplaces/{id}/entries` | `?snapshot_status=&search=&skip=&limit=` | `{data, count, counts}` | Every entry with the snapshot fields. `count` is the filtered total; `counts` is `{ready, pending, failed, retryable}` over the whole marketplace, where `retryable` is what the default retry would queue (same predicate, `_retry_candidates`). Owner or superuser |
| `POST` | `/api/v1/llm-plugins/marketplaces/{id}/snapshots/retry` | `?all=bool` | `{queued, skipped_needs_sync}` | Re-queue `fetch_failed` rows (all failed rows with `all=true`), attempts reset. Failed local entries of SSH-key or non-public marketplaces are not queued (`skipped_needs_sync`); a sync re-takes them. Owner or superuser |
| `GET` | `/api/v1/llm-plugins/plugins` | `?ids=a,b,…` (≤100) | `LLMPluginMarketplacePluginsPublic` | Batch lookup in request order, de-duplicated; invisible or unknown ids are omitted. 422 `too_many_ids` / `invalid_id` |

Access routes (K5), all superuser-only (403 otherwise):

| Method | Path | Request | Response |
|--------|------|---------|----------|
| `PUT` | `/api/v1/llm-plugins/marketplaces/{id}/access-mode` | `{access_mode, dry_run}` | `{access_mode, previous_mode, visible_before, visible_after, applied}` (`applied` false for a dry run) |
| `PUT` | `/api/v1/llm-plugins/plugins/{id}/access` | `{access, reason?}` | the entry |
| `PUT` | `/api/v1/llm-plugins/marketplaces/{id}/entries/access` | `{ids (1..500), access, reason?}` | `{updated, visible}`; 422 `foreign_ids` (lists at most 50 ids) when any id is not in the marketplace, nothing written |

`GET /marketplaces/{id}/entries` also takes `?access=default|allowed|banned&waiting=true` and its `counts` gains `allowed`, `banned`, `default`, `waiting`, `visible` (over the whole marketplace, ignoring filters). Entries carry `access` and its audit fields.

**Visibility for the two snapshot routes** is exactly the `/discover` rule (`LLMPluginService.is_discoverable` plus one SQL clause): the marketplace is the caller's own or has `public_discovery`. There is **no superuser bypass**; a private entry answers `404 not_found`, never 403.

## Snapshots (plugin and skills format)

Every format gets a content-addressed archive per entry plus a component analysis. `supported` / `unsupported_reason` keep their cloud meaning and are never touched by snapshots; Cinna Desktop reads `snapshot_status` / `snapshot_reason`. Cloud installs ignore all of it.

**Planning in the sync** (`PluginSnapshotPlanner.plan`, before `_upsert_plugins`): parser-flagged entries (`unsafe_path`, `unknown_source`, `npm_source`) go straight to `failed` with that reason. Local entries are analysed and staged inside the sync while the clone exists, so they are `ready` in the sync response. External sources (`url`, `git-subdir`, `github`, codex rows) become `pending`; the sync never waits on a clone. An unchanged source key (same key and commit, `ready`, file present) is never re-fetched or re-queued. The one exception is a stored analysis that predates something the analyser reads (`_needs_reanalysis`: no `credentials` key, or a Cinna manifest but no `repositories` key): it is re-queued once with `snapshot_commit` cleared. The planner compares the plugin's resolved commit only, so a change to the marketplace entry alone (for example adding `mcpServers`) on an external plugin does not re-read it until that commit changes. `_upsert_plugins` copies the snapshot fields only when the entry dict carries them; staged archives are promoted in the `before_commit` hook.

**Source resolution** (`plugin_snapshot_source.resolve_source`, pure): the entry becomes a local path or a git root/subdir at a sha or ref; `npm` and unknown shapes are `unknown_source`. URLs pass `_normalize_public_git_url`, so an ssh and an https spelling of the same repo share one source key.

**Analysis** (`plugin_components.analyse_plugin_tree`, pure): reads the manifest (`.claude-plugin` or `.codex-plugin`) plus components declared inline in the entry, then skills, commands, agents, hooks, MCP servers (transport and runtime inferred, `${VAR}` env marked secret) and LSP servers. No components gives `no_components`; over 16 MB uncompressed gives `too_large`.

**Worker** (`PluginSnapshotWorker`, started in `main.py`, skipped under `TESTING`): the plugin rows are the queue. A tick every `PLUGIN_SNAPSHOT_TICK_SECONDS` (30) and on `kick()` after a sync claims `pending` rows with `FOR UPDATE SKIP LOCKED`, sets a claim id and a lease of `PLUGIN_SNAPSHOT_LEASE_SECONDS` (120), bumps `snapshot_attempts`. Rows of one repo and commit are grouped so it is fetched once; groups run in a `ThreadPoolExecutor` of `PLUGIN_SNAPSHOT_WORKERS` (3). A heartbeat renews in-flight leases every `PLUGIN_SNAPSHOT_HEARTBEAT_SECONDS` (30), so a killed process's rows return within about two minutes. The result is written compare-and-set under `FOR UPDATE` on `(snapshot_claim_id, snapshot_source_key)`; a row re-planned or deleted meanwhile discards the work, and the archive is promoted only once the lock is held. No advisory lock is used. Ref-only sources are resolved with `ls_remote_commit` first and skip the clone when unchanged.

**Failure handling**: fetch errors return the row to `pending` with a backoff of 30 s x attempts, until `PLUGIN_SNAPSHOT_MAX_ATTEMPTS` (5), then `failed` / `fetch_failed`, keeping the previous archive. Content failures (`no_components`, `unsafe_path`, `too_large`) clear the snapshot and are not retried. `drain_inline()` runs the whole queue synchronously under `TESTING`.

**Hardening**: one containment rule for every path (no symlink in any segment, no `..`, the resolved path stays inside the root). `fetch_tree` (`git_operations.py`) validates sha and ref, follows no redirects, and caps the fetch at `FETCH_TREE_MAX_BYTES` (16 MB) with a watchdog that kills git; external sources are public HTTPS, no SSH keys.

**Storage**: unchanged layout `<SKILL_STORAGE_DIR>/marketplace-skills/<mid>/<pid>/<sha>.tar.gz`, staging in `…/<mid>/.staging/<uuid>/`. `build_tree_archive(prefix, files)` in `skill_archive.py` is the shared builder (`build_skill_archive` is the `skills/<name>` case, byte-identical). A plugin entry keeps **one** digest: older files are pruned after commit under the row lock (`prune_except`). Skills-format entries keep their history.

**Admin UI**: the Plugins tab lists entries from the `/entries` route, shows each entry's snapshot state and components, offers a retry action, and refetches while rows are pending; the plugin detail page shows the full component lists and digest.

Live reference (`claude-plugins-official`, 315 entries): sync 4 to 6 s, external drain about 2 minutes.

## Services & Key Methods

**`backend/app/services/plugins/llm_plugin_service.py` — `LLMPluginService`**

Marketplace lifecycle:
- `create_marketplace()` — Creates the `LLMPluginMarketplace` record as `syncing` (`sync_started_at` now); the create route then schedules `run_marketplace_sync(marketplace_id, user_id)` (own session via `core_db.create_session`, never raises); generates temp name from URL until repo metadata is read.
- `repair_stale_status(session, marketplace)` — turns `syncing` older than `MARKETPLACE_SYNC_STALE_AFTER` (15 min) or a never-synced `pending` older than `MARKETPLACE_NEVER_SYNCED_AFTER` (2 min) into `error` with an explanatory `status_message`; a conditional update, returns whether it changed the row.
- `_clone_marketplace()` — `clone_repository` with a missing-branch error that names the branch.
- `sync_marketplace()` — Core sync method:
  1. Sets status to `syncing` and `sync_started_at` (allowed from every status).
  2. Optionally loads the SSH key via `SSHKeyService.get_decrypted_private_key()`; a set key that no longer resolves fails the sync.
  3. `temp_dir = tempfile.mkdtemp(prefix="cinna_marketplace_")`.
  4. `clone_repository(url, temp_dir, branch, ssh_key_path)`.
  5. `get_current_commit_hash(repo)`.
  6. The format's parser → metadata + plugin data dicts.
  6b. For a `skills` marketplace, each supported entry is staged as a snapshot archive (`MarketplaceSkillSnapshots.stage`); a tree over 16 MB uncompressed marks the entry unsupported with `too_large`.
  7. `_upsert_plugins(before_commit=…)` → writes to Postgres; the hook promotes the staged archives just before the commit and rolls back on failure, so a committed row never names a missing file.
  8. Updates marketplace `status`, `sync_commit_hash`, `last_sync_at`.
  9. After commit, the snapshot directories of entries the sync deleted are removed.
  10. `finally: shutil.rmtree(temp_dir, ignore_errors=True)` — discard clone.
- `_get_parser_for_type(marketplace_type)` — dict lookup over `claude` / `codex` / `skills`. **Raises `MarketplaceFormatError` on a miss** — it no longer falls back to the Claude parser. `MarketplaceCatalogError` subclasses it (`marketplace_catalog_unreadable`); `routes/llm_plugins.py` maps both to **422** with `{code, message}`.
- `_parse_claude_marketplace(repo_path)` — Reads `.claude-plugin/marketplace.json`, parses local and URL source types, returns `{"metadata": {...}, "plugins": [...]}`. Now also runs `_safe_entry_path` on each declared path (`unsafe_path` on escape).
- `_parse_codex_marketplace(repo_path)` / `_parse_skills_marketplace(repo_path)` — the two new parsers. Details in [agent_addons_tech](../../agents/agent_addons/agent_addons_tech.md#marketplace-parsers--backendappservicespluginsllm_plugin_servicepy).
- `_rename_link_snapshots()` / `_reattach_orphaned_links()` — keep an installed link's directory identity true across a marketplace rename and across an entry disappearing and coming back. Re-attaching requires the returning marketplace to name the **same repository** as the install's `snapshot_repository_url` (NULL fails closed), on top of the name snapshots and the `created_at` guard. Both wrapped so neither can fail a sync.

**Deletion safety:** because the parser raises *before* `_upsert_plugins` runs, and stale-row deletion lives only inside `_upsert_plugins`, an unreadable catalog **deletes nothing**.
- `_upsert_plugins()` — Compares parsed plugin list with existing DB records: inserts new, updates changed (by `name` key), deletes removed; updates `plugin_count`.
- `delete_marketplace()` — Deletes DB record + cascades to plugin rows, then removes `marketplace-skills/<marketplace_id>/` (`MarketplaceSkillSnapshots.remove_marketplace`). The git clone itself is still throwaway.

**Skill snapshots** — `backend/app/services/plugins/marketplace_skill_snapshots.py` (`MarketplaceSkillSnapshots`) with the shared deterministic tar.gz builder `backend/app/services/skills/skill_archive.py` (`build_skill_archive`, also used by catalog revisions; file list from the parser's own `_walk_files`, symlinks skipped).
- Layout: `<SKILL_STORAGE_DIR>/marketplace-skills/<marketplace_id>/<plugin_id>/<sha256>.tar.gz` — content-addressed, so an unchanged folder gives the same digest and no "update".
- Staging: during sync archives are written to `<SKILL_STORAGE_DIR>/marketplace-skills/<marketplace_id>/.staging/<uuid>/`, inside the marketplace dir, so marketplace and user delete also reclaim leftovers of a crashed sync.
- Metadata vs content: a superuser can read `skill_archive_sha256`/`skill_archive_size` of private marketplaces through `GET /plugins/{id}` (its existing rule) but still gets 404 `not_found` from `/skill-archive` — metadata only, never content.
- Retention: skills-format entries keep every digest that was ever current (no GC). Plugin-format entries keep the current digest plus every digest an `AgentPluginLink.installed_archive_sha256` pins (`prune_except(marketplace_id, plugin_id, keep: set[str])`, run under the row lock). Removed on marketplace delete, on user delete (`user_data_cleanup_service`) and when a sync removes the entry; that entry then answers `not_found` and, if it returns, gets a new id.
- Cap: 16 MB **uncompressed** (same constant as catalog packages) → `unsupported_reason=too_large`; `skill_archive_size` is the compressed size.
- Consumer: Cinna Desktop pins the digest in `marketplace_skills[]` of the agent manifest (kit contract 1.15.0, see [local_agent_kit](../local_agent_kit/local_agent_kit.md)).

Discovery:
- `discover_plugins(search, category, plugin_type)` — Queries `LLMPluginMarketplacePlugin` joined with `LLMPluginMarketplace` where `public_discovery=true` OR `owner_id = current_user`; supports text search on name/description/author/category. Reads Postgres only.

## Frontend Components

### Marketplace List Card (`MarketplacesCard.tsx`)

The list query refetches every 3 s while any row is `syncing`; the detail page and plugin page poll the same way.

- Rendered inside the `catalog` `HashTabs` entry of `/_layout/admin/server-configuration`; `/_layout/admin/marketplaces` is a redirect to `#catalog`. Detail pages (`marketplace/$marketplaceId.tsx`, `marketplace/plugin/$pluginId.tsx`) use `goBack` with fallback `/admin/server-configuration#catalog`, and navigate there after a delete.
- Query key: `["marketplaces"]` via `LlmPluginsService.listMarketplaces({ includePublic: true })`
- Card title **"Addon Marketplaces"** (`Store` icon); no admin-menu entry any more
- Half-width card rendering compact `MarketplaceRow` rows (status dot, name, flags, info tooltip; named spinner while deleting/syncing and clicks ignored) through `ListRow`, 5 per page via `Common/CompactPager` (`marketplaceColumns` and the `DataTable` are gone); the `AddMarketplace` button (visible "Add", accessible name "Add marketplace") sits in the card header; empty state "No marketplaces yet."
- `useQuery` with the card's own error state (no suspense), so a failed fetch does not blank the tab

### `MarketplaceRow.tsx`

Replaces the old `marketplaceColumns.tsx` table definitions. One `ListRow` per `LLMPluginMarketplacePublic`: status dot (connected / pending / error / disconnected), the name linked to `/admin/marketplace/$marketplaceId`, icon flags with tooltips for format (labels shared with the create dialog via `frontend/src/utils/marketplace.ts`) and visibility (Public / Private from `public_discovery`), and an info tooltip with repository URL and plugin count. `MarketplaceActionsMenu` (view details, sync now, delete with confirm dialog) is the row menu. While a delete or sync is pending (`useMarketplaceSync` reports it per row) the row shows a named spinner and ignores clicks; modified clicks are left to the browser.

### `AddMarketplace.tsx`

Dialog triggered from page header. Fields:
- `url` — Required, validated against HTTPS or SSH git URL pattern (`/^(https?:\/\/.+|git@[^:]+:.+)$/`)
- `type` — **Format** `Select` (three options, default `claude`) with a `text-xs text-muted-foreground` help line naming the file each format expects. One dialog, one section — the format changes only the help sentence, never the field set
- `ssh_key_id` — Optional select from `SshKeysService.readSshKeys()` (loaded lazily when dialog opens); "none" value mapped to `undefined` in submit

Dialog title: **"Add addon marketplace"**.

Mutations: `LlmPluginsService.createMarketplace()` → invalidates `["marketplaces"]` on settled.

### Marketplace Detail Page (`$marketplaceId.tsx`)

- Route: `/_layout/admin/marketplace/$marketplaceId`
- Query key: `["marketplace", marketplaceId]` via `LlmPluginsService.getMarketplace()`
- Page header: marketplace name + dropdown menu (Sync Now / Delete Marketplace)
- Tabs: `HashTabs` with `configuration` (default) and `plugins`
- Delete: `AlertDialog` confirm → `LlmPluginsService.deleteMarketplace()` → navigate back to list

### `MarketplaceConfigurationTab.tsx`

Read-only display of all marketplace fields: URL, branch, SSH key presence, type, `public_discovery` switch, plugin count, last sync timestamp, last commit hash (first 8 chars), owner name/email, description, status message.

Editable:
- `public_discovery` — Inline `Switch` → `LlmPluginsService.updateMarketplace({ public_discovery })` → invalidates `["marketplace", id]` and `["marketplaces"]`

Actions:
- **Sync Marketplace** button → `LlmPluginsService.syncMarketplace()` → invalidates `["marketplace", id]`

### `MarketplacePluginsTab.tsx`

Displays plugins for this marketplace. Only renders when `marketplace.status === "connected"`.

Data: calls `LlmPluginsService.discoverPlugins({})` (all accessible plugins), then filters client-side by `plugin.marketplace_id === marketplaceId`. Query key: `["marketplace-plugins", marketplaceId]`.

Table columns: Name (linked to plugin detail `/admin/marketplace/plugin/$pluginId`), Description (truncated to 80 chars), Author, Type (`Local` / `Remote` badge based on `source_type`), **Supported** (tone dot + label on `--success` / `--destructive`, with the `unsupported_reason` sentence in a `Tooltip`) and **Skills** (the entry's skill count from `config`).

An error branch (`QueryErrorAlert` with Retry) was added on touch — the tab previously had none, so a failed query was indistinguishable from an empty catalog.

> **Known gaps here, accepted in review rather than fixed:** this table is a hand-rolled `Table` rather than the shared `DataTable` the UI specification named, `Common/StatusDot` still is not extracted although the tone dot now has three consumers, and the per-plugin **detail** route still has no query-error branch.

Empty states:
- Marketplace not connected → instruction to sync in Configuration tab
- Connected but no plugins → instruction to sync

## React Query Keys

| Key | Purpose |
|-----|---------|
| `["marketplaces"]` | Full marketplace list |
| `["marketplace", marketplaceId]` | Single marketplace detail |
| `["marketplace-plugins", marketplaceId]` | Plugin list for a marketplace (filtered from discover) |

All three sync call sites (the Configuration tab's button, the detail page's header menu, the list's row menu) go through the single `frontend/src/hooks/useMarketplaceSync.ts` mutation. They previously each carried their own `onSuccess` and had drifted to three different invalidation sets, so a re-sync of an already-connected marketplace left the entries table showing the previous sync's Supported reasons and Skills counts until a page reload.
| `["ssh-keys"]` | SSH keys for AddMarketplace dialog (lazy) |

## Security

- All marketplace mutation endpoints (`POST`, `PUT`, `DELETE`, `sync`) are guarded by `get_current_active_superuser` dependency — non-admin users cannot create or modify marketplaces
- `GET /marketplaces` and `GET /discover` filter by ownership or `public_discovery=true` so users only see their own or explicitly shared marketplaces
- SSH key IDs reference the `user_ssh_keys` table; private key material is never included in API responses
- Only snapshot archives (never a checkout) are stored on the backend filesystem under `marketplace-skills/`; everything else is git coordinates in Postgres. The archive routes serve content on the discover rule with no superuser bypass
- **SSH URLs for public hosts are auto-normalized**: A marketplace (or an external `url`-type plugin) may be registered with an SSH-form Git URL (e.g. `git@github.com:org/repo.git`). When the git coordinates are later resolved for the plugin manifest, `LLMPluginService._normalize_public_git_url` rewrites such URLs for `github.com`, `gitlab.com`, and `bitbucket.org` to their HTTPS equivalents so the agent-env container (which has no SSH key for these hosts) can clone public repos without authentication. URLs for unrecognized or private hosts are left unchanged.
