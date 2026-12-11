---
feature: agent_plugins
domain: agents
one_liner: "Installs and manages plugins for an agent from git marketplaces, bundles, or the skills catalog, syncing manifest-driven files into the container with no backend cache."
docs:
  tech: agent_plugins_tech.md
---
# Agent Plugins

## Purpose

Extends agent capabilities by installing plugins from curated Git-based marketplaces or from published bundles. Plugins provide additional slash commands, MCP servers, skills, hooks, and agents that are loaded into the Claude SDK at runtime based on the active session mode.

## Core Concepts

- **Marketplace** — A Git repository containing a plugin catalog (`marketplace.json`). Admins register marketplaces by URL; the backend syncs and parses the catalog to record plugin metadata (including Git coordinates) in Postgres. Syncs use a throwaway temp clone — no backend-side persistent cache.
- **Plugin** — An individual capability extension defined within a marketplace. Has a source type (`local` or `url`), version, category, and author.
- **AgentPluginLink** — The installed relationship between an agent and a plugin. Carries version pinning, per-mode activation flags, and a `source` indicating whether it came from a marketplace (`git`-fetched by the container), a bundle (files seeded from the snapshot) or the skills catalog (an archive fetched by the container).
- **Plugin Manifest** — `/app/workspace/plugins/manifest.json` (bind-mounted, persistent) — the SSOT living in the env workspace. The backend writes git coordinates and per-mode flags; the container's install routine reads it to materialize files and regenerate `settings.json`. Mirrors how `workspace_requirements.txt` works for Python deps.
- **Container Install Routine** — `agent_env_service.install_plugins(manifest)` — runs inside the container at every setup (new container, post-rebuild) and on every plugin change. Fetches/ensures files, prunes removed plugins, regenerates `settings.json`. Returns a per-plugin `PluginInstallResult` — errors are results, not exceptions.
- **Conversation Mode** — Plugin is active during workflow execution.
- **Building Mode** — Plugin is active during agent configuration and development.
- **Disabled State** — Plugin directory remains on disk but is excluded from `settings.json` and from the SDK; enables quick toggling without re-downloading files.

## Plugin Source Abstraction

Every `AgentPluginLink` has a `source`:

- **`marketplace`** — files are fetched by the container at install time via `git clone` at the pinned commit. Git coordinates come from the Postgres marketplace rows, not a backend file cache. On rebuild the container re-fetches from the persisted manifest.
- **`bundle`** — files were seeded into the env workspace from a bundle revision snapshot. `plugin_id` is NULL (no marketplace needed). Identity comes from `snapshot_marketplace_name` / `snapshot_plugin_name`.
- **`catalog`** — a skills-catalog install: one skill package fetched as a sha256-verified archive under the synthetic marketplace `cinna-skills`. See [agent_skills](../agent_skills/agent_skills.md).

**Every source now snapshots its directory identity at install time**, marketplace included. That identity — `<marketplace>/<plugin>`, the segment under `plugins/` — is what survives the marketplace row being deleted, and what the addons projection folds skills onto. See [agent_addons](../agent_addons/agent_addons.md).

All three sources produce identical on-disk layout (`/app/workspace/plugins/<mkt>/<plugin>/`) and identical `settings.json` entries, so the adapters are source-agnostic. A directory that arrives without a `.claude-plugin/plugin.json` — a Codex plugin, a bare-skill entry from a `skills` marketplace — has one synthesised in the container; an authored manifest is never touched.

## Failure Mode This Feature Fixes

The old system kept a per-marketplace git cache on the backend container filesystem (`/app/data/marketplaces`). Backend container recreation wiped it; the DB still said `connected`; plugin sync then silently wrote a `settings.json` referencing dirs it had never created. Claude Code received a `{type: local, path: <missing>}` entry and plugins appeared broken with no warning.

The resilient system removes the backend cache entirely from the hot path. Plugin files live in the bind-mounted env workspace, which survives backend container recreation, container stop/start, and rebuild.

## User Stories / Flows

### Admin: Register a Marketplace
1. Admin navigates to Admin → Marketplaces and clicks "Add Marketplace".
2. Enters a Git repo URL and optionally selects an SSH key for private repos.
3. Backend clones to a throwaway temp dir, parses `.claude-plugin/marketplace.json`, stores plugin metadata (name, version, git coordinates) in Postgres, then discards the clone. No persistent cache on disk.
4. Marketplace becomes visible to users with the appropriate discovery setting.

### User: Discover and Install a Plugin
1. User opens an agent's **Addons** tab and clicks **Add addon**, which searches plugin discovery and the skills catalog together.
2. Picks an entry; selects Conversation Mode and/or Building Mode.
2b. Before confirming, the dialog calls the install preview (`GET /llm-plugins/agents/{agent_id}/plugins/install-preview?plugin_id=`), which shows per credential slot what the install would do (reuse a connected credential, create a placeholder, nothing to do) and, for an `oauth2_app` slot, the OAuth application that serves it.
2c. A plugin that declares repositories (see [Plugin Marketplaces](../../application/plugin_marketplaces/plugin_marketplaces.md#repositories-and-mcp-servers-a-plugin-needs)) gets a **Repositories** block under the credentials in step 2 of the dialog: one read-only row per repository (role, read-only or read and write, the fixed address or "chosen by the user"). While GitHub sign-in is switched off the block is captioned "Works in Cinna Desktop for now."; when it is on, the owner sees "Installing lets this agent use these repositories with your GitHub." (plus "The others you choose after installing." when some are not fixed) and installing then **confirms** the fixed ones, see [Repositories and the Finish setup checklist](#repositories-and-the-finish-setup-checklist). Someone who is not the agent's owner gets no caption and confirms nothing. When every credential is set the credentials line reads "Credentials are ready on this agent.". The plugin's MCP needs are not listed in the dialog.
3. Backend creates an `AgentPluginLink` (source=marketplace) pinned to the current version and commit hash, **and to the plugin's sync-time archive** (`installed_archive_sha256`); freezes the credential slots the plugin declares (`snapshot_credential_specs`) and provisions them in the same transaction (see [Credential slots](#credential-slots)); builds the manifest; pushes credentials first, then the manifest, to running/suspended environments via `POST /config/plugins`.
4. Each receiving container's install routine downloads the pinned archive from core with the environment's own token, checks its sha256 and extracts it into `/app/workspace/plugins/<mkt>/<plugin>/`, regenerates `settings.json`, and returns per-plugin results. See [Archive install](#archive-install).

### User: Manage Installed Plugins
- **Enable/Disable**: Toggle on the addon row. The manifest is updated; on the next install the plugin dir stays but the plugin is excluded from `settings.json`.
- **Modes**: Conversation / Building are chosen in the Add addon dialog and shown in the row's Details; the row itself carries no per-mode toggle (the link's two booleans and the update route are unchanged).
- **Upgrade**: When a newer commit is available (for marketplace plugins), an Upgrade button appears. Explicit action required — plugins never auto-update. `has_update` is also true when the link's pinned archive digest or its frozen credential specs differ from the plugin's current ones, which is how a plugin installed before credential slots existed (no archive pin, no specs) gets them: press Update.
- **Uninstall**: Removes the plugin link, rebuilds the manifest, and on the next container install the directory is pruned.
- **Bundle plugins**: Source flag reads "Delivered by the bundle — managed by its publisher". Upgrade/Uninstall are hidden; enable/disable still works (consumer-local, survives bundle apply-update, as do the per-mode flags). Note the row's `can_manage` is **true** for a bundle — "no uninstall for a bundle source" is a client rule read off the source, not part of the capability flag.

### Credential slots

A marketplace plugin can declare credential slots (see [Plugin Marketplaces](../../application/plugin_marketplaces/plugin_marketplaces.md#credential-slots)). They are treated like a catalog skill's slots ([Agent Skills](../agent_skills/agent_skills.md)):

- **Declared auth and fields:** an `api_token` slot may declare `auth` and `fields` in `.cinna-plugin/plugin.json`; the install preview and `GET /addons/directory` (`requires.credentials[].auth/fields`) show them, and a newly created placeholder is prefilled from them. A credential that already existed is not rewritten. See [API Token Credentials](../agent_credentials/api_token_credentials.md).
- **Install** provisions every slot under the skill install policy: a connected credential that already carries the slot is reused; otherwise a pending placeholder is created (an `oauth2_app` placeholder is bound to the matching OAuth application when exactly one enabled application matches (a slot may be the application's default Service URI, which matches first), see [OAuth Applications](../agent_credentials/oauth_applications.md)). A slot never blocks the install; the response's `credential_provisioning` lists what happened per slot, each with `source` (`plugin` or `skill:<name>`) and the matched `oauth_app`.
- **Upgrade** re-pins the archive and re-freezes the specs: slots the new version adds are provisioned, placeholders of slots it dropped (that nothing else on the agent declares) are released. A slot the previous version already declared is not provisioned again, so one the user unlinked stays unlinked. Credentials are synced to environments before the plugin sync when anything changed.
- **Uninstall** releases exactly the specs the install froze: placeholders nothing else declares are unlinked and deleted; real or shared credentials, including a connected one the install reused, are never touched.
- **Setup status** shows on the agent's Addons row as `credential_issues` and, in web chat, as a **Finish setup** line above the input while an installed marketplace plugin has an unfilled slot (see [Agent Addons](../agent_addons/agent_addons.md)). A link installed before specs were frozen has no frozen specs until it is upgraded or reinstalled; its row falls back to what the plugin's skills declare.

### Repositories and the Finish setup checklist

A plugin's manifest can declare **repositories** it works with (role, read or write, a fixed address or one the owner chooses) and MCP servers; the directory side is in [Plugin Marketplaces](../../application/plugin_marketplaces/plugin_marketplaces.md#repositories-and-mcp-servers-a-plugin-needs). On a cloud agent these become a checklist for the agent's **owner**, built on the owner's [GitHub account](../../application/github_account/github_account.md):

- **Confirming a repository.** A repository the plugin sets itself is only *confirmed* by the owner, never chosen: installing from the Add addon dialog (when GitHub is on and the owner is installing) confirms the fixed ones exactly as the dialog showed them (address and access); anything that does not match what the install froze stays unconfirmed. A repository the plugin leaves open is chosen afterwards in the checklist, as a GitHub address (`https://github.com/owner/repo`). Choosing or confirming is owner only. If the plugin has changed what it asks for since the owner looked, the choice is refused with "The plugin changed what it asks for" and the owner looks again.
- **The checklist.** In web chat the **Finish setup** line above the input (and a dialog behind it, also reachable from the plugin's Addons row as "Setup isn't finished") lists, per plugin, the credentials still to fill and each repository with where it stands: needs choosing, needs GitHub sign-in, needs reconnect, needs the Cinna GitHub app let into that repository (**Allow access**), ready, or unknown. Only steps the owner can take hold the line; a host other than GitHub, an unknown standing or the closed notice below never do. Only the owner sees repository names and addresses; a superuser who is not the owner sees the plugin but "unknown" rows. With GitHub switched off there are no repository rows.
- **Frozen at install, refreshed on Update.** What the plugin needs is frozen with the install, beside the credential specs, so a later edit upstream changes nothing until the owner presses **Update**. An install from before this existed freezes the live entry on first read, but only if the installed bytes still equal the entry's current archive; otherwise it has no needs until Update. Update refreshes the needs and **keeps** the owner's choices, except that a repository the new version adds, moves or widens (read to write) falls back to "needs choosing/confirming" on its own.
- **Bindings do not travel with bundles.** Publishing a bundle carries a plugin's needs but never the owner's chosen or confirmed repositories (a private repository's name must not reach catalog users). A clone shows the checklist to its own user, who confirms and signs in with their own GitHub. Apply-update, manual or by the auto-update scheduler, refreshes needs and keeps the clone's own choices. Git and kit imports and old revisions carry no needs. Guest (shared) users never see the checklist.
- **Someone else used this agent, so "Allow it again".** The owner's sign-ins are for the owner's own use only. Once anyone other than the owner has run the agent (a guest, a shared user, a webapp or channel visitor, a message from a closed agent) it is *closed*: the agent stays closed until the owner presses **Allow it again** in the notice on the Addons tab or in the checklist dialog. It is sticky because what a stranger asked the agent to do may still be sitting in its workspace. The owner's own runs, including the owner pressing **Run** on a task an agent wrote, count as the owner's; a task that starts by itself (trigger, auto-execute) counts as the owner's only while the agent that wrote it is still open. Pressing the button while somebody else is still using the agent, or briefly after a backend restart, answers "Someone else is still using this agent. Try again when that has finished.".
- **What this does not stop.** An owner run can still read a stranger's words, for example an email, web page or an issue in the declared repository, and act on them. The rule only limits when the owner's sign-in is available (while the owner runs the agent, only for repositories the owner confirmed), and branch protection on GitHub is the remaining safeguard.
- **`gh` and `git` in the cloud.** On a cloud agent with a confirmed repository, `gh` and `git` work in the container for that repository while the owner is running the agent (see [GitHub Account](../../application/github_account/github_account.md#what-an-agent-gets) and [Agent Environment Core](../agent_environment_core/agent_environment_core.md#github-for-gh-and-git)). Open risks, stated plainly:
  - **Prompt injection in the owner's own run** (above) can make the agent use the token.
  - `/run/cinna/repos.json` holds the last chat turn's list, so somebody else's `/run:` command, webapp or agent-API call right after an owner's turn can read those repository names.
  - A user's own `git config credential.helper store` makes git save the token to disk.
  - A token already handed out lives up to 8 hours and reaches all repositories of the user's installations; installing the app on "Only select repositories" limits it.

### MCP servers: sign in once per user

On by default (`PLUGIN_MCP_ENABLED`; set it to false and MCP servers are not listed in the checklist, the sign-in routes answer `409 not_needed`, and the proxy refuses). Only a server the plugin lists as needed is ever touched, and Cinna manages it only when it is a remote `https` server that wants an OAuth sign-in an agent cannot make: the plugin declares OAuth, or declares none but answers an unauthenticated request with a 401 and names an authorization server (Cinna asks once, 5 seconds, and again after 10 minutes if the answer was unclear). Everything else stays as the plugin set it up: stdio, templated or plain-http addresses, servers with a token, env or header the plugin handles itself (or may handle: not known), and servers that are open. A server over SSE that wants OAuth reads "Cinna can't sign in to this server from the cloud yet."

- **Where it shows.** A managed server is a row in the plugin's checklist: `ready` once signed in, `needs_sign_in` before (or after the server refused a refresh), `error` when the last sign-in could not start. The row names the host that signs the owner in (`sign_in_host`), and the sign-in answer also names the server's own host and says when the two are of unrelated sites, so the owner sees where the browser goes before opening it.
- **One sign-in per user and server address, for all their agents.** The address is exactly the one the plugin declares. Signing in once serves every agent of that owner whose plugin uses it, and the agents are synced when the sign-in finishes or is removed. **Sign out** removes it for all of them.
- **The credential never leaves its owner.** The sign-in is an ordinary MCP-provider credential, but it is linked to no agent, never written into an environment, never shared, published in a bundle or offered to a credential slot, and nothing hands it to a guest or a clone. Only Cinna sends its token, to that one server. Only the owner can start or end it.
- **Same client as other MCP providers.** Starting writes nothing until the callback, the callback needs the login of whoever started it, and the server's answers are checked as described in [Agent-to-Agent MCP Connector](../../application/mcp_integration/agent_to_agent_mcp_connector.md#error-cases-and-edge-handling) (issuer rule, https only, pinned connections that ignore `HTTPS_PROXY`).
- **Reached through Cinna's proxy.** The agent's container never holds the token. For a managed server the engine is given a copy of the plugin in which that server points at a small relay inside the container; the relay passes each request to Cinna, which adds the owner's token and streams the answer back. The plugin's own files in the workspace, and so a published bundle, are not changed. A plugin that has no managed server is loaded as it is.
- **Only while the owner is in charge.** Same rule as the GitHub token: a tool call goes through only during a run by the owner, and only while nobody else has used the agent. Somebody else's run does not give an error: the server then looks empty (no tools, and a call is told to sign in by the message box), so a turn neither stalls nor fails. An open stream is cut when somebody else starts a run, and within about 30 seconds after a sign-out or removal.
- **Sign-in changes reach the engine late.** A sign-in change takes effect in OpenCode once it is idle. A plugin that can't be copied is loaded as it is, with its own server entry.
- **One sign-in per user and URL serves every plugin of theirs that declares that same URL.** This is accepted: the sign-in belongs to the owner and the address, not to a plugin.
- **Environments must be rebuilt** to get this. An older image has no relay and keeps what it did before: signing in changes nothing there.

### Archive install

A marketplace link pins the plugin's sync-time snapshot, so the installed bytes are the ones that were reviewed and the repository's deploy key never reaches a container (injecting it would put a repo-wide read key in every environment). The manifest entry carries `archive` coordinates (`url`, `sha256`, `ref` = the digest) beside the unchanged `git` coordinates. The container downloads the archive from `GET /llm-plugins/env/plugins/{plugin_id}/archive?sha256=` authenticated with its scoped environment token (a 403 means that environment's agent has no install pinning that digest; 404 `snapshot_missing` means the digest is no longer kept), verifies the sha256 and safe-extracts it. When the archive cannot be installed and the entry also has `git`, the container falls back to cloning (public repositories work, private fail as before). **Older environment images** ignore `archive` and keep using `git`, so they behave exactly as before until rebuilt. `archive` is `null` when the link pins no digest (pre-feature links) or the file is no longer kept.

### Plugin Sync on Changes
1. Any install, uninstall, upgrade, or enable/disable action triggers a sync.
   A **catalog skill** install, upgrade or uninstall may also provision or release
   credentials for the skill's declared slots. Plugin sync does not carry
   credentials, so each of those three routes pushes the credentials **first** and
   then runs the ordinary plugin sync; the install's response carries
   `credential_provisioning`, one entry per slot. See
   [Agent Skills](../agent_skills/agent_skills.md).
2. Backend builds the manifest (git coordinates + flags, no file bytes) once and delivers it to all **running** and **suspended** environments.
3. Suspended environments are activated first, then synced.
4. A `PluginSyncResponse` is returned with per-environment status plus `plugin_results` (per-plugin install outcomes) and `partial_failures` (true when any plugin failed).
5. Sync transport errors show a detailed dialog; per-plugin install failures are shown inline in the same dialog and also surface as a live amber banner (via `PLUGIN_SYNC_WARNING` realtime event).

### A pre-feature environment is not a failed sync

An environment whose `/app/core` predates the plugin endpoint answers **404** to
the manifest push. The adapter raises `EndpointUnsupportedError` (only for a 404
— see [agent_skills](../agent_skills/agent_skills_tech.md)), and the sync records
it as its own outcome rather than an error:

- `EnvironmentSyncStatus.status = "unsupported"` (beside `success` / `error` /
  `activated_and_synced` / `skipped`), with the sentence "This environment was
  built before this feature existed. Rebuild it to pick the change up."
- counted in **`unsupported_syncs`**, **not** in `failed_syncs`
- so `success` stays **`True`** — the write to the link row genuinely succeeded,
  and there is nothing here to retry

The separation exists so a client can name the remedy that works. Lumped in with
transport failures, this state kept drawing "restart the environment and try
again" — an instruction to repeat something that already worked, followed by an
action no number of repetitions can change. The only fix is a rebuild
(`cinna agent rebuild-env <agent>` / `/rebuild-env`), because a restart re-runs
the same image and the missing route is in the image.

### Reinstall on Rebuild / Self-Heal
When a container is rebuilt (or newly created), `_setup_new_container` calls `_sync_plugins_to_environment` after installing Python deps and system packages — exactly like the library install step. The container reads the persisted `manifest.json`, re-ensures every plugin at its pinned commit (skipping those already present via `.cinna_plugin_ref` idempotency marker), and regenerates `settings.json`. A rebuilt container deterministically ends with correct plugin files, sourced from the bind-mounted manifest.

## Business Rules

- **Two marketplace visibility levels**: `public_discovery=true` makes plugins discoverable by all users; private marketplaces are only accessible to the owner.
- **Deleting a marketplace entry orphans its links, it does not uninstall them**: `plugin_id` is `ON DELETE SET NULL`. This only became true when the ORM cascade was fixed — see [tech](agent_plugins_tech.md#the-plugin_id-cascade-fix). An orphaned link keeps its name from the install-time snapshot, cannot be upgraded (**409 `source_unavailable`**), and re-attaches automatically if the entry reappears upstream on a marketplace row that **predates the install** and names the **same repository** — a name alone is not proof of provenance. A link with no recorded repository URL never re-attaches, and neither does an install whose marketplace was deleted and re-registered, since the new row is younger than the link. Both re-install by hand.
- **An entry the last sync marked unsupported is refused at install** (`409 plugin_unsupported`) and skipped by the manifest builder for existing installs, which is what makes its addon row read `source_unavailable`.
- **A plugin may not declare an MCP server named `agent`, `agent_task`, `cinna` or `knowledge`** (case-insensitive). Those are core's own servers, whose tools run without an approval prompt; a plugin server under one of the names would share that. Install and upgrade answer `409 reserved_mcp_server_name` with a `message` naming the server and a `servers` list; the author has to rename the server. An environment that still has such a plugin drops the server on OpenCode and does not load the plugin on Claude Code (see [Tools Approval Management](../agent_environment_core/tools_approval_management.md#pre-allowed-vs-user-approved)).
- **Needs and bindings are per link**: `snapshot_needs` is frozen at install/Update; `repo_bindings` are the owner's confirmed or chosen repositories and are never published in a bundle.
- **Archive pinning**: a marketplace link's `installed_archive_sha256` keeps its archive on disk across upstream changes (snapshot pruning keeps every pinned digest) until the link is upgraded or removed.
- **Where a Claude plugin's version comes from**: the marketplace entry's `version`, else `version` in the plugin's own `.claude-plugin/plugin.json` (read when the plugin is snapshotted, so an external entry gets it once its fetch finishes). The entry wins when both exist. A missing, broken or non-string value leaves the version empty and never fails a sync. Existing installs keep their `installed_version` until Update, and a version appearing alone does not raise `has_update`. Codex entries have their own rule (the plugin manifest wins).
- **Version pinning at install time**: `installed_version` (display) and `installed_commit_hash` (exact reproducibility) are stored. Container installs use the pinned commit, not the latest.
- **No auto-updates**: Marketplace plugins require explicit user action to upgrade. Bundle plugins are updated when the user applies a bundle update.
- **Disabled ≠ Uninstalled**: Disabled plugins keep their files on disk but are excluded from `settings.json`. Enables quick toggling without re-cloning.
- **Mode independence**: A plugin can be active in Conversation Mode only, Building Mode only, both, or neither (disabled).
- **Sync to suspended environments**: Plugin changes always reach suspended environments (by activating them first) so they are up to date when resumed.
- **Non-blocking errors**: A failed plugin is excluded from `settings.json` (so the SDK never gets a missing path) and reported via `PluginInstallResult`. It never silently remains listed as active while absent on disk.
- **Bundle plugin rules**: Bundle plugins carry `plugin_id=NULL`. Upgrade/Uninstall are not available; the user's `disabled`/per-mode toggles survive bundle apply-update. The publisher must be able to resolve all declared plugins at publish time — a publish hard-blocks on an unresolvable plugin.
- **Collision guard**: A `source=bundle` plugin with the same `(marketplace_name, plugin_name)` as a consumer's existing `source=marketplace` plugin is skipped (not silently overwritten), logged, and reported.
- **Source types for marketplace plugins** (within a plugin catalog):
  - `local` — Plugin files are in the marketplace repo itself at `source_path`.
  - `url` — Plugin files are in an external Git repository (`source_url`).

## Architecture Overview

```
Admin → Marketplace Registration
      → Backend temp-clones Git repo → parses marketplace.json → Plugin records (git coords) in Postgres
      → temp clone discarded (no persistent cache)

User → Discover Plugins (filtered view of accessible marketplaces, live Postgres)
     → Install Plugin → AgentPluginLink (source=marketplace, version + commit pinned)
                      → build_plugin_manifest() (git coords + flags, no bytes)
                      → sync_plugins_to_agent_environments()
                            → Running/Suspended Environments
                                  → adapter.set_plugins(manifest)
                                        → POST /config/plugins (manifest JSON)
                                              → agent_env_service.install_plugins()
                                                    → git clone@commit → /app/workspace/plugins/<mkt>/<plugin>/
                                                    → prune removed dirs
                                                    → regenerate settings.json (files-present only)
                                                    → return PluginInstallResult[]

Container Setup (new / post-rebuild) → _setup_new_container()
  ├ install_custom_packages()   (existing — Python deps)
  ├ install_system_packages()   (existing — system packages)
  └ _sync_plugins_to_environment()   (new — re-ensure from persisted manifest)

Session Start → sdk_manager.get_active_plugins_for_mode(mode)
             → reads settings.json, filters by mode
             → ClaudeAgentOptions(plugins=[{"type": "local", "path": ...}])
             → OpenCode: merges plugin MCP servers + copies commands/ into runtime dir

Bundle Publish → PublishService._collect_plugin_specs() → plugin_specs[] in AgentBundleRevision
              → _copy_plugins_tree() → snapshot/plugins/<mkt>/<plugin>/ (no settings/manifest)

Bundle Install → workspace_copy seeds snapshot/plugins/ → env workspace/plugins/
              → InstallService._materialise_plugin_links() → source=bundle AgentPluginLinks

Bundle Apply-Update → plugin_sync.merge() → preserves consumer toggles for unchanged plugins
                   → re-seeds files from new snapshot → next setup re-ensures
```

## Non-Blocking Error Surfacing

A failed plugin install triggers two side-effects (both best-effort, never block env start):

1. **Realtime event** `PLUGIN_SYNC_WARNING` — emitted to the agent owner; frontend shows a live amber banner on the Plugins tab and invalidates the plugin query. Mirrors the `model_freshness` amber banner pattern.
2. **System notification** `PLUGIN_SYNC_FAILED` — emails the agent owner; deduped per `environment_id` by the notification throttle so a flaky marketplace doesn't spam on every start/rebuild. Copy shown in Settings → Notifications.

## Integration Points

- **Agent Environment Data Management** — Plugin files are part of the bind-mounted workspace. `_sync_plugins_to_environment` is called during `_sync_dynamic_data` (env start) and `_setup_new_container` (new/rebuilt). See [agent_environment_data_management](../agent_environment_data_management/agent_environment_data_management.md).
- **Agent Environment Core / Multi-SDK** — `sdk_manager.get_active_plugins_for_mode()` reads `settings.json` (files-present guard included) and passes active plugins to the Claude Code SDK. The OpenCode adapter materializes plugin MCP servers and copies `commands/*.md` into the runtime command dir. See [agent_environment_core](../agent_environment_core/agent_environment_core.md) and [multi_sdk](../agent_environment_core/multi_sdk.md).
- **Agent Bundles** — Bundle revisions carry `plugin_specs` and a `plugins/` file tree in the snapshot. `plugin_sync.materialise` creates `source=bundle` links at install time; `plugin_sync.merge` reconciles them on apply-update. See [agent_bundles](../agent_bundles/agent_bundles.md).
- **Agent Credentials** — Follows the same sync-on-change pattern: lifecycle hook on env start + targeted sync on modification. See [agent_credentials](../agent_credentials/agent_credentials.md).
- **Realtime Events** — `PLUGIN_SYNC_WARNING` event (amber banner) is emitted by `_surface_plugin_failures` using the same event bus pattern as `model_freshness`. See [realtime_events](../../application/realtime_events/event_bus_system.md).
- **System Notifications** — `PLUGIN_SYNC_FAILED` in the Notification Catalog mirrors `MODEL_DEPRECATED` (same dedup / throttle / email pattern). See [system_notifications](../../application/system_notifications/system_notifications.md).
- **Model Freshness** — The amber-banner + notification pattern is established here and mirrored by the plugin system. See [model_freshness](../agent_environments/model_freshness.md).
- **SSH Keys** — Private marketplace repos use the same `ssh_key_id` pattern as knowledge source Git repos.
- **Plugin Marketplaces** — Marketplace sync populates the Postgres rows the manifest builder reads; no persistent git cache involved at plugin-use time. Marketplaces now come in three formats (`claude`, `codex`, `skills`) and flag entries this platform cannot install. See [plugin_marketplaces](../../application/plugin_marketplaces/plugin_marketplaces.md).
- **Agent Addons** — The Plugins tab was replaced by the **Addons** tab, which lists plugin links and workspace skills as one server-deduplicated list. Every install / uninstall / upgrade / toggle route here is reused **unchanged**; there are no addon verbs. The cascade fix and the install-time name snapshots landed in this feature. See [agent_addons](../agent_addons/agent_addons.md).
- **GitHub Account** — The checklist's repository rows read the owner's cached sign-in and coverage (`load_account`, `standing_of`); the owner never has their token used by anyone else. See [github_account](../../application/github_account/github_account.md).
- **Agent Skills** — A `source=catalog` link wraps exactly one published skill; a plugin's own `skills/` directory is registered with both engines. See [agent_skills](../agent_skills/agent_skills.md).
