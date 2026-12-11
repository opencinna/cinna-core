---
feature: system_notifications
domain: application
one_liner: "Generic platform notification layer that emails typed alerts, immediately or as a periodic combined digest, to users based on their own notification preferences."
docs:
  tech: system_notifications_tech.md
affects: [agent_improvement_requests]
---
# System Notifications

## Purpose

System notifications are platform-initiated messages sent to users when significant events occur in their agent ecosystem. The feature introduces a **generic notification layer** designed to carry any number of future notification types without requiring re-architecture: a typed catalog drives all dispatch logic, per-user preferences live in a dedicated table, and a built-in throttle prevents inbox storms.

Four notification types are currently active: `session_error` (session ended with an error),
`model_deprecated` (an environment's AI model is deprecated or unavailable), and
`environment_critical` (a running environment's provisioning step failed, or a CRON run was skipped
because the environment is in a critical state), and `improvement_requests` (another user sent an
improvement request to one of the owner's agents; the first **digest-mode** type).

## Core Concepts

- **Notification Catalog** — The code-only registry of every notification type the platform supports. Each entry defines user-facing copy, the default opt-in state, the email template, the subject builder, and the dedup key. No database table; adding a new type requires no schema migration.
- **Delivery mode** — Each catalog type is either `immediate` (rendered and emailed the moment it happens, throttled) or `digest` (queued in an outbox and emailed later, combined with other digest topics).
- **Notification Digest** — One email per user, sent by a periodic sweep, holding one section per digest topic that has open items. See [Digest delivery](#digest-delivery).
- **Outbox** — The `pending_notification` table: one row per queued digest item (recipient, type, subject id), stamped sent or dropped by the sweep.
- **System Notification** — A platform-generated alert about a backend event, distinct from agent-authored messages or activity feed entries. Currently email-only.
- **Notification Preference** — A per-user, per-type record that overrides the catalog default. A missing preference row means "use the catalog default."
- **Throttle** — An in-memory gate preventing duplicate or burst notifications: per-(type, session) dedup within a 30-minute window, plus a per-user cap of 5 emails per 15-minute window.
- **Platform Email Sender** — The shared SMTP configuration (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `EMAILS_FROM_EMAIL`, `EMAILS_FROM_NAME`). The same sender handles password-reset emails, new-user invitations, and all system notifications. When `SMTP_HOST` or `EMAILS_FROM_EMAIL` is not set, `emails_enabled` resolves to `False` and all notification dispatch is skipped.

## Notification Types

### `model_deprecated` — Deprecated AI model email

**Label:** "Deprecated AI models"
**Description:** "Email me when one of my agent environments is configured to use an AI model that is deprecated or no longer available."
**Default:** enabled for all users
**Recipient:** the agent owner (`Agent.owner_id`)

**When it fires**

Dispatched by the model-discovery cron (daily) after refreshing the per-credential available-model
cache. `dispatch_model_deprecation_notifications` evaluates every environment and fires a
notification when an environment **newly transitions** into a warning state. In-memory
transition tracking (`_warned_env_ids`) ensures the email fires only once per deprecation event,
not on every daily run for a persistently-broken environment.

**Email content**

- Subject: `{PROJECT_NAME} — Update the AI model for {instance_name}`
- Body: agent name, environment name, per-mode detail (affected model + CTA copy), deep link to
  the agent page (`{FRONTEND_HOST}/agent/{agent_id}`), and a footer note to turn off notifications.
- `dedup_scope="environment_id"` (throttle on environment, not session).

**Remediation CTAs:**
- Frozen override (pinned to a retired/unavailable model): "Edit or clear the model override, then restart."
- Stale default (catalog default not in discovered list): "Restart to use the current model."

See [Model Freshness](../../agents/agent_environments/model_freshness.md) for the full feature description.

---

### `session_error` — Session error email

**Label:** "Session errors"
**Description:** "Email me when one of my agent sessions ends with an error."
**Default:** enabled for all users (no preference row needed to receive it)
**Recipient:** always the session owner (`Session.user_id`) — never the email-integration address or any other party

**When it fires**

A `session_error` notification is dispatched from two error paths, both routed through a single choke point (`ActivityService._notify_session_error()`):

1. **Stream error path** (`STREAM_ERROR` event) — when a background stream fails while the user is disconnected. `ActivityService.create_error_activity()` creates the `error_occurred` activity and then calls `_notify_session_error()`.
2. **Agent-declared error path** (`SESSION_STATE_UPDATED` event with `state="error"`) — when the agent uses the `update_session_state` tool to declare an error outcome with a summary. `ActivityService.handle_session_state_updated()` creates the `error_occurred` activity and then calls `_notify_session_error()`.

In both cases the `error_occurred` activity is always created first; the notification is a side-effect that is failure-isolated from the activity pipeline.

**Email content**

- Subject: `{PROJECT_NAME} — Session error on agent {agent_name}`
- Body: agent name, session title, truncated error text (at most 500 characters), a "View session" button linking to `{FRONTEND_HOST}/sessions/{session_id}`, and a footer note: "Turn these off in Settings → Notifications."
- No stack traces, credentials, or full prompt text are ever included.

---

### `environment_critical` — Environment needs attention email

**Label:** "Environment needs attention"
**Description:** "Email me when one of my agent environments starts but a setup step fails, or a scheduled run is skipped because the environment is unstable."
**Default:** enabled for all users
**Recipient:** the agent owner (`Agent.owner_id`)

**When it fires**

Two scenarios share this single notification type:

1. **Setup failure** (`_enter_critical_state` in `EnvironmentLifecycleManager`): a Docker container starts healthy but a post-start step fails (custom package install, system package install, credential sync) while the container remains alive. Fires exactly once per `false → true` transition, gated by a process-local set (`_critical_warned_env_ids`). A recovered environment is removed from the set so a future re-failure re-emails.

2. **CRON skip** (`_skip_schedule_for_critical_env` in `agent_schedule_scheduler`): a due schedule is skipped because the active environment is in critical state. The scheduler polls every minute; the shared `environment_id` dedup key throttles this to at most one email per 30 minutes per environment.

The two scenarios share one dedup key (`environment_id`) so that once the owner is told "this env needs attention," the repeated CRON polls do not produce additional emails within the throttle window.

**Email content**

- Subject: `{PROJECT_NAME} — Action needed for {instance_name}`
- Body: agent name, instance name, brief cause line (`summary`, ≤500 characters), a link to the agent page (`{FRONTEND_HOST}/agent/{agent_id}`)
- Full `detail` (raw uv output, full exception text) is **intentionally omitted** from the email — it lives behind the owner-gated action-log route
- `dedup_scope="environment_id"`

See [Agent Environment Critical State](../../agents/agent_environments/agent_env_critical_state.md) for the full feature description.

---

### `user_message` — Message from another person

Immediate, on by default, label "Messages". The email names the sender and the title with a link, never the summary, body or files. It has its own throttle bucket (`throttle_bucket="user_message"`, 5 per 15 minutes) so other people cannot use up the cap of the other types. See [User Messages](../user_messages/user_messages.md).

---

### `improvement_requests` — Improvement requests digest

**Label:** "Improvement requests"
**Description:** "Email me a digest when other people send improvement requests to my agents (session shares and API capability requests). Sent at most every ~20 minutes."
**Default:** enabled for all users
**Delivery:** `digest` (never sent immediately)
**Recipient:** the request's recipient, `AgentImprovementRequest.owner_user_id`

**When it queues**

After an improvement request is committed, `ImprovementRequestService` queues one outbox row for the owner. Both kinds queue: `session` (a shared session) and `agent_api` (a capability request, including the account-CLI path). Only **external** requests notify: a request whose requester is the owner is never queued.

**When it is dropped at send time** (the row is not emailed): the request was deleted, is no longer `new` (the owner already handled it), or is no longer external.

**Email content** (one section, grouped by target agent, agents sorted by name, items by creation time)

- Per item: requester display name only (never email), a line "Shared a session" or "API capability request: {title}" (title <= 120 characters), and an optional comment excerpt (<= 280 characters, whitespace collapsed).
- Per agent: a link `{FRONTEND_HOST}/agent/{agent_id}#configuration` labelled "Open Improvement Requests".
- Subject when it is the only section: `{PROJECT_NAME} — {n} new improvement request(s)`.
- **Never included:** the session transcript or snapshot, prompts, memory, any other context, or the requester's email.
- There is no per-email item cap.

See [Agent Improvement Requests](../agent_improvement_requests/agent_improvement_requests.md).

## Digest delivery

1. A digest-mode event writes an outbox row (`enqueue`). Enqueue checks no preference; it only skips duplicates (same user, type, subject).
2. A background sweep runs every 10 minutes (`NOTIFICATION_DIGEST_INTERVAL_MINUTES`). A user is **due** once their oldest open row is at least 10 minutes old (`NOTIFICATION_DIGEST_MIN_AGE_MINUTES`), so the worst-case delay is about 20 minutes.
3. For a due user the sweep sends **one combined email** with every open row, one section per topic (ordered by the topic's section order). With a single section the subject is the topic's own; with several it is `{PROJECT_NAME} — Your digest: {n} updates`.
4. Preferences are read only at send time, per topic: a topic the user turned off is dropped and its section omitted. Toggling back on does not resurrect dropped rows.
5. Rows are dropped, not retried, while platform SMTP is unconfigured, when the user is missing, inactive or has no confirmed email, when the type is unknown, or when the topic finds the item no longer relevant. A failed send (SMTP or render) leaves the rows open for the next sweep; a row is dropped after 5 failed attempts.
6. Sent and dropped rows are purged after 7 days.

## User Flows

### 1. Receive a session-error email

1. User's agent session ends with an error (stream failure or agent-declared).
2. Platform creates an `error_occurred` activity (visible in the sidebar bell and Activities page).
3. If platform email is configured and the user has not disabled session-error notifications, the platform sends an email to the session owner.
4. The throttle suppresses additional emails for the same session within 30 minutes and caps the total to 5 emails per 15 minutes per user across all sessions.
5. User clicks "View session" in the email and is taken directly to the session page.

### 2. Opt out of session-error emails

1. User opens **Settings > My profile** tab.
2. The "Notifications" card (beside the User Information card) shows one toggle per catalog type.
3. User turns off "Session errors".
4. Platform saves the preference; future session-error emails for this user are suppressed.

### 3. Re-enable notifications

1. Same path as above — user turns the toggle back on.
2. Preference row is updated; the catalog default no longer applies.

## Business Rules

- **Default on:** the `session_error` type has `default_email_enabled=True`. Users who have never changed this setting receive session-error emails without taking any action.
- **Preference resolution:** the effective setting is the stored preference row when it exists, otherwise the catalog default. A user who has never touched the setting is treated identically to one who has explicitly enabled it.
- **Catalog-driven list:** the Settings UI renders one toggle per catalog entry. New notification types appear in the UI automatically after a client regeneration — no frontend code change required.
- **Digest bypasses the throttle:** the in-memory dedup and per-user cap apply to `immediate` types only; digest volume is bounded by the sweep itself (one email per user per sweep).
- **At-least-once delivery:** `sent_at` is written only after the SMTP server accepted the email, so a crash between SMTP and the commit resends the digest on the next sweep.
- **Multi-worker safe:** every worker runs the scheduler, but a Postgres advisory lock lets one sweep run at a time.
- **Mode guards:** `notify()` refuses digest types and `enqueue()` refuses immediate types (warning, no-op).
- **Owner-only recipient:** the notification always goes to `Session.user_id`. It is never sent to the email-integration sender address, a workspace admin, or any third party.
- **Failure isolation:** a notification dispatch failure (SMTP error, template render error, or any other exception) is caught, logged, and swallowed. It never propagates into the activity creation or event pipeline.
- **Dedup prevents double-send:** both error paths share the same `_notify_session_error()` helper. If both somehow fire for the same session (edge case), the per-(type, session_id) dedup TTL ensures only one email is sent.
- **Throttle is best-effort:** the throttle state is in-process memory. On a process restart the state resets, which may result in at most one extra email shortly after a deploy. This is intentional; a distributed throttle (Redis) is not justified for the MVP.
- **emails_enabled guard:** when the platform is configured without SMTP (`SMTP_HOST` or `EMAILS_FROM_EMAIL` not set), all dispatch is silently skipped. A one-time WARNING is logged to avoid log spam.
- **Inactive or missing user:** if the session owner's account is inactive or has been deleted, dispatch is skipped silently.
- **Unknown notification type on PUT:** a PUT to a type not in the catalog returns HTTP 404.

## Integration Points

- [Agent Activities](../agent_activities/agent_activities.md) — creating an `error_occurred` activity is the trigger point for `session_error`. The notification dispatch is a side-effect of that creation; the activity itself is the source of truth and is unaffected by notification failures.
- [Agent Sessions](../agent_sessions/agent_sessions.md) — the session row provides the owner (`user_id`), session title, and the `session_id` used for dedup and the deep link in the email.
- [AI Credentials](../ai_credentials/ai_credentials.md) — the daily model-discovery cron populates `AICredential.discovered_models`, which `dispatch_model_deprecation_notifications` reads to evaluate model health and fire `model_deprecated` notifications.
- [Model Freshness](../../agents/agent_environments/model_freshness.md) — the `model_deprecated` notification type is dispatched from the discovery cron when an environment newly transitions into a warning state.
- [Agent Environment Critical State](../../agents/agent_environments/agent_env_critical_state.md) — the `environment_critical` notification type is dispatched on the `false → true` critical-state transition (setup failure) and on each CRON skip (throttled).
- [Auth / Users](../auth/auth.md) — preferences live in a new table FK-referenced to `user`; no new column on the `user` table. The recipient address is `User.email`.
- [Agent Improvement Requests](../agent_improvement_requests/agent_improvement_requests.md) — the first digest topic: creating an external request queues the owner's `improvement_requests` outbox row.
- [Realtime Events](../realtime_events/event_bus_system.md) — the `STREAM_ERROR` and `SESSION_STATE_UPDATED` events on the event bus are what trigger the two error paths in `ActivityService`.
- [Email Integration / Mail Servers](../email_integration/mail_servers.md) — **distinct** from the admin-owned, server-scoped IMAP/SMTP mail servers used by email server channels. System notifications use the platform-level SMTP sender configured via `SMTP_*` environment variables, not the `mail_server_config` table.

## Settings UI Location

Settings → My profile tab → "Notifications" card (in a two-column grid beside the User Information card). The card renders one Switch per catalog type using data from `GET /notification-settings/`. Future notification types appear automatically without frontend changes.

## Security

- Preferences are read and written only for `CurrentUser` — no admin surface and no cross-user access.
- Email bodies contain only the agent name, session title, and a truncated (≤500 characters) error message. No stack traces, credentials, prompt content, or internal identifiers are included.
- The recipient is always the session owner; the platform never leaks one user's session data to another.
- SMTP credentials are env-var only and never logged.

## Changelog

- Added the `user_message` type and the per-type `throttle_bucket`.
- Added digest delivery mode (outbox + periodic sweep + one combined email per user) and the `improvement_requests` type.
