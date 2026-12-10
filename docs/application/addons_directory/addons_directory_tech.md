# Addons Directory — Technical Reference

## File Locations

- Models: `backend/app/models/addons/directory.py` (`DirectoryEntry`, `DirectoryRef`, `DirectoryPublisher`, `DirectoryOrigin`, `DirectoryRequires` (`credentials`, `repositories: [PluginRepositoryNeed]`, `mcp: [PluginMcpNeed]`, both types from `backend/app/models/plugins/llm_plugin.py`), `McpConnectDescriptor`, `AddonsPolicy`, `AddonsDirectoryPublic`), `backend/app/models/mcp/mcp_directory_entry.py` (`McpDirectoryEntry` table, `Create` / `Update` / `Public` / `EntriesPublic`, `McpDirectoryAccessUpdate`, `McpDirectoryImportResult`)
- Migration: `backend/app/alembic/versions/ab48f9755987_addons_directory_and_mcp_directory.py` (table `mcp_directory_entry`, column `server_config.addons_directory_version`)
- Routes: `backend/app/api/routes/addons.py`, `backend/app/api/routes/mcp_directory.py`
- Services: `backend/app/services/addons/addon_directory_service.py`, `backend/app/services/addons/directory_version.py`, `backend/app/services/addons/summary.py`, `backend/app/services/mcp/mcp_directory_service.py`
- Slot matching: `backend/app/services/plugins/plugin_credential_slots.py` (`merged_credential_slots`, `OAUTH2_APP_TYPE`), `backend/app/services/credentials/oauth_app_match.py` (`rank_apps`)
- Config: `MCP_DIRECTORY_INDEX_URL` in `backend/app/core/config.py` (default `https://opencinna.io/.well-known/mcp_registry/index.json`)
- Frontend: `frontend/src/components/Admin/McpDirectory/McpDirectoryCard.tsx` (half-width card on Server Configuration → Catalog; compact `McpEntryRow` list, 5 per page via `CompactPager`; Import and "Add" (accessible name "Add MCP server") in its header), `frontend/src/routes/_layout/admin/mcp-directory.tsx` (redirect-only to `/admin/server-configuration#catalog`); no `AdminMenu.tsx` entry
- Tests: `backend/tests/api/addons/` (`addons_directory_test.py`, `mcp_directory_test.py`, `marketplace_access_test.py`, `README.md`), helpers `backend/tests/utils/addons.py`

## API

| Method and path | Auth | Notes |
|---|---|---|
| `GET /api/v1/addons/directory` | `CurrentUser` | Query `search`, `kind` (`skill`/`plugin`/`mcp`), `category`, `source`, `runs_on=desktop`, `skip`, `limit` (1..5000). Sets `ETag`; `If-None-Match` match returns 304 |
| `GET /api/v1/mcp-directory/entries` | superuser | All entries including banned, ordered by title |
| `POST /api/v1/mcp-directory/entries` | superuser | Create a manual entry |
| `PUT /api/v1/mcp-directory/entries/{entry_id}` | superuser | Update; changing transport does not require nulling the other field |
| `DELETE /api/v1/mcp-directory/entries/{entry_id}` | superuser | Imported entries return on the next import |
| `PUT /api/v1/mcp-directory/entries/{entry_id}/access` | superuser | Body `access` (`default`/`banned`), optional `reason` (kept only when banned); records who and when |
| `POST /api/v1/mcp-directory/import` | superuser | Returns `McpDirectoryImportResult` |

MCP directory errors are `detail = {code, message}`: 404 `entry_not_found`, 409 `name_taken`, 422 `invalid_entry` / `index_version_unsupported`, 502 `index_fetch_failed` / `index_too_large` / `index_invalid`.

Capability search (`/capabilities/*`) is a second consumer of the same per-user index: `AddonDirectoryService.rank_terms` (per-token ranking; `rank` is unchanged) and `source_id` on the indexed entry were added for it. See [capability discovery](../capability_discovery/capability_discovery_tech.md). `AddonsPolicy.agent_proposals` is filled in `policy_for` from `ServerConfig.addons_agent_proposals`, and the field is in `ADDONS_POLICY_FIELDS`, so changing it bumps the directory version.

## Service layer

`AddonDirectoryService` (`addon_directory_service.py`):
- `directory(session, user, DirectoryQuery)`: index, filter, rank, page, policy, ETag.
- `build_index`: `_catalog_entries` (`SkillCatalogService.list_catalog`, drops unlisted unless `can_manage`, digest `sha256:<content_hash>`, archive path `/skills/packages/{id}/revisions/{n}/download`), `_marketplace_entries` (join with `LLMPluginMarketplace` under `LLMPluginService._discoverable_clause`, archive path `/llm-plugins/plugins/{id}/archive?sha256=`), MCP rows from `McpDirectoryService.visible_entries`.
- `_marketplace_requires(plugin, components, oauth_app_for)` / `_oauth_app_resolver(session)`: `repositories` and `mcp` are the validated `PluginComponents` the row already built (empty when it has none; no extra parsing, no extra fetch). Marketplace rows get `DirectoryRequires(credentials=[SkillCredentialRequirementPublic(slot, type, description, provided_by="user", source, oauth_app)])` from `merged_credential_slots(plugin.components)`; the resolver reads enabled OAuth apps once per build, on the first `oauth2_app` slot, and ranks with `rank_apps`. `OAuthAppService` create/update/delete bump `AddonsDirectoryVersion`, which keys the cache.
- `index_for`: cache `{(user_id, version): (built_at, entries)}`, TTL 60 s (`CACHE_TTL_SECONDS`), 256 entries LRU; `clear_cache()` for tests.
- `apply_filters`, `match_tier`, `rank`, `policy_for` (reads the four `ServerConfig.addons_*` flags), `etag_of` (`"` + first 32 hex of sha256 of the sorted-key JSON of data, count, policy + `"`).
- Catalog `runs_code` is cached per immutable revision id; a missing snapshot on disk is not cached.

`AddonsDirectoryVersion.bump(session)` increments the column inside the caller's transaction without committing (a bare `UPDATE`); `current(session)` reads it. Callers: `LLMPluginService` (marketplace create/update/delete, sync, a status path), `plugin_snapshot_worker` (batches that changed a row), `SkillCatalogService` (publish, update, delist, grants), and every write in `McpDirectoryService`.

`McpDirectoryService`: CRUD with `_validate` (transport vs url/package, HTTPS, env names), `set_access`, `fetch_index` (`httpx`, `follow_redirects=False`, `INDEX_TIMEOUT_SECONDS`, `INDEX_MAX_BYTES` = 1 MB, `INDEX_DEADLINE_SECONDS` = 20), `apply_index` (new rows inside a savepoint so a racing manual create of the same name only skips that row; bumps the version only if something changed), `_map_index_server`, `to_directory_entry`. Import-owned columns are listed in `_INDEX_FIELDS`.

## Models

`McpDirectoryEntry` (`mcp_directory_entry`): `name` (unique slug, becomes the entry `name` and the id seen by the index), `title`, `description`, `icon_url`, `categories` (JSON), `transport` (`stdio|http|sse`), `url`, `package` (JSON: registry, name, version, args), `auth` (`none|oauth|bearer|env`), `env` (JSON of name, secret, description), `homepage`, `publisher_name`, `verified`, `source` (`manual|opencinna`), `source_ref`, `access` (`default|banned`), `access_reason`, `access_changed_by_id` (FK user, SET NULL), `access_changed_at`, `created_by_id`, timestamps.

## Frontend

The admin MCP Directory card lists entries, offers an add wizard, edit, ban/unban, delete and an import dialog; it uses the generated client services for the `mcp-directory` tag.

The add wizard and the edit Sheet share one controlled draft model and validator (`components/Admin/McpDirectory/mcpEntryDraft.ts`) instead of react-hook-form: the form's shape changes with the transport and the env list is a repeating group, both surfaces render the same field components, and the edit Sheet's dirty tracking and partial update (only changed fields are sent, never `null` on a required one) are computed by comparing wire bodies. The validator mirrors the service's rules and caps so most refusals appear beside the field. The ban dialog (`components/Admin/Addons/BanEntryDialog.tsx`) is generic so the marketplace entries list can reuse it.

## Hidden marketplace entries

`_marketplace_entries` joins `PluginAccessService.entry_visible_clause()`, so entries hidden by the marketplace access mode or a ban never reach the index. See [plugin marketplaces tech](../plugin_marketplaces/plugin_marketplaces_tech.md).
