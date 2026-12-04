# Agent Environment Audit Log — Technical Reference

## File Locations

### Backend
- `backend/app/models/environments/agent_env_action_log.py` — `AgentEnvActionLog`, `AgentEnvActionOutput`, public models (`AgentEnvActionLogPublic`, `AgentEnvActionLogsPublic`, `AgentEnvActionLogDetailPublic`, `AgentEnvActionOutputPublic`, `AgentEnvAuditCatalogPublic`)
- `backend/app/alembic/versions/b53978f22fba_env_audit_log.py` — migration
- `backend/app/services/environments/env_audit/catalog.py` — kinds, statuses, actor types, triggers, actions, `is_noise`, `snapshot_versions`
- `backend/app/services/environments/env_audit/context.py` — `env_action_context`, `env_action_default`, `bind_env_action_context`, `EnvActionCtx`, `OpenOperation`, `actor_from_user`, `actor_from_ui`
- `backend/app/services/environments/env_audit/operation.py` — `audited_operation` wrapper used by the lifecycle manager
- `backend/app/services/environments/env_audit/writer.py` — `EnvAuditWriter`
- `backend/app/services/environments/env_audit/output_capture.py` — window and pre-removal capture, redaction
- `backend/app/services/environments/env_audit/retention.py` — `EnvAuditRetentionService` (`purge`, `anonymise_user`)
- `backend/app/services/environments/env_audit/retention_scheduler.py` — hourly purge job
- `backend/app/services/environments/agent_env_action_log_service.py` — query side (`AgentEnvActionLogService`, `EnvAuditFilters`)
- `backend/app/services/environments/environment_lifecycle.py` — `_stamp_core_version`, `_read_core_version`, `_record_runtime_manifest`
- `backend/app/services/environments/template_image_service.py` — `compute_core_hash`
- `backend/app/env-templates/app_core_base/core/VERSION`, `backend/app/env-templates/app_core_base/core/server/runtime_manifest.py` — env-core version (`live["env_core"]`)
- `backend/app/api/routes/environments.py`, `backend/app/api/routes/admin_environments.py` — endpoints
- `backend/app/api/routes/users.py` — `anonymise_user` in both user-delete routes
- `backend/app/core/config.py` — `ENV_AUDIT_LOG_RETENTION_DAYS`
- `backend/app/main.py` — starts and stops the purge scheduler (not under `TESTING`)

### Frontend
- `frontend/src/routes/_layout/admin/agent-envs.tsx` — Environments / Logs tabs (`#logs`), search params `env`, `batch`
- `frontend/src/components/Admin/AgentEnvLogs/` — `AgentEnvLogsTab.tsx`, `AgentEnvLogFilterMenu.tsx`, `agentEnvLogColumns.tsx`
- `frontend/src/components/Admin/Environments/EnvironmentsTab.tsx` — the former page body
- `frontend/src/components/Environments/AuditLog/` — `OperationDetailsDialog`, `OperationFacts`, `OperationStepsList`, `OperationOutputPane`, `EnvHistoryRow`, `AuditStatusDot`, `envAuditLabels.ts`, `useCopyText.ts`
- `frontend/src/components/Environments/EnvironmentActionLogsModal.tsx` — owner history (opened from `EnvironmentCard.tsx`)

## Database Models

### `agent_env_action_log`
One table for all row kinds. `environment_id` and `agent_id` are plain indexed UUIDs, no FK (nullable `environment_id`). Key columns: `kind`, `scope` (`environment`; `platform` reserved), `operation_id` (root: own id; step: the root's id; read/event: own id), `batch_id`, `action`, `status`, `cause`, `summary` (512), `detail` (text), `executed_at` (root: start time), `actor_type`, `actor_user_id`, `actor_label`, `trigger`, denormalised `agent_name`, `instance_name`, `env_template`, `owner_id`, `owner_email`, `started_at`, `finished_at`, `duration_ms`, `versions_before`/`versions_after` (JSONB), `has_output`, `is_noise`, `meta` (JSONB: `exit_code`, `lines`, `command` (CLI/chat command, redacted), `source_ip`, `failed_step_id`, `core_version_drift`). Roots are updated once at finish; every other kind is immutable. `detail`, `summary` and `meta` must never hold secrets.

Indexes: `ix_eal_executed_at`, `ix_eal_env_executed`, `ix_eal_owner_executed`, `ix_eal_list_default` (partial: `kind <> 'step' AND is_noise = false`), `ix_eal_operation_id`, `ix_eal_in_progress` (partial), `ix_eal_batch_id` (partial), `ix_eal_agent_id`.

### `agent_env_action_output`
`action_log_id` (FK CASCADE), `operation_id`, `environment_id`, `source` (`window` | `pre_removal_tail`), `container_name`, `window_start`/`window_end`, `content`, `byte_size`, `truncated`, `redaction_hits`, `captured_at`.

### `AgentEnvironment` additions
`env_core_version` (String(32)), `env_core_hash` (String(12)); `AgentEnvironmentPublic.env_core_version`. `AdminBulkRebuildResponse.batch_id`.

## Context propagation

`env_action_context(**fields)` sets a contextvar (`EnvActionCtx`: `actor_type`, `actor_user_id`, `actor_label`, `trigger`, `batch_id`, `open_operation`). Set it inside the coroutine or thread body that does the work, never around a spawn call. `env_action_default` lets an outer entry point win. Spawn sites that run a coroutine later or in another context wrap it in `bind_env_action_context(coro)`. `operation_id` and `operation_env_id` are read-only properties of the open operation. `OpenOperation.closed` is set when the root finishes, so later tasks stop nesting under it.

## Writer (`EnvAuditWriter`)

All static, own session via `core_db.create_session()`, every method swallows and logs errors. `open_operation`, `finish_operation` (rolls step errors up), `annotate_operation(op_id, meta)`, `record_step`, `record_read(env_id, agent_id, action, status=..., meta=...)` returning the row id, `finish_read`. `is_noise` is computed at write (roots get a provisional value on open) and recomputed at finish.

`audited_operation(env, agent, action)` (in `operation.py`) is used inside the `EnvironmentLifecycleManager` public methods: root when no operation for that env is open, else a step. On exit it finishes the root and schedules the window capture for create/start/stop/suspend/wake/restart/rebuild.

## Output capture

`capture_window` (fire-and-forget after the op; window `started_at - 1 s` to `finished_at + 2 s`; 10 s timeout) and `capture_pre_removal_tail` (awaited before container removal, last 500 lines, 3 s timeout; skipped when the current action trigger is `user_cleanup` or the `AgentEnvironment` row no longer exists, and `_store_output` also stores nothing when the row is gone). Order: redact, then cap. Caps: 256 KiB, 2 000 lines. Redaction: credential secrets from the improvement secret scrubber, `.env` values whose key matches `KEY|TOKEN|SECRET|PASSWORD` (the file's contents at capture time), the auth token, plus regexes for `Bearer`, `sk-ant-` and `sk-` tokens. Adapter support: `get_logs_window` on the adapters.

Terminal reads (`EnvironmentConsoleService`, terminal session): teardown runs in a `finally`, so `finish_read` always closes the row. Outcomes (`exit_reason` / status): normal end `client_disconnect` / `success`; heartbeat token check `token_expired` / `success`; env-core shell unreachable `env_unreachable` / `error`; task cancelled `cancelled` / `interrupted`; any other exception `error` / `error`.

## Retention

`EnvAuditRetentionService.purge(session, now=None)` deletes rows older than the setting in chunks of 5 000 (commit per chunk; outputs by CASCADE), skipping the protected row per critical environment (newest step/event with `status=error` and `cause == critical_cause`, plus that row's `operation_id` root), then marks `in_progress` operations and reads started more than 6 h ago `interrupted` (not noise). `anonymise_user(session, user_id)` runs on the route session with no commit of its own, in both `DELETE /users/me` and the admin delete. `retention_scheduler.py` runs `run_purge` hourly (`max_instances=1`).

Setting: `ENV_AUDIT_LOG_RETENTION_DAYS` (default 30; a validator rejects values below 1).

## API

All under `/api/v1`. Authorisation: owner endpoints require the environment's owner (superuser allowed; 404 missing, 403 non-owner); admin endpoints require a superuser.

| Method | Path | Notes |
|--------|------|-------|
| GET | `/environments/{id}/action-logs` | Params `skip`, `limit`, `roots_only=false`, `include_noise=true`. Returns `AgentEnvActionLogsPublic`. |
| GET | `/environments/{id}/action-logs/{log_id}` | `AgentEnvActionLogDetailPublic` (log, steps ascending, outputs). 404 if the row belongs to another environment. |
| GET | `/admin/agent-environments/action-logs` | Multi-value `action`, `status`, `actor_type`, `trigger`, `kind`; `environment_id`, `agent_id`, `owner_id`, `batch_id`, `actor_user_id`; `date_from`, `date_to`; `search` (agent, instance, owner email, actor label); `include_noise=false`; `include_steps=false`; `skip`; `limit` (1..200, default 50). |
| GET | `/admin/agent-environments/action-logs/catalog` | `AgentEnvAuditCatalogPublic` (actions, triggers, actor types, kinds, statuses). |
| GET | `/admin/agent-environments/action-logs/{log_id}` | Detail. |

Admin single and bulk rebuilds are spawned via `create_task_with_error_logging` (tests collect them with `drain_tasks()`; `admin_environment_service.create_session` is a base session target).

`POST /admin/agent-environments/bulk-rebuild` returns `batch_id`; each queued rebuild's rows carry it.

## Env-core version and hash

`_stamp_core_version` runs at core copy: reads `core/VERSION` and `compute_core_hash` of the **template** core (never the instance copy), flags `meta.core_version_drift` on the open operation when the hash changed under an unchanged version, then stores both on the environment. `compute_core_hash` is a 12-hex SHA-256 over sorted relative paths and file contents, memoised per process by the sorted `(relpath, size, st_mtime_ns)` of the included files (rename or delete changes the key; an edit that keeps both size and mtime unchanged is invisible). `_record_runtime_manifest` stores `live.env_core` and leaves the column untouched when absent.

## Frontend behaviour

- Admin list always sends `include_noise` and never `include_steps`; the Period facet becomes a client-computed UTC `date_from`; rows are refreshed by polling only, never by sockets (`ENVIRONMENT_STATUS_CHANGED` goes to the owner's room and fires before the root finishes): "running" = `in_progress` with `started_at` (or `executed_at`) under 1 h old (older rows are orphaned, not polled; retention marks them interrupted); "settling" = running, or an operation-kind row with `has_output === false` that finished under 30 s ago (`auditPolling.ts`). The admin list polls every 5 s while any row is running, else every 30 s on page 1; detail and owner history poll every 5 s while settling. `has_output` can lag the status by one poll.
- Scope: `/admin/agent-envs?env=<uuid>` or `?batch=<uuid>` with `#logs`.
- Owner history: `roots_only=true`, `limit=25`, "Load older"; rows are deduped by `id` across pages (offset paging can repeat a root).
- A root with `meta.failed_step_id` opens with that step expanded; `meta.core_version_drift` shows "Core changed without version bump".
