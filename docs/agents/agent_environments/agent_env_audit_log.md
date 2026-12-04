---
feature: agent_env_audit_log
domain: agents
one_liner: "Records every operation on an agent environment with its trigger, duration, versions, steps and container output, visible to admins fleet-wide and to owners per environment."
docs:
  tech: agent_env_audit_log_tech.md
affects: [admin_agent_environments, agent_environments]
---
# Agent Environment Audit Log

## Purpose

Answers "what happened to this environment, who or what did it, and what did the container say". Every lifecycle operation (create, start, stop, suspend, wake, restart, rebuild, delete, discard) is recorded with its trigger, duration, the image/engine/env-core versions before and after, the sub-steps it ran and the container output from its time window. Admins see the whole fleet on the **Logs** tab of the admin environments page; owners see their own environment's history. The log evolved from the critical-state action log (see [Agent Environment Critical State](./agent_env_critical_state.md)), which is now one slice of it.

## Core Concepts

### Row kinds

| Kind | Meaning |
|------|---------|
| `operation` | The root of one lifecycle operation. Written when it starts (`in_progress`), updated once when it finishes. Its `executed_at` is its start time. |
| `step` | A sub-action inside an operation: rebuild, setup after rebuild, package install, system package install, workspace setup, credential sync, file sync, provisioning. Immutable. |
| `read` | An audited read (see below). |
| `event` | A standalone row with no enclosing operation: pre-existing rows from before the audit log, and a CRON run skipped outside an operation. |

A lifecycle call made while an operation for the same environment is open becomes a step of it (restart records stop and start as steps; rebuild and delete record their stop).

### Status

`success`, `error`, `skipped`, `in_progress`, `interrupted`. A root is `error` when any of its steps errored; its cause and summary come from the last failing step unless the root's own exception supplies them, and `meta.failed_step_id` points at that step. A cancelled operation or step finishes `interrupted`. An `in_progress` operation or read older than 6 hours is turned into `interrupted` by the retention job (a later finish overwrites it). Reads can also have status `error`.

### Actor and trigger

Each row carries an **actor type** and a **trigger**:

- Actor types: `user` (the owner), `admin` (a superuser acting on someone else's environment), `system` (cleanup, build discard, plugin sync), `scheduler`, `cli`, `agent`, `external` (webhook, A2A, email, guest/webapp), `unknown`.
- Triggers name the entry point: `owner_ui`, `admin_ui`, `admin_rebuild`, `admin_bulk_rebuild`, `agent_create`, `env_switch`, `env_reconfigure`, `agent_delete`, `user_cleanup`, `build_discard`, `bundle_*`, `plugin_sync`, `ai_credential_change`, `session_autowake`, `usage_intent`, `agent_api_wake`, `webapp_wake`, `status_refresh`, `cron_run`, `cron_skipped`, `webhook`, `suspension_idle`, `cli_*`, `chat_command`, `console`, `unknown`. The full list is the catalog in the tech doc. Agent creation's start, restart and rebuild carry `agent_create`.
- A caller that sets no context records `unknown` for both. Scheduler-actored rows keep the actor user and label empty; user-cleanup and build-discard rows are `system`-actored and carry no owner identity.
- A lifecycle call from a task spawned by an operation, after that operation has finished, opens its own root instead of nesting under the finished one.

### Noise rule

Each row stores `is_noise`. Reads are noise, and so are start, stop, suspend and wake unless a human asked directly (triggers `owner_ui`, `admin_ui`, `cli_restart`, `cli_wake`). Errors and interruptions are never noise. A root gets a provisional `is_noise` when it opens, so a routine automatic operation stays hidden from the default admin list for its whole life; the finish recomputes it from the final status. The admin list hides noise by default; the owner list shows it by default.

### Versions and env-core drift

Each root stores `versions_before` and `versions_after`: image tag and version, env version, env-core version and hash, OpenCode, Claude Code and SDK versions, and the source of the record. The env-core version comes from `app_core_base/core/VERSION`. When the template core's content hash changed since the environment's last copy but `VERSION` did not, the operation is flagged `meta.core_version_drift` and the UI shows "Core changed without version bump". This is a signal only; nothing is blocked. The hash covers file paths and contents of the template core, excluding `VERSION`, `__pycache__`, `node_modules`, dot-directories, `*.pyc`/`*.pyo` and `.DS_Store`. A first copy (no stored hash) never flags.

### Audited reads

| Read | Action | Notes |
|------|--------|-------|
| Terminal session | `terminal_session` | Opens in progress, always closed (also on cancel, error or an unreachable shell) with duration and exit reason; trigger `console`. The terminal's `SecurityEvent` rows are unchanged. |
| Logs follow | `logs_follow` | Open and close; trigger `console`. |
| Logs snapshot | `logs_snapshot` | Trigger `owner_ui`, `meta.lines`. |
| CLI exec | `cli_exec` | Command preview (redacted, capped), exit code. |
| Chat `/run:<cmd>` | `run_command` | Command name and redacted preview. |

Not audited: workspace browsing and downloads, artifact and database viewer reads, health and status polls, scheduler and webhook pre-commands, and the adapter's internal commands.

### Container output

For create, start, stop, suspend, wake, restart and rebuild, the container output of the operation's window is captured after the operation finishes (best effort, never delays or fails it). Rebuild and delete also capture the last lines of the container before it is removed. No output is stored for a `user_cleanup` discard or when the environment row is already gone (a build discard), because the secrets to redact cannot be collected; an ordinary delete still captures the pre-removal tail. Output is redacted first, then capped (`byte_size` and `truncated` describe the stored text), and redacted (agent credential secrets, secret-looking values from the instance `.env`, the environment auth token, bearer tokens and API-key patterns) and stored apart from the row; the row is flagged `has_output`.

### Retention and deleted rows

Rows and output are purged after `ENV_AUDIT_LOG_RETENTION_DAYS` (default 30, minimum 1; the app refuses to start below 1). The job runs hourly. The newest step or event whose cause equals the environment's current critical cause is kept while the environment is critical, together with the root operation it belongs to (and so that root's output). Rows carry no foreign keys: they survive deletion of the environment or agent and stay filterable by the old ids. An owner gets 404 for a deleted environment's rows; admin endpoints still list them.

### Deleting a user

Deleting a user (self-delete or admin delete) anonymises their identity in audit rows in the same transaction: owner and actor ids become empty, the labels read "Deleted user", and `meta.source_ip` is removed from their own rows. Rows stay until normal retention. An admin's own rows keep the admin identity. Free text (summary, detail, container output) is not scrubbed; it expires with retention.

## User Flows

- **Admin**: opens `/admin/agent-envs#logs`, filters by action, status, actor type, trigger, kind and period, or searches agent, instance, owner and actor; opens a row to see facts, steps and output. A bulk rebuild shows a batch link that scopes the tab (`?batch=<id>`); an environment link scopes it (`?env=<id>`).
Switching tabs on the page drops `?env`/`?batch` by design; the links into Logs and the bulk-rebuild toast keep them.
- **Owner**: opens the environment's history from the environment card; sees operations only, 25 at a time with "Load older"; a failed root opens with its failing step expanded.

## Integration Points

- [Admin Agent Environments](../../application/admin_agent_environments/admin_agent_environments.md): hosts the Logs tab; bulk rebuilds carry the batch id.
- [Agent Environments](./agent_environments.md): the lifecycle manager writes the rows; callers set the actor context.
- [Agent Environment Critical State](./agent_env_critical_state.md): critical-state failures are step/event rows here; the "Show details" modal reads the same rows.
- [Agent Environment Console](./agent_env_console.md): terminal and logs reads.
- [Agent Environment Core](../agent_environment_core/agent_environment_core.md): `core/VERSION` and the runtime manifest `env_core` field.

## Edge Cases

- Audit writes use their own database session and never raise into the operation; if the root cannot be opened the operation runs unaudited.
- A process death mid-operation leaves `in_progress` until the retention job marks it `interrupted`.

## Changelog

- Initial version: audit log with operations, steps, reads, output capture, retention, anonymisation, env-core version and drift.
- Fix round: protected critical-cause rows keep their root; no output for `user_cleanup` or row-gone discards; redact before cap; terminal read rows always close.
