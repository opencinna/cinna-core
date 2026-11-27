# Agent Details: Technical Reference

Business rules: [Agent Details](agent_details.md).

## File Locations

- Models: `backend/app/models/agents/agent_details.py` (`AgentDetailsPublic`, `AgentDetailsGenerated`, `DetailsWarning`); cache columns on `backend/app/models/environments/environment.py` (`AgentEnvironment`)
- Package `backend/app/services/agents/agent_details/`:
  - `custom_file.py`: reserved paths, `FileProbe`, `resolve_custom`, `normalise_html`, `serve_content` (pure)
  - `html_tokens.py`: the linear tokenizer `normalise_html` uses to find real tags (pure)
  - `cadence.py`: `describe_cron` (pure)
  - `generator.py`: `DetailsFacts`, `render_markdown` (pure)
  - `service.py`: `AgentDetailsService` (catalog, desktop commit and live paths), `cache_headers`, `etag_matches`
  - `cache.py`: `AgentDetailsCacheService` (live env cache)
- Routes: `backend/app/api/routes/catalog_items.py` (`get_catalog_item_details`), `backend/app/api/routes/agents.py` (`get_agent_details`), publish notices in `backend/app/api/routes/installs.py`
- Registry: `backend/app/services/environments/synced_files.py` (`agent_details_html`, `agent_details_md`, pull-only); handler wiring in `backend/app/main.py`; env-core watch list in `backend/app/env-templates/app_core_base/core/main.py` (`_WATCHED_FILES`)
- Git blob read: `GitRepoStorage.read_blob_at` in `backend/app/services/library/git_repo_storage.py`
- Migration: `backend/app/alembic/versions/32f96c9f24b7_add_agent_details_cache_to_agent_.py`
- Builder prompt: `backend/app/env-templates/app_core_base/core/prompts/AGENT_DETAILS_GUIDE.md` (generated copy of kit guide 16, see [Local Agent Kit tech](../local_agent_kit/local_agent_kit_tech.md)); pointer line in `BUILDING_AGENT.md`
- Frontend: `frontend/src/components/AgentDetails/` (`AgentDetailsCard`, `AgentDetailsBody`, `AgentDetailsView`, `AgentDetailsMarkdown`, `AgentDetailsExpandDialog`, `AgentDetailsPreviewCard`, `AgentDetailsOwnerDialog`, `useAgentDetails.ts`); hosts `frontend/src/components/Install/InstallPage.tsx`, `frontend/src/routes/_layout/catalog/items/$uuid.tsx`, `frontend/src/components/Agents/AgentBundleTab.tsx`, `frontend/src/components/Agents/AgentConfigTab.tsx`
- Tests: `backend/tests/api/agents/core/agents_details_test.py`, `backend/tests/api/catalog/catalog_item_details_test.py`, `backend/tests/api/catalog/catalog_desktop_details_test.py`, `backend/tests/unit/test_agent_details_cache.py`, `backend/tests/unit/test_agent_details_generator.py`, `backend/tests/unit/test_agent_details_resolution.py`, helper `backend/tests/utils/agent_details.py`; e2e `frontend/tests/e2e/agentDetails.e2e.mjs`

## API (JWT; desktop and mobile OAuth tokens included)

| Route | Notes |
|-------|-------|
| `GET /api/v1/catalog/items/{item_uuid}/details?revision_number=` | `AgentDetailsPublic`; `revision_number` int >= 1, default latest catalog version. 404 `{"detail": "Catalog item not found"}` (same body as `GET /catalog/items/{item_uuid}`) for no access, unknown uuid, a skill, no catalog versions, an unknown or non-catalog `revision_number`. Access goes through `CatalogItemService.visible_item` |
| `POST /api/v1/agents/{id}/details/refresh` | `AgentDetailsPublic` after `AgentDetailsService.refresh_for_agent`: a fresh bounded read of the running environment, then the same answer as the GET. Same 404 and ETag headers as the GET. Never starts an environment; a stopped environment, timeout or adapter error answers from the cache; an installed bundle answers from its installed revision unchanged |
| `GET /api/v1/agents/{id}/details` | `AgentDetailsPublic`; owner or active superuser, else 404 `{"detail": "Agent not found"}` (where `read_agent` answers 400 to a non-owner) |

Both send `ETag` and `Cache-Control: private, no-cache`; an `If-None-Match` containing the ETag (comma
separated list allowed; RFC 9110 weak comparison, so `W/` prefixes and `*` match) answers 304 with the same headers. The ETag is `"sha256-<hex>"` of the canonical
JSON of the body without `etag`. The web client never sends `If-None-Match`.

`AgentDetailsPublic`: `source` (`custom`|`generated`), `format` (`html`|`markdown`), `content`, `generated`
(`{format: "markdown", content}`), `warnings` (`both_present`|`too_large`|`invalid_encoding`),
`revision_number` (null for live data), `etag`. With `source="generated"`, `content` equals
`generated.content`. The shape is the cross-repo contract, so no extra keys.

Discovery: `GET /.well-known/cinna-desktop` (`cinna_desktop_discovery` in `app/main.py`) and
`GET /.well-known/cinna-app` (mobile, top level beside `app_auth_enabled`) both add
`"agent_details": 1`.

## Resolution (`custom_file.py`)

`FileProbe(exists, size, data)`: `data` is read bounded to `MAX_DETAILS_BYTES + 1` (1 MiB cap) and is
`None` when missing or already over the cap by `size`. `resolve_custom(html, md)` returns
`CustomResolution(format, text, warnings, rejected)`: HTML first, then markdown; oversize gives
`too_large`; a failed strict UTF-8 decode or a NUL byte gives `invalid_encoding`; whitespace-only is absent;
two present files add `both_present`. `rejected` (path to code) feeds publish notices only.
`normalise_html` finds tags with `html_tokens.tokens`, a linear (O(n)) scanner that follows the WHATWG
tokenizer: comments end at `-->`, `--!>`, `<!-->` or `<!--->`; bogus comments and doctypes at the next `>`;
attribute values may be double-quoted, single-quoted or unquoted, and a quoted value may hold `>` or `<!--`;
`script`, `style`, `title`, `textarea`, `xmp`, `iframe`, `noembed` and `noframes` are raw text up to
`</name` plus whitespace, `/` or `>`. It leans towards markup where the tree builder decides: `<noscript>`
is markup (clients render with scripting off), and from the first `<svg>`/`<math>` start tag on nothing is
raw text again (foreign content is sticky, so a browser leaving it early can only cause over-removal). Tags
inside `<template>` are flagged inert (any `<template>` opens, any `</template>` closes); the viewport check
skips them, but `_remove_refresh_meta` does not. It cuts every `<meta>` whose first `http-equiv`
(entity-decoded, case-insensitive) is `refresh`; the text between cuts is copied as is (a page without one
stays byte-identical), except that a single space is left when a cut would join a text `<` to a tag start.
The page is then re-scanned, and `CSP_META_TAG` goes right after the opening `<head>`, which counts only when
preceded by a BOM, whitespace, doctypes, comments and `<html>`. A missing head is created after those, else
at the start. `VIEWPORT_META_TAG` is added unless a live `<meta>` has `name` equal to `viewport`. Normalisation runs at serve time, so a rule change needs
no refetch. The ETag is the hash of the answer body, whose `content` is the normalised page, so it follows
the served bytes. Every data path hands probes to `resolve_custom`, so precedence lives in one place.

## Sources per path (`service.py`)

| Path | Entry | Custom file | Facts |
|------|-------|-------------|-------|
| Cloud catalog version | `for_catalog_item` -> `_facts_from_revision` | revision snapshot tree (`_probe_snapshot_file`) | revision columns (`description`, `entrypoint_prompt`, `example_prompts`, `schedules`, `skills_summary`, `required_credential_specs`, `plugin_specs`, `release_notes`, `webapp_enabled`, `agent_api_enabled`), `docs/CLI_COMMANDS.yaml` from the snapshot; plugin descriptions and MCP server names from the current marketplace plugin row, plugins ordered by name; dashboards = skills with `has_dashboards`; no webhooks, no handovers | <!-- nocheck -->
| Desktop catalog version | `_facts_from_desktop_commit` | `GitRepoStorage.read_blob_at(git_repo_id, git_commit_sha, path, cap)` | full `cinna-agent.json` and `docs/` blobs at the commit (the stored `revision.manifest` is a projection without schedules, handovers, features and MCP servers); handovers listed by `target_slug` for entries without `target_kind` |
| Own agent / publisher install | `for_agent` -> `_facts_from_agent` | `_custom_from_cache` (env columns) | `Agent` row, schedules with a paused flag, env skills and CLI-command caches, enabled plugin links (catalog skill pins excluded), enabled webhooks and handover targets, credential specs from `PublishService.collect_credential_specs` |
| Installed bundle | `for_agent` with `_installed_revision` | installed revision snapshot (or git commit for a desktop revision) | live facts, but credentials from the installed revision's `required_credential_specs` (live links point at the installer's own credentials) and `revision_number` is the installed revision's |

`for_catalog_item` picks `bundle.latest_revision_id` when it is a catalog-origin revision
(`CATALOG_REVISION_ORIGINS`), else the highest catalog-origin number. A revision with `snapshot_path` is a
cloud revision; without it, a desktop one. Cadence is built from `cron_string` only
(`describe_cron`; unknown shapes read "On a custom schedule (`<cron>` UTC)").

`generator.render_markdown(DetailsFacts)`: sections in fixed order (About, How to start, Things you can ask,
Commands, Runs on its own, Skills and plugins, Connects to, Also offers, What's new); empty sections are
dropped (How to start also when the stripped entrypoint equals `ENTRYPOINT_PLACEHOLDER`), none at all gives `EMPTY_SUMMARY`. `DetailsFacts` has no prompt or secret field. Author text is
escaped (`\ [ ] < >`), block markers neutralised.

## Live cache (`cache.py`)

Columns on `agent_environment` (all nullable, no backfill): `agent_details_format` (String 16),
`agent_details_content` (Text, raw winner), `agent_details_warnings` (JSON), `agent_details_fetched_at`,
`agent_details_error` (String 256, `adapter_error` or `timeout`). Same shape as the CLI-commands cache.

- `AgentDetailsCacheService.fetch(env)`: probes both paths through the env adapter, resolves, persists. Both
  absent clears the cache. An adapter error records `agent_details_error` and keeps the previous copy.
- `fetch_bounded(env, db_session, timeout=REFRESH_TIMEOUT_SECONDS)`: `fetch` under `asyncio.wait_for` (10 s); never raises. A timeout persists `agent_details_error="timeout"` and the previous copy stays; any other error is logged at warning and returns `None`. Used by `refresh_after_action` and by the owner's refresh.
- `refresh_after_action(env, force)`: best-effort, built on `fetch_bounded`; skipped inside a 30 s per-env window (process-global
  `_rate_limit_lock`) unless `force`. Forced by `EnvironmentLifecycleManager` at environment start and by the rebuild command (`_rebuild_environment_background`) after the rebuild.
- `handle_post_action_event(event_data)`: forced when the event type is in `_FORCING_EVENT_TYPES` (`STREAM_COMPLETED`, `STREAM_ERROR`, `STREAM_INTERRUPTED`, `CRON_COMPLETED_OK`, `CRON_ERROR`: the end of an action, when the agent may have written the file; the 30 s window opened by the activation pull used to swallow it), when `changed_files` names `docs/AGENT_DETAILS.html` or <!-- nocheck -->
  `.md` (env-core watches both; only environments rebuilt with the two watched paths report them), or when a `WORKSPACE_FILES_CHANGED` names no files (legacy alias, older env image). Other events (`ENVIRONMENT_ACTIVATED`, `CRON_TRIGGER_SESSION`, a watcher signal naming other files) stay rate-limited. Failures are logged at warning. Registered in the `app/main.py` lifespan for each pull-only `SyncedFile`
  key through `_PULL_ONLY_HANDLERS`; the two keys share one handler, so the loop registers each distinct
  handler once per event.
- `AgentDetailsService.refresh_for_agent(session, user, agent_id)` (async): after the `for_agent` ownership check, calls `fetch_bounded` only when the agent is not an installed bundle and its active environment is `running`, then returns `for_agent` in the threadpool. Persisted `agent_details_error` values: `adapter_error`, `timeout`.
- Readers use `_custom_from_cache`; the adapter is never called on a read. `STREAM_INTERRUPTED` is among the post-action events registered for every pull-only cache.

## Publish notices

`AgentDetailsService.publish_notices(revision) -> list[str]`: resolves the new snapshot and returns one
sentence per problem. `publish_agent` in `installs.py` appends them to the existing `publish_notices`
response field (no new field). Git-source auto-publish (`GitSourceService`, push with `also_publish_bundle`)
logs them with `logger.warning`.

## Frontend

`useAgentDetails.ts`: `useCatalogItemDetails(itemUuid, revisionNumber?)` (key
`["catalog","items",uuid,"details",rev|"latest"]`, keeps the previous version's data while a pinned one
loads) and `useAgentDetails(agentId)` (key `["agent", id, "details"]`, covered by publish invalidation). A 404
resolves to `null` and the card hides; other errors retry once.
`AgentDetailsCard` takes `variant` (`card` default, `plain` for the catalog item page: no card or header, Expand only). `useRefreshAgentDetails(agentId)` is a mutation on `POST /agents/{id}/details/refresh` (404 resolves to `null`) that writes its result into the `useAgentDetails` query entry. `AgentDetailsPreviewCard` Refresh calls it (`isRefreshing` = mutation pending or query fetching). `AgentDetailsOwnerDialog` (opened from the settings Information card in `AgentConfigTab`) mounts its body only while open, fires the mutation once per open, shows a loading state instead of cached data, then `AgentDetailsBody` with the Publisher's page / Platform summary switch (generated-only pages get a hint to ask the building agent for a custom page).
`AgentDetailsView` renders HTML in `<iframe srcDoc sandbox="allow-popups allow-popups-to-escape-sandbox"
referrerPolicy="no-referrer">`. It calls `frameDocument(content, resolvedTheme)` (`frameTheme.ts`, `resolvedTheme` from `useTheme()`) once, memoised on content and resolved theme (a theme change makes a new `srcDoc`), and gets `{doc, scheme}`. The iframe carries `bg-white [color-scheme:light]` for scheme `light` or `bg-background [color-scheme:dark]` for `dark`. The CSS `color-scheme` must equal the page's scheme inside it: the app sets none of its own, so on a mismatch Chromium paints its own opaque canvas (`#121212` for a dark page) over the frame's background.
Markdown goes through `AgentDetailsMarkdown`, a dedicated `react-markdown` + `rehype-sanitize` file (never `rehype-raw`; http(s) links only, opened outside the app; images as alt text).
`frameLinks.ts` (`neutraliseFrameLinks`, `DOMParser`) makes the frame never navigate (C5): `https:` `<a>`/`<area>` get `target="_blank" rel="noopener noreferrer"`, `#fragment` links stay, every other href is removed, `<base>` and form actions are dropped. HTML serialisation does not always round-trip (mis-nested `<form>`/`<math>` can hide an `<a>` as text on one parse and make it live on the next), so the rewrite repeats on its own output until a pass changes nothing, capped at `MAX_PASSES` (4); a page that never settles becomes `UNSETTLED_FRAME_PAGE`, an empty page. A page using the obsolete `<plaintext>` element never settles (each serialisation adds a literal `</plaintext>` inside its raw text) and so shows empty; benign pages settle in 2 passes, mis-nested markup in up to 3, so `MAX_PASSES` must stay at 4 or more.
`frameTheme.ts` rewrites the page for the app theme (C6). `frameDocument` neutralises links, then parses that text once to both decide the scheme and apply the theme (so the scheme it returns always equals the meta in the page), then neutralises links again because the theme pass serialises once more. The page is dark-capable, and keeps the app's theme, when `prefers-color-scheme`, `color-scheme` or `light-dark(` occurs in a `<style>`'s contents or a `style`/`media` attribute value, or it has a `<meta name="color-scheme">`; body text, hrefs and comments outside style do not count, and any other page is `light` (`frameScheme` exposes the same test). In `<style>` contents and `media` attributes each `(prefers-color-scheme: dark|light)` becomes `(min-width: 0px)` when it names the effective scheme and `(max-width: 0px)` otherwise (valid features, so `not` and query lists still evaluate; the bare `(prefers-color-scheme)` stays). A `color-scheme` declaration in `<style>` or `style=""` (the property preceded by the start of the text, `{`, `;`, whitespace or a comment's closing `*/`, with a keywords-only value ending at `!`, `;`, `}` or the end) naming both `light` and `dark` becomes `color-scheme: <effective>`; a single-scheme value stays. A `color-scheme` inside a CSS comment or string is not a declaration and is not rewritten, and only a `<style>`'s direct text nodes are rewritten (an SVG `<style>` with child elements is not flattened). Every `<meta name="color-scheme">` is replaced by one with the effective scheme directly after the CSP meta, which stays first. Body text is never touched. Tests: `npm run test:agent-details:ui` (`tests/agentDetailsFrameLinks.test.mjs`, `tests/agentDetailsFrameTheme.test.mjs`, fixtures in `frontend/tests/fixtures/agentDetailsTheme/`); the e2e spec `tests/e2e/agentDetails.e2e.mjs` renders each fixture with the
app theme opposite to the browser's and switches theme with the pane open).

## Migration

One migration, `32f96c9f24b7`, down revision `9986644467ab`: five nullable columns on `agent_environment`.
