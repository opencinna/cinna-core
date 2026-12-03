---
feature: admin_agent_environments
domain: application
one_liner: "Superuser console that lists every fleet environment's staleness, image and engine versions, model health, and bundle update status, with targeted and bulk rebuild."
docs:
  tech: admin_agent_environments_tech.md
---
# Admin Agent Environments

## Purpose

Give platform superusers a single console to inspect and maintain all agent environments across the entire fleet. The primary operational use-case is: a system update has been deployed (new `app_core_base` code, updated template image), and the admin needs to identify which environments are running old images and bring them all up to date without touching each agent individually.

## Core Concepts

### Staleness

An environment is **stale** when its `current_image_tag` column differs from the tag that `TemplateImageService` would compute today for its template. In plain terms: the Docker image the environment was last built against is not the latest available image for that template.

Two additional cases are always treated as stale:
- `current_image_tag` is `NULL` — the environment predates the migration (never been rebuilt since the admin fields were added) or was created before the tracking column existed.
- The template directory for the environment's `env_name` no longer exists on the server — the row shows `expected_image_tag = null` and the rebuild action is disabled with a "template missing" indicator.

### Image Version and Engine Versions

Each template Dockerfile carries a readable image version (`LABEL env.version`, currently `2.0.0`) and pins the engines it ships: OpenCode 2.2.5, Claude Code CLI 2.1.318 and `claude-agent-sdk` 0.2.178. At build the image writes `/etc/cinna/image-manifest.json` from the live binaries, and the build fails if a binary differs from its pin. Whenever an environment starts, activates or is rebuilt into a running container, the backend reads what it actually runs from the env-core `/runtime/manifest` route and stores the image, OpenCode, Claude Code and SDK versions on the environment row (recording source **live**). When an environment moves to an image with no env-core running to ask — a rebuild of a stopped environment, or a start or activation that switches image, before its bring-up finishes — the backend records the versions baked into that exact image from its Docker LABELs, without starting a container (recording source **image**). A later live read replaces an image record; an image record never replaces a live record of the same image. Each row shows which source its versions came from. An environment is **versions current** only when its image, OpenCode and Claude Code versions are all known and equal the template's expected ones; otherwise it is **outdated**. A NULL version (an environment built before versioning, or one whose manifest read failed) shows as "unknown" and counts as outdated.

Staleness stays the source of truth for "needs a rebuild" (the template hash). The versions are the readable view of the same fact: a template change must bump `env.version`, so a stale environment is normally also outdated. A start or activation that finds a newer template image also replaces the environment's core, so **image and core move together**; the stored versions are refreshed at that point. A rebuild of a stopped environment records the new image's versions straight away (source image), so the console shows it on the new versions without starting it. Until its next start, activate or rebuild, a stopped environment that was not rebuilt keeps the versions it last recorded, so the console can show it as outdated even though its next start will bring it current by itself.

### Env-core Version

Environments also record the env-core version (from `app_core_base/core/VERSION`), stored when the core is copied and confirmed from the live manifest.

### Environments and Logs Tabs

The page has an Environments tab and a Logs tab (`#logs`) showing the [env audit log](../../agents/agent_environments/agent_env_audit_log.md). Bulk rebuilds carry a batch id that filters the Logs tab (`?batch=<id>`).

### Model Health Warning

A separate, independent signal from image-tag staleness. An environment has a **model health warning** when any of its configured AI models are deprecated, retired, or unavailable to its credential. The warning is a **configuration** problem (remediation: edit the model override or restart to pick up the current catalog default); it is not fixed by a Docker image rebuild.

`AdminAgentEnvironmentPublic.model_health_warning` (`bool`) appears as a column in the admin table beside `is_stale`. It is computed cheaply per row by `evaluate_environment` during `list_environments`. See [Model Freshness](../../agents/agent_environments/model_freshness.md) for the full feature description.

### Bundle Update Availability

A third, independent staleness axis alongside image-tag staleness and model health: whether the environment's agent is a bundle **install** running behind the bundle's latest published revision. `AdminAgentEnvironmentPublic.update_available` (`bool`) is `True` only for a consumer install (`is_publisher_install=False`) whose `installed_revision_id` differs from its bundle's `latest_revision_id`; it is always `False` for publisher installs (a publisher is the source of the revision, so it can never be "behind" it) and for agents that were never published or installed from a bundle. The remediation is **apply-update** (or waiting for the automatic-update sweep, if the install's `update_mode` is `automatic`), not a Docker rebuild — a stale row and an update-available row can be true independently and mean different things. See [Agent Bundles & Installs](../../agents/agent_bundles/agent_bundles.md#applying-an-update-install-owner) for the full update-convergence model.

### In-Use

An environment is **in use** when any of the following is true:
1. `sync_active = true` — a CLI Mutagen sync tunnel is connected.
2. Status is one of `running`, `activating`, `starting`, or `rebuilding`.
3. At least one session sent a message within the last 10 minutes (checked via `last_message_at`).

The admin console surfaces this so that administrators can decide whether to rebuild immediately or wait for activity to stop.

### Bulk Rebuild Cap

A single bulk-rebuild request accepts at most `ADMIN_ENV_MAX_BULK_SIZE` environment IDs (default 200). The UI enforces this on submission; the backend enforces it again independently. Requests exceeding the cap are rejected with HTTP 400. For larger fleets, the admin runs the rebuild in multiple batches.

### Rolling Out an Image or Engine Bump (runbook)

After a deploy that changes a template (engine pin, Dockerfile), every environment is stale. Stopped and suspended environments upgrade by themselves on their next start or activation. For the rest:
1. Open the Versions menu in the toolbar, choose "Outdated" and filter **In use = off** (idle environments), then "Select all stale" and "Rebuild Selected". The rebuilds are throttled by `ADMIN_BULK_REBUILD_CONCURRENCY` and capped per request (`ADMIN_ENV_MAX_BULK_SIZE`); repeat in batches for larger fleets.
2. Watch the header "N outdated" counter and each template's "outdated" count in the Templates card drop to zero. "Show outdated" on a template row narrows the table to its outdated environments.
3. Rebuild the in-use environments off-hours, the same way.

OpenCode sessions that predate OpenCode 2 restart fresh after the upgrade; the chat tells the user so (see [Multi-SDK Support](../../agents/agent_environment_core/multi_sdk.md)). An environment still on a pre-2 image refuses OpenCode turns with a "rebuild it from Admin -> Agent Environments" error. Rollback is a revert of the template change followed by rebuilds.

## User Flows

### Flow 1 — Post-Deployment Audit

1. Admin opens sidebar > Admin > Agent Environments.
2. Page loads. If any environments are behind the current template image, an orange alert banner appears: "N of M environments are behind the current template image."
3. Admin clicks "Select all stale". Every stale environment that is not mid-transition is selected, including those on other pages of the table; the filters stay as they are.
4. Bulk action bar appears: "N envs selected — Rebuild Selected".
5. Admin clicks "Rebuild Selected". A confirm dialog opens, showing the selected environments grouped by template and split by current status (running / stopped / suspended).
6. Admin confirms. A toast shows "Rebuild queued for N environments." and the dialog closes.
7. Status badges in the table transition to amber "rebuilding" in real time as each rebuild starts. Rows return to their final state (running / stopped) when complete.

### Flow 2 — Targeted Rebuild

1. Admin uses the template dropdown to filter to a specific template (e.g., `python-env-advanced`).
2. Admin applies the status filter to narrow further.
3. Admin ticks individual rows and clicks "Rebuild Selected".
4. Confirm dialog lists the specific environments. Admin confirms.

### Flow 3 — Single-Environment Rebuild (row action)

Not yet present in the current table UI — individual rebuilds are triggered via the `/admin/agent-environments/{env_id}/rebuild` endpoint, which the admin can reach programmatically. (A row kebab menu was planned in the implementation draft but is not part of the current UI implementation.)

### Flow 3b — Versions and Templates

1. The table shows Image, OpenCode and Claude Code columns, each against the expected value with a current/outdated state; "unknown" for NULL.
2. The **Versions** menu in the toolbar filters by state (All / Current / Outdated) and by image, OpenCode and Claude Code version. Options come from the whole fleet, so a version never disappears under its own filter.
3. The **Templates** card lists each template's expected image and engine versions and how many environments are outdated, most outdated first (first 5, "Show all" opens a sheet). "Show outdated" narrows the table to that template's outdated environments.

### Flow 4 — Diagnosing an Environment

1. Admin uses the search box to find environments by agent name, instance name, or owner email.
2. Stale badge tooltip shows `current: <short-hash>` and `expected: <short-hash>` side by side.
3. Image tag cells show the first 12 characters of the hash; hovering reveals the full tag, and a copy-to-clipboard icon appears on hover.

## Business Rules

- All admin environment endpoints require `is_superuser = true`. Non-superusers receive HTTP 403 before any data is returned.
- The admin page at `/admin/agent-envs` performs a client-side `beforeLoad` guard checking `user.is_superuser`. Non-superusers are redirected to `/`.
- Environments in a transitional status (`creating`, `building`, `initializing`, `starting`, `rebuilding`, `activating`) cannot be rebuilt and are skipped in bulk operations (returned in the `skipped` list with reason `status_not_allowed`).
- Environments not found by UUID are returned in the `skipped` list with reason `not_found`. The rest of the batch continues.
- Bulk rebuilds run concurrently but are throttled by `ADMIN_BULK_REBUILD_CONCURRENCY` (default 4) to avoid overwhelming the Docker daemon.
- The endpoint returns immediately with `queued_environment_ids` and `skipped`. Real-time progress arrives via the existing `ENVIRONMENT_STATUS_CHANGED` WebSocket events already subscribed by the admin page.
- A `SecurityEvent` row (`event_type = "admin.environment.rebuild"`) is written for every rebuild an admin triggers, recording `env_id`, `agent_id`, `initiator_user_id`, and whether it was a bulk operation.
- The table's **Bundle** column and `update_available` filter apply the same rule as everywhere else in the bundle feature: `update_available` is computed, never stored, and is `False` for publisher installs and non-bundle agents regardless of revision state. There is no bulk "apply update" action on this page — an admin can only rebuild the Docker image here; the agent owner (or the automatic-update sweep) applies bundle content updates from the agent's own Config tab.

- `versions_current` is computed per row, never stored. `outdated_count` in the list response counts outdated rows of the filtered, unpaginated set (the client cannot count it past the 500-row page); each template's `outdated_envs` counts over all its environments.
- The version filters are exact matches; the literal `unknown` matches NULL.

## Integration Points

| System | Integration |
|--------|-------------|
| [Agent Environments](../../agents/agent_environments/agent_environments.md) | `EnvironmentLifecycleManager.rebuild_environment()` is the single entry point for all rebuild operations. Admin-triggered rebuilds use this path unchanged. |
| [Agent Environment Core](../../agents/agent_environment_core/agent_environment_core.md) | The `current_image_tag` field is written inside `_update_environment_config()` during any start or rebuild; `last_build_at` is written on rebuild completion. |
| [Realtime Events](../realtime_events/event_bus_system.md) | The admin page subscribes to `ENVIRONMENT_STATUS_CHANGED` to update table rows in real time as rebuilds progress. |
| [Model Freshness](../../agents/agent_environments/model_freshness.md) | The `model_health_warning` column is computed by `evaluate_environment` per row during `list_environments`. Distinct from `is_stale`: different cause, different remediation. |
| [Agent Bundles & Installs](../../agents/agent_bundles/agent_bundles.md) | The **Bundle** column and `update_available` filter surface each row's bundle provenance and revision drift, computed from a batched `AgentBundle`/`AgentBundleRevision` join in `list_environments`. A third staleness axis alongside image-tag staleness and model health — see "Bundle Update Availability" above. |
| [Multi-SDK Support](../../agents/agent_environment_core/multi_sdk.md) | The engine versions and the image manifest the console shows are the pins documented there (OpenCode 2.2.5 over ACP, Claude Code CLI 2.1.318). Per-turn usage metadata records the same engine and image versions. |
| Security Events | Each admin-triggered rebuild emits a `SecurityEvent` row for audit purposes. |
| Sidebar | The "Agent Environments" entry in `AdminMenu.tsx` (between Users and Knowledge Sources) is only rendered for superusers. |

## Edge Cases

- **Template directory missing**: Row is displayed with `expected_image_tag = null` and `is_stale = true`. The rebuild action is disabled; the UI shows a "template missing" tooltip.
- **Agent deleted mid-rebuild**: The lifecycle manager raises an error and marks the environment `error`. The `ENVIRONMENT_STATUS_CHANGED` event updates the row.
- **Env already rebuilding**: Returned in `skipped` with `status_not_allowed`. No double-rebuild.
- **Bulk > 200 items**: HTTP 400 with a descriptive error message. Selection is preserved so the admin can split it.
- **NULL `current_image_tag`** (pre-migration environments): Always treated as stale. Next rebuild or start populates the column.
- **Manifest read fails or image predates versioning**: the stored versions stay as they were (NULL for a never-recorded environment); the row shows "unknown" and counts as outdated. The same holds for an image-source read when the image is missing, Docker is unreachable, or the image carries no version LABELs.
- **Docker daemon unreachable**: All rebuilds in the batch fail; each environment transitions to `error` status with a message in `status_message`. The bulk endpoint still returns `queued_environment_ids` as queued.
