---
feature: plugin_marketplaces
domain: application
one_liner: "Lets admins register Git marketplaces of plugins and skills that users install into agents, snapshotting each entry with its components for download."
docs:
  tech: plugin_marketplaces_tech.md
---
# Addon Marketplaces

> The admin surface is called **Addon Marketplaces** (card title, create dialog). It is the Addon Marketplaces card on Server Configuration → Catalog; `/admin/marketplaces` only redirects there, and the detail pages go back to it. The feature id, the legacy route (`/admin/marketplaces`) and every table name stay `marketplace` / `plugin`. "Addon" is the presentation-layer umbrella over plugins and skills — see [agent_addons](../../agents/agent_addons/agent_addons.md).

## Purpose

Allows platform admins to register Git-based repositories (marketplaces) that make curated catalogs of **plugins and skills** available to users across the platform. Marketplaces are the supply side of the plugin system — they provide the metadata (including Git coordinates) that agents use to install entries. Agents consume them via the agent_plugins feature.

## Core Concepts

- **Marketplace** — A Git repository registered by an admin, in one of **three formats** (see [Marketplace formats](#marketplace-formats)). A `claude` repository contains a `.claude-plugin/marketplace.json` catalog; a `codex` repository an `.agents/plugins/marketplace.json`; a `skills` repository has no catalog file at all and is walked as a directory of `SKILL.md` folders.
- **Supported / unsupported entry** — A sync-time verdict on whether *this platform's containers* can install an entry. Recorded as `supported` plus a stable `unsupported_reason` code. Unsupported entries are still listed — hiding them would make a half-broken marketplace look empty — but installing one is refused.
- **Sync** — The process of cloning the marketplace repo to a **throwaway temp directory**, parsing the catalog to extract plugin metadata and Git coordinates, writing those to Postgres, and then discarding the clone. Skills-format entries are additionally snapshotted into a content-addressed archive (see Business Rules); no clone or plugin file cache is kept.
- **Public Discovery** — Flag that controls whether a marketplace's plugins are visible to all users on the platform or only to the owner.
- **Marketplace Status** — Lifecycle state of the connection to the Git repo: `pending` (never synced) → `syncing` (a sync is running) → `connected` / `error` / `disconnected`. Clients that switch on the status treat an unknown value as `pending`.
- **SSH Key** — Optional reference to a stored SSH key for accessing private Git repositories.
- **Git Coordinates** — The `url`, `commit_hash`, `source_path`/`source_url`, and branch stored in Postgres for each plugin. These are what the container uses at install time to fetch plugin files — not a cached copy.

## What Changed (Resilient Plugin System)

Previously, marketplace sync populated a persistent cache directory on the backend container (`/app/data/marketplaces`). Plugin files were read from this cache and pushed as base64-encoded bytes to agent environments. When the backend container was recreated, the cache was lost; the DB still said `connected`; plugin file pushes silently failed; `settings.json` referenced directories that were never created.

Now, sync uses a **throwaway temp clone**: the repo is cloned to `tempfile.mkdtemp()`, parsed, Postgres is updated with git coordinates, and the clone is deleted in a `finally` block. There is no `/app/data/marketplaces` directory. Plugin files are never held by the backend. At install time, the agent container itself fetches plugin files directly from the Git URL at the pinned commit.

This means marketplace sync is now purely a metadata operation — fast, stateless, and with no persistent footprint.

## User Stories / Flows

### Admin: Register a Marketplace
1. Admin opens Server Configuration → **Catalog**, finds the **Addon Marketplaces** card and clicks "Add marketplace".
2. Enters Git repo URL, picks the **Format** — "Claude plugins" (default) · "Codex plugins" · "Skills repository", with a help line naming the file each expects — optional branch (defaults to main), and optionally selects an SSH key for private repos.
2b. Optionally clicks **Check connection**: core probes the repository the way sync will (see [Connection check](#connection-check)) and lists coded problems, some with a one-click fix. Saving with problems asks for confirmation; it is never blocked. Next to the SSH key picker, **New key** generates a key in place and selects it ([SSH Keys](../ssh_keys/ssh_keys.md)).
3. Backend creates a `LLMPluginMarketplace` record as `syncing` and schedules the initial sync as a background job right after the response; the list and detail pages poll while any row is `syncing`.
4. Sync clones the repo to a temp dir, runs the parser **for that format**, extracts metadata and entry records (with git coordinates and a `supported` verdict per entry), writes them to Postgres, and discards the clone.
5. Marketplace status changes to `connected` on success or `error` on failure. A catalog that cannot be read fails **without deleting any existing entry**.

### Admin: Check a marketplace connection
1. In the create dialog, or from the marketplace's configuration, the admin runs **Check connection** (superuser only).
2. The result lists problems with a plain-language message; a problem with a fix offers one click that sets the URL or branch and checks again. A saved marketplace can be checked with the values the admin just typed.

### Admin: View Marketplace Plugins
1. Admin opens a marketplace detail page and clicks the Plugins tab.
2. A read-only list of all entries parsed from the catalog is shown with source type, category, version, a **Supported** cell (tone dot + label, with the `unsupported_reason` sentence in a tooltip) and a **Skills** count — all from Postgres.

### Admin: Re-sync a Marketplace
1. Admin clicks the sync button on the marketplace detail page.
2. Backend temp-clones latest commits, compares with `sync_commit_hash`, upserts changed plugins, removes deleted ones, discards the clone.
3. `sync_commit_hash` is updated to the current HEAD. This enables `has_update` detection for installed agent plugins.

### Admin: Inspect what a plugin needs
The plugin detail page shows a **Cinna manifest** card, "what this plugin needs": the manifest's warnings, then one section per kind of need the plugin declares: **Credentials** (every merged slot, each `oauth2_app` slot with the OAuth application it resolves to on this server, or none), **Repositories** (role, read or write, the fixed address or "chosen by the user") and **MCP servers** (name, transport, sign-in kind, address). Each section shows its first rows and a "Show all" sheet; an empty kind is skipped. The card is absent when the plugin has no Cinna manifest, no need and no warning, and says so when the manifest declares nothing. Read-only; see [Credential slots](#credential-slots) and [Repositories and MCP servers a plugin needs](#repositories-and-mcp-servers-a-plugin-needs).

### Admin: Control Plugin Visibility
1. Admin edits the marketplace configuration and toggles `Public Discovery`.
2. When disabled, only the marketplace owner can discover plugins from this marketplace.
3. When enabled, all platform users can browse and install plugins from this marketplace.

### Admin: Delete a Marketplace
1. Admin deletes a marketplace record.
2. Associated `LLMPluginMarketplacePlugin` records are removed.
3. The marketplace's skill snapshot archives (skills-format only) are deleted with it; nothing else is cached.
4. Agents that had plugins from this marketplace installed retain their `AgentPluginLink` records, and `plugin_id` becomes NULL via `ON DELETE SET NULL` — the git coordinates are lost for upgrade purposes.
5. **This only started working when the ORM cascade was fixed.** `LLMPluginMarketplacePlugin.agent_links` used to declare `cascade="all, delete-orphan"`, which deleted the links in Python before the database rule could apply — so an admin deleting a marketplace silently *uninstalled* every user's plugins. It is now `passive_deletes=True`, deferring to the FK. See [agent_addons_tech](../../agents/agent_addons/agent_addons_tech.md).
6. The orphaned links keep their names, because the install path snapshots `snapshot_marketplace_name` / `snapshot_plugin_name` on every source. If the entry reappears upstream, the next sync **re-attaches** them — but only when the marketplace names the **same repository** the install was made from, already existed when the link was created, and the link actually recorded a repository URL. All three are required: a reused *name* is not enough (the unique name index frees a name exactly when its holder is deleted, so a rename could otherwise hand an unrelated repository somebody else's installs), and a marketplace you delete and re-register from the same repository is younger than the links, so it does not adopt them either — those re-install by hand.

## Business Rules

- **Mirrors (planned, deferred)**: the core git host has groundwork (`kind='mirror'`, `git_repo.marketplace_id`) for hosting a marketplace mirror on the core git host; no mirror is created or synced yet. See [Desktop Agents in the Catalog](../catalog/desktop_agents.md).

- **Admin-only management**: Creating, updating, deleting, and syncing marketplaces requires superuser access.
- **Automatic initial sync**: Marketplace registration always triggers an immediate sync, run as a background job after the create response. The row is returned `syncing` with `status_message` "Syncing repository...". (Before this, nothing ran the first sync and rows stayed `pending`.)
- **Manual sync is allowed from every status** and sets `syncing` first, recording `sync_started_at`.
- **Stale status repair**: a status no live sync will finish becomes `error` when the marketplace is read (list or get): `syncing` for more than 15 minutes (a killed run, message "did not finish ... Sync again") and `pending` with no sync ever, older than 2 minutes (a row created before create-time sync existed, message "never synced. Press Sync."). The repair is a conditional update, so it never overwrites a sync that finished in the meantime.
- **A missing branch is named**: a sync whose branch does not exist fails with a message naming the branch and pointing to Check connection. A marketplace whose saved SSH key no longer exists (or belongs to another user) fails with "The SSH key set on this marketplace no longer exists" instead of silently cloning keyless.
- **Temp-clone**: Every sync (initial or manual) clones to a new throwaway directory and discards it. The backend holds Postgres rows and, for `skills` marketplaces only, one snapshot archive per snapshotted entry (see Snapshots below).
- **Skill snapshots**: at sync each supported entry of a skills-format marketplace is archived under a content digest so a desktop can download exactly that version. An unchanged folder keeps its digest (no "update"); past digests stay downloadable until the marketplace or user is deleted. A tree over 16 MB is unsupported with reason `too_large`. An entry removed by sync is simply not found afterwards. Entries synced before the upgrade have no snapshot until the next sync.
- **Who can download**: anyone who can see the entry in discovery (own marketplace or public discovery) — superusers get no extra view on that route.
- **Update detection**: `sync_commit_hash` stores the HEAD commit of the last sync. Comparing installed plugin commit hashes against `LLMPluginMarketplacePlugin.commit_hash` enables `has_update` detection on agent plugin links.
- **Upsert behavior**: Sync adds new plugins, updates changed plugin configs, and removes plugins that are no longer in the catalog. It does not uninstall plugins already installed by agents — a removed entry orphans its links instead, and re-attaches them if it comes back.
- **SSH key scope**: The SSH key is scoped to the marketplace owner (same `user_ssh_keys` table used by knowledge source Git repos).
- **Marketplace format**: `claude`, `codex` or `skills`, chosen at create time. The set is closed — an unknown `type` is a **422** on create or update, never a silent fallback to the Claude parser, and the parser registry raises rather than defaulting.
- **Format is a property of the marketplace, not of an entry**: every entry inherits `plugin_type` from its marketplace on each upsert.
- **Unsupported entries are flagged at sync, not at install**: `supported` and `unsupported_reason` are re-derived on every sync (never sticky). Discovery returns unsupported rows so the user can see *why*; `install_plugin_for_agent` refuses them with **409 `plugin_unsupported`** carrying the reason sentence.
- **A failed parse deletes nothing**: an unreadable catalog raises before the upsert step, and stale-row deletion lives only inside it. A temporarily broken upstream repo leaves the marketplace `status=error` with every existing entry intact — it cannot empty an admin's list or orphan anybody's installs. The API answer is **422 `marketplace_catalog_unreadable`** (or `unsupported_marketplace_type`).
- **A `skills` repository never renames its own marketplace**: the parser deliberately returns no name. `marketplace.name` is not a label — it is the on-disk directory segment every install writes into `plugins/<marketplace>/`, so letting an upstream README edit change it would move every install's directory on the next sync.
- **Plugin source types within a marketplace** (`claude` and `codex`; a `skills` repo is local-only):
  - `local` — Plugin files live inside the marketplace repo at a relative path (`source_path`). Git coordinates stored: `marketplace.url` + commit hash.
  - `url` — Plugin files live in an external Git repo (`source_url`). Git coordinates stored: `source_url` + `source_commit_hash` or branch.

### Snapshots

- **One archive per entry.** Every format is archived under a content digest with the entry's components (skills, commands, agents, MCP servers, hooks, LSP, declared credential slots) and a "runs code" flag. A plugin entry keeps its current digest plus every digest an agent install still pins (`AgentPluginLink.installed_archive_sha256`); skills-format entries keep their history. Cinna Desktop downloads snapshots, and cloud agent environments install marketplace plugins from the pinned snapshot ([Agent Plugins](../../agents/agent_plugins/agent_plugins.md)).
- **State per entry**: `pending`, `ready` or `failed`, with a reason: `no_components`, `unsafe_path`, `too_large`, `fetch_failed`, `unknown_source`. It is independent of `supported`.
- **The sync does not wait.** Entries inside the marketplace repo are snapshotted during the sync. Entries pointing at other repos are `pending` and a background worker fetches them after the sync returns; progress survives restarts. An unchanged source is never fetched again.
- **Failures**: a fetch error is retried with a growing delay up to a limit, then `fetch_failed` (the previous archive stays downloadable). Content failures are final until the source changes. Admins can retry failed entries from the Plugins tab, which shows each entry's snapshot state and components.
- **Download** follows discovery visibility (own or public marketplace); a download answers "pending" or "failed" only when no digest exists yet. Sources are public HTTPS only; unsafe paths, symlinks, redirects and oversize trees are refused.

## Access modes, allow and ban

Who may see a marketplace at all is still the owner / `public_discovery` rule. On top of it each marketplace has an **access mode**, chosen by the admin when adding it (required, no default) and changeable later:

- **Allow all** (`allow_all`): every entry is visible except the ones an admin has banned.
- **Allowlist** (`allowlist`): only entries an admin has explicitly allowed are visible. New entries arriving in a sync wait ("Waiting for approval") until allowed.

Each entry has a verdict: `default`, `allowed` or `banned` (with an optional reason, who and when). Marketplaces that existed before this feature are `allow_all`, so nothing changed for them.

- **Where a hidden entry is gone.** Discover, the batch lookup, the single-entry `GET /plugins/{id}` (superusers still get it), both archive downloads (404 `not_found`) and the [addons directory](../addons_directory/addons_directory.md), for every caller including the owner and superusers on those routes. The marketplace's `plugin_count` for a non-superuser is the visible count. Admins see every entry, with its verdict, in the marketplace's entries list, which has an access filter and a "Waiting for approval" filter.
- **Snapshots still run for hidden entries**, so an admin can judge an entry by its components before allowing it.
- **Survival rules.** The verdict belongs to the entry name within the marketplace, not to a plugin row or a version. It survives a resync, a new snapshot, an entry removed from the repository and re-added later (new row id), and a rename-and-back. Resetting an entry to `default` keeps an audit row. Deleting the marketplace deletes its verdicts.
- **Switching mode** keeps every verdict. A **dry run** answers what users would see before and after (`visible_before`, `visible_after`) and changes nothing; the real switch answers the same counts. Moving `allow_all` to `allowlist` shows only the entries already allowed, usually none, so the admin UI shows the counts and asks first.
- **Bulk allow** takes up to 500 entries of one marketplace; an id from another marketplace rejects the whole call.
- **What a ban does not do.** It does not gate cloud installs or uninstall anything: existing agent plugin links keep working and listing. It only stops new discovery and downloads.
- **Cinna Desktop pins.** A pinned entry that becomes hidden keeps being delivered from cache, but shows as no longer available, and Update and re-add are refused.
- Every verdict, mode or policy change bumps the directory version, so the directory ETag changes at once.
- MCP directory entries have no mode (they take only a ban), and catalog skills keep their own access model.

**Admin UI.** The Add dialog asks for the mode ("Allow all plugins by default" or "Only plugins I allow"). The marketplace page has an Access card with the mode switch (with the before / after counts), and the entries list has per-row Allow / Ban, a bulk Allow, and the "Waiting for approval" filter.

## Marketplace formats

Chosen at create time from a **Format** select, and validated as a closed set.

| Format (`type`) | Catalog file | One entry is | Plugin manifest | Skills inside | Source kinds accepted |
|-----------------|--------------|--------------|-----------------|---------------|-----------------------|
| `claude` (default) | `.claude-plugin/marketplace.json` | a plugin | `.claude-plugin/plugin.json` | `<plugin>/skills/*/SKILL.md` | string path, `{source: url}` |
| `codex` | `.agents/plugins/marketplace.json` | a plugin | `.codex-plugin/plugin.json` | `<plugin>/skills/*/SKILL.md` | `local`, `url`, `git-subdir`; `npm` → unsupported |
| `skills` | **none** — a directory walk | **one skill** | none (synthesised in the container) | `skills/<name>/SKILL.md`, or `<name>/SKILL.md` for a repo that is nothing but skills | local only |

**Codex is a format, not an engine.** Containers keep running Claude Code and
OpenCode. A Codex plugin is normalised container-side into a synthesised
`.claude-plugin/plugin.json`; its `.app.json` connectors are ignored, and its
`policy` block is stored verbatim in the entry's `config` but **not enforced**.

**A `skills` marketplace produces one entry per skill folder.** The container
copies the tree to `plugins/<marketplace>/<name>/skills/<name>/`, the same layout
a skills-catalog install produces, and synthesises the plugin manifest locally.

### The five unsupported reasons

| Code | Meaning |
|------|---------|
| `npm_source` | published to npm, which agent environments cannot install from |
| `app_connector_only` | declares app connectors only, which this platform does not run |
| `no_skill_md` | no valid `SKILL.md`, so there is nothing to install |
| `unknown_source` | declares a source kind this platform cannot fetch from |
| `unsafe_path` | its `path` / `source_path` is absolute or contains `..`, so it points outside its repository |

`unsafe_path` is applied **per entry**: one bad path flags that entry rather than
failing the whole sync, mirroring the container's own `Unsafe plugin subdir`
guard so a bad entry fails visibly at sync instead of silently at every install.
Each code has exactly one sentence, owned by the server and mirrored client-side
so the create dialog, the admin table, the entries table and the Add-addon dialog
cannot print four different words for one row.

## Architecture Overview

```
Admin UI → POST /api/v1/llm-plugins/marketplaces
         → LLMPluginMarketplace record created
         → sync_marketplace() triggered
               → tempfile.mkdtemp() → git clone repo to temp dir
               → _get_parser_for_type(marketplace.type)   # claude | codex | skills
                     #  raises MarketplaceFormatError on an unknown type — no fallback
                     → reads the format's catalog file (or walks the skill folders)
                     → flags each entry supported / unsupported_reason
                     → _upsert_plugins() → LLMPluginMarketplacePlugin records (git coords)
               → status = "connected", sync_commit_hash = HEAD
               → shutil.rmtree(temp_dir)   # no persistent cache

User → GET /api/v1/llm-plugins/discover
      → Filters by public_discovery OR ownership (Postgres query — no disk)
      → Returns LLMPluginMarketplacePlugin list (with git coordinates)

Agent install → LLMPluginService.build_plugin_manifest()
              → reads git coords from Postgres
              → manifest pushed to container
              → container git-clones plugin files at pinned commit

Update detection → compare AgentPluginLink.installed_commit_hash
                              vs LLMPluginMarketplacePlugin.commit_hash
                 → sets has_update flag on GET agent plugins
```

### Credential slots

A plugin tells Cinna which credentials it needs in two places, both read at sync (and by the snapshot worker) from the snapshot tree:

- **`.cinna-plugin/plugin.json`**, a Cinna-only manifest beside `.claude-plugin/`: `{"schema": 1, "credentials": [{slot, type, description?}]}` (the declaration shape is the one skills use in `SKILL.md`; see [Local Agent Kit](../local_agent_kit/local_agent_kit.md) and the kit's `cinna-plugin.schema.json`). Other top-level keys are reserved and ignored.
- **The `credentials:` block of each skill's `SKILL.md`** inside the plugin.

The component analysis stores them as `components.credentials` (plugin first, then skills, not deduplicated; each item carries `source` = `plugin` or `skill:<name>`), plus `has_cinna_manifest` and `warnings`. The effective list is deduplicated on `(type, slot)`. A bad manifest never fails the entry; it declares nothing and adds a warning: `cinna_manifest_invalid` (not an object, missing or non-integer or lower `schema`, a `credentials` value that is not a valid list, which includes `null`), `cinna_manifest_schema_unsupported` (a newer `schema`), or `skill_credentials_invalid` (a skill's block, naming the skill; the skill stays listed without credentials). Rows analysed before this feature are re-queued once so their slots appear.

An `api_token` slot in `.cinna-plugin/plugin.json` may also declare `auth` (scheme `bearer`, `custom`, `basic` or `query`, with its template, username or query parameter) and `fields` (the parameters the credential asks for); an invalid one makes the manifest `cinna_manifest_invalid`. A SKILL.md `credentials:` block cannot carry them. See [API Token Credentials](../../agents/agent_credentials/api_token_credentials.md).

An `oauth2_app` slot's name is a Service URI; the platform matches it to an admin-registered application ([OAuth Applications](../../agents/agent_credentials/oauth_applications.md)).

### Connection check

`POST /llm-plugins/marketplaces/check` (superuser) reads the repository the way sync would, without saving anything: a remote listing (default branch and branches), then a blob-less shallow clone of the effective branch to see whether the format's catalog file exists (`.claude-plugin/marketplace.json`, `.agents/plugins/marketplace.json`, or a skill folder for `skills`). Git failures never become an error status; they come back as `problems` with a stable `code`: `https_with_ssh_key` (a key is set but the stored HTTPS address would be cloned keyless elsewhere; fix: the SSH form of the URL), `branch_not_found` (fix: the default branch), `auth_failed`, `public_repo_over_ssh` (fix: the HTTPS form), `repo_not_found`, `no_marketplace_manifest`, `timeout`, `ssh_key_not_found`, `egress_blocked`, `unreachable`. Clients treat an unknown code as a plain problem. Without `id` the body describes a draft (`url` required, else 422 `url_required`); with `id` the saved marketplace fills every field the body leaves unset and its owner's keys are used (an unknown id is 404, no write access 403). In that case `git_branch: ""` means the remote's default branch and `null` the saved branch; `ssh_key_id: null` explicitly means no key.

## Integration Points

- **Agent Plugins** — Marketplace sync populates the Postgres rows (including git coordinates) that `build_plugin_manifest()` uses at plugin install time. Marketplace re-syncs propagate `has_update` to installed agent plugin links. See [agent_plugins](../../agents/agent_plugins/agent_plugins.md).
- **OAuth Applications** — `oauth2_app` slots of a plugin are matched to applications by Service URI. See [oauth_applications](../../agents/agent_credentials/oauth_applications.md).
- **SSH Keys** — Uses the same `user_ssh_keys` table as knowledge source Git repos for private repository authentication. See [ssh_keys](../ssh_keys/ssh_keys.md).
- **Git Operations** — Shares the `backend/app/services/knowledge/git_operations.py` utility with knowledge sources for clone/pull operations.

### Repositories and MCP servers a plugin needs

Beside `credentials`, `.cinna-plugin/plugin.json` (schema 1) may declare two more arrays, shown to the user before the plugin is added (kit contract 1.40.0, see [Local Agent Kit](../local_agent_kit/local_agent_kit.md)):

- **`repositories`**: `[{role, url, owner?, access?, description?}]`. `role` is the name the plugin's skills use (lower case letters, digits, `_`, `-`, at most 40 characters, unique). `url` is required: a plain `https://<host>/<owner>/<repo>` address (trailing `/` and `.git` removed, host lowercased), or `null` when the user chooses the repository. `owner` is a hint kept only with a `null` url. `access` is `read` (default) or `write`. Core stores and serves them but does not clone anything; GitHub is the supported host.
- **`mcp`**: `[{server, description?}]` naming a server the plugin already defines in its `.mcp.json` or `mcpServers` (the plugin manifest's or the marketplace entry's). Core adds the server's `transport` and `auth` from that definition and a `url` only when it is a plain literal https address; anything that could carry a value (user name, query, variable) is served as `null`. `auth: none` means the plugin's own definition declares no sign-in, not that none exists: a remote OAuth server is usually written without one and found out on connect.

At most 10 entries each. Entries are dropped one by one, each with a warning (`cinna_repository_invalid`, `cinna_mcp_invalid`) whose message never repeats a url or description; a bad entry never fails the plugin or its other arrays, and an invalid `credentials` array no longer stops the two new ones being read. Over 10 entries only the first 10 are read (one warning). Unlike the other warnings, an `owner` next to a url is only ignored, the entry stays. Stored as `components.repositories` / `components.mcp` and served through the plugin's `components` and the [Addons Directory](../addons_directory/addons_directory.md) `requires`.

Rows analysed before this existed are re-queued once at the next sync, but only those with a Cinna manifest (the only ones that can declare these arrays); others are not fetched again.

**Changing only the marketplace entry does not trigger a re-read.** For an external plugin, adding `mcpServers` to its `marketplace.json` entry without a new commit in the plugin leaves its commit unchanged, so the snapshot is not re-analysed: a "the plugin defines no MCP server named ..." warning and the dropped `mcp` need stay until the plugin's commit changes.

## Addons directory

Entries of every marketplace the caller may discover (owner or public discovery) are also served through the [Addons Directory](../addons_directory/addons_directory.md), with their snapshot status, components and archive path. Syncs and snapshot worker batches refresh that directory.

## Changelog

- Plugin repository and MCP needs: `repositories` and `mcp` in `.cinna-plugin/plugin.json` read into components with `cinna_repository_invalid` / `cinna_mcp_invalid` warnings; the Cinna manifest card lists credentials, repositories and MCP servers.
- Plugin credential slots: Cinna manifest (`.cinna-plugin/plugin.json`) and skill credentials read into component `credentials` / `warnings`; connection check; `syncing` status with stale repair and create-time background sync; plugin snapshots kept while an install pins them.
- 2026-10-24: Marketplace access mode (`allow_all` / `allowlist`) and per-entry allow / ban; hidden entries leave discover, batch, archives and the directory.
- 2026-10-24: Plugin-format (claude/codex) entries are snapshotted too, local ones in the sync and external ones by a background worker; entries carry a component analysis; new `archive`, `entries` and `snapshots/retry` routes.
- 2026-10-18: Skills-format marketplaces snapshot every supported entry at sync; `skill-archive` and batch `plugins?ids=` routes let Cinna Desktop install marketplace skills.
