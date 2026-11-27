# System Notifications — Technical Details

## File Locations

### Backend

- `backend/app/models/notifications/user_notification_setting.py` — `UserNotificationSetting` (table), `UserNotificationSettingUpdate`, `NotificationSettingItem`, `NotificationSettingsPublic`
- `backend/app/services/notifications/notification_catalog.py` — `NotificationType` enum, `NotificationTypeMeta` dataclass, `NOTIFICATION_CATALOG` dict
- `backend/app/services/notifications/notification_catalog_types.py` — dependency-free `DeliveryMode`, `DigestItem`, `DigestGroup`, `DigestSection`, `DigestTopic` (re-exported by the catalog; imports nothing from `app.services`)
- `backend/app/services/notifications/notification_service.py` — `SystemNotificationService` (dispatch + throttle; `enqueue` delegate)
- `backend/app/services/notifications/notification_digest_service.py` — `NotificationDigestService` (`enqueue`, `run_sweep`), `DigestSweepResult`
- `backend/app/services/notifications/notification_digest_scheduler.py` — APScheduler job, leader lock; started/stopped from `backend/app/main.py`
- `backend/app/services/improvement/improvement_digest.py` — `improvement_requests` topic hooks (`filter_relevant`, `render_section`, `subject`)
- `backend/app/models/notifications/pending_notification.py` — `PendingNotification` outbox table (no API schemas)
- `backend/app/services/notifications/notification_setting_service.py` — `NotificationSettingService` (preference CRUD)
- `backend/app/api/routes/notification_settings.py` — REST endpoints; registered in `backend/app/api/main.py`
- `backend/app/services/events/activity_service.py` — `_notify_session_error()` choke point wired into `create_error_activity()` and `handle_session_state_updated()`

### Email templates

- `backend/app/email-templates/src/session_error.mjml` — MJML source
- `backend/app/email-templates/build/session_error.html` — compiled HTML read at runtime
- `backend/app/email-templates/src/notification_digest.mjml` / `build/notification_digest.html` — the one shared digest template (all topics)
- `backend/app/email-templates/build/model_deprecated.html` — compiled HTML for model-deprecated notifications (no MJML source committed; edit the HTML directly or add MJML source and recompile)

The runtime reads only the built HTML. To modify a template from MJML source, from the repo root:

```bash
make email-template T=session_error     # runs `npm ci` then `npx --no-install mjml src/T.mjml -o build/T.html`
```

Commit the resulting `build/*.html`.

### mjml version pin

This is the **one canonical statement** of the mjml rule; other docs link here.

- The compiler is pinned in `backend/app/email-templates/package.json` (`"mjml": "5.4.1"`) with a committed `package-lock.json`. Always rebuild through `make email-template`, never an unpinned `npx mjml` and not the VS Code extension (it bundles its own mjml version).
- The four notification templates (`session_error`, `environment_critical`, `model_deprecated`, `plugin_sync_failed`) reproduce byte-identical on mjml 5.2.0–5.4.1, so rebuilding them gives a reviewable diff.
- The five legacy templates (`confirm_email`, `invite`, `new_account`, `reset_password`, `test_email`) were hand-edited and match no mjml version. Rebuilding any of them rewrites the whole file (about 180 diff lines) under any version. Either hand-edit the build HTML, or land the reformat as its own commit before the real change. History: [Desktop One-Click Onboarding](../desktop_onboarding/desktop_onboarding_tech.md#mjml-build-trap).

### Frontend

- `frontend/src/components/UserSettings/NotificationSettings.tsx` — Settings card component
- `frontend/src/routes/_layout/settings.tsx` — My profile tab; renders `<NotificationSettings />`

### Migrations

- `6e43bbbec5cc` (`backend/app/alembic/versions/6e43bbbec5cc_add_user_notification_setting_table.py`) — creates `user_notification_setting` table (down_revision: `aa44agentapi04`)
- `b7d4e2a91c3f` (`backend/app/alembic/versions/b7d4e2a91c3f_add_pending_notification_table.py`) — creates `pending_notification` (down_revision: `32f96c9f24b7`)

---

## Database Schema

**Table**: `user_notification_setting`

| Field | Type | Constraints | Notes |
|-------|------|-------------|-------|
| `id` | UUID | PK, `default_factory=uuid4` | |
| `user_id` | UUID | FK → `user.id`, `ON DELETE CASCADE`, indexed | Session owner |
| `notification_type` | varchar(64) | NOT NULL | Catalog key, e.g. `"session_error"` |
| `email_enabled` | boolean | NOT NULL, default `True` | Whether email is on for this type |
| `created_at` | datetime | UTC now | |
| `updated_at` | datetime | UTC now, bumped on upsert | |

Constraints:
- `UniqueConstraint("user_id", "notification_type", name="uq_user_notification_setting_user_type")` — one row per (user, type) pair; upsert target
- `Index("ix_user_notification_setting_user_id", "user_id")` — list-by-user queries

**Design note:** `notification_type` is stored as a plain string (not a DB enum) so adding new catalog types requires no schema change and no migration. Validation against `NotificationType` happens at the service layer.

**Rows are created lazily** — only when a user changes a preference away from the catalog default. A missing row resolves to `NOTIFICATION_CATALOG[type].default_email_enabled`. No backfill migration needed for new types.

**Table**: `pending_notification` (digest outbox; model `PendingNotification`)

| Field | Type | Constraints | Notes |
|-------|------|-------------|-------|
| `id` | UUID | PK | |
| `user_id` | UUID | FK → `user.id`, `ON DELETE CASCADE` | The recipient |
| `notification_type` | varchar(64) | NOT NULL | Catalog key as a plain string, so a type removed by a rollback is dropped `unknown_type` rather than failing to load |
| `subject_id` | UUID | nullable, no FK | The topic's subject (improvement request id); the topic's relevance filter handles a vanished subject |
| `payload` | JSON | NOT NULL, default `{}` | Small topic-owned routing data (`target_agent_id`, `kind`); never user content |
| `created_at` | timestamptz | NOT NULL | Drives "due" |
| `attempts` | int | NOT NULL, default 0 | Incremented before each send attempt |
| `sent_at` | timestamptz | nullable | Set only after SMTP accepted the digest |
| `dropped_at` / `drop_reason` | timestamptz / varchar(32) | nullable | Set when a check fails |

Constraints: `uq_pending_notification_subject` on (`user_id`, `notification_type`, `subject_id`) makes enqueue idempotent (NULL subject ids never collide); partial index `ix_pending_notification_open` on (`user_id`, `created_at`) `WHERE sent_at IS NULL AND dropped_at IS NULL` serves the due-user and open-row queries. An open row has neither `sent_at` nor `dropped_at`.

---

## Notification Catalog

`backend/app/services/notifications/notification_catalog.py`

### `NotificationType(str, Enum)`

```python
class NotificationType(str, Enum):
    SESSION_ERROR = "session_error"
    MODEL_DEPRECATED = "model_deprecated"
    PLUGIN_SYNC_FAILED = "plugin_sync_failed"
    ENVIRONMENT_CRITICAL = "environment_critical"
    IMPROVEMENT_REQUESTS = "improvement_requests"
```

### `NotificationTypeMeta` (frozen dataclass)

| Field | Type | Purpose |
|-------|------|---------|
| `label` | str | User-facing name in Settings UI |
| `description` | str | Muted description in Settings UI |
| `default_email_enabled` | bool | Catalog default when no preference row exists |
| `delivery` | `DeliveryMode` | `IMMEDIATE` (default, sent by `notify()`) or `DIGEST` (queued by `enqueue()`) |
| `email_template` | `str \| None` | IMMEDIATE only. Filename under `email-templates/build/` |
| `subject` | `Callable[[dict], str] \| None` | IMMEDIATE only. Builds the email subject from the render context |
| `dedup_scope` | `str \| None` | IMMEDIATE only. Context key used for per-event dedup (e.g. `"session_id"`) |
| `digest` | `DigestTopic \| None` | DIGEST only. The topic's sweep hooks |

`__post_init__` raises `ValueError` at import when an IMMEDIATE entry lacks `email_template`/`subject` or a DIGEST entry lacks `digest`.

### Digest types (`notification_catalog_types.py`)

- `DeliveryMode(str, Enum)`: `IMMEDIATE`, `DIGEST`.
- `DigestItem(primary, secondary=None, body=None)`, `DigestGroup(heading, link=None, link_label=None, items)`, `DigestSection(title, summary, item_count, groups)` — plain text; the template escapes it.
- `DigestTopic(section_order, filter_relevant, render_section, subject)`: `filter_relevant(db, rows) -> rows` keeps what is still worth sending (the rest drop `not_relevant`); `render_section(db, rows) -> DigestSection`; `subject(n) -> str` is used when the topic is the only section. Hooks get the sweep's session, **must not commit**, and receive detached row copies.

### `IMPROVEMENT_REQUESTS` catalog entry

`label` "Improvement requests", `default_email_enabled=True`, `delivery=DIGEST`, `digest=DigestTopic(section_order=10, ...)` bound to `improvement_digest`. `filter_relevant` keeps a row only when the `AgentImprovementRequest` exists, is `status == "new"`, `owner_user_id == row.user_id` and `requester_user_id != owner_user_id`. `render_section` groups by target agent (sorted by name), items by `created_at`; requester shown by `display_name_for_user(...)` or "Someone"; only `comment` and `context["api_request"]["title"]` are read (never snapshot, prompts, memory). Limits: title 120 chars, comment excerpt 280 chars. The catalog imports `improvement_digest` at module level, so topic modules may import only `app.models.*`, `app.core.config` and `notification_catalog_types`; service code goes inside function bodies.

### `SESSION_ERROR` catalog entry

| Field | Value |
|-------|-------|
| `label` | `"Session errors"` |
| `description` | `"Email me when one of my agent sessions ends with an error."` |
| `default_email_enabled` | `True` |
| `email_template` | `"session_error.html"` |
| `subject` | `lambda ctx: f"{settings.PROJECT_NAME} — Session error on agent {ctx.get('agent_name', 'your agent')}"` |
| `dedup_scope` | `"session_id"` |

### `MODEL_DEPRECATED` catalog entry

| Field | Value |
|-------|-------|
| `label` | `"Deprecated AI models"` |
| `description` | `"Email me when one of my agent environments is configured to use an AI model that is deprecated or no longer available."` |
| `default_email_enabled` | `True` |
| `email_template` | `"model_deprecated.html"` |
| `subject` | `lambda ctx: f"{settings.PROJECT_NAME} — Update the AI model for {ctx.get('instance_name', 'your environment')}"` |
| `dedup_scope` | `"environment_id"` |

Dispatched from `model_discovery_service.dispatch_model_deprecation_notifications()` (called by
the discovery cron after each `refresh_all_credentials` run) when an environment **newly**
transitions into a warning state. Context keys: `project_name`, `agent_name`, `instance_name`,
`environment_id`, `detail` (per-mode model + CTA), `link`.

Email template: `backend/app/email-templates/build/model_deprecated.html`.

### How to add a new notification type

1. Add an enum value to `NotificationType` (e.g. `TASK_FAILED = "task_failed"`).
2. Add a matching `NOTIFICATION_CATALOG` entry with the appropriate metadata.
3. Build and commit an email template under `email-templates/build/`.
4. No service, route, or migration change is needed — the Settings API and dispatch service read from the catalog.

### How to add a digest topic

1. Add an enum value to `NotificationType`.
2. Write a topic module (like `improvement/improvement_digest.py`) with `filter_relevant`, `render_section` returning a `DigestSection` of plain text, and `subject(n)`. Import only models, config and `notification_catalog_types` at module level.
3. Add a `NOTIFICATION_CATALOG` entry with `delivery=DeliveryMode.DIGEST` and `digest=DigestTopic(section_order=..., ...)`. No template: every topic renders into `notification_digest.html`.
4. At the event site, after the caller's own work is committed, call `SystemNotificationService.enqueue(db, user_id=..., notification_type=..., subject_id=..., payload=...)`. Apply any "who should be told" rule there (enqueue checks no preferences).
5. No migration: `notification_type` is a plain string.

---

## API Endpoints

**Router**: `backend/app/api/routes/notification_settings.py`
**Prefix**: `/notification-settings`
**Tag**: `notification-settings`
**Auth**: `CurrentUser` required on all endpoints; user can only read/write their own preferences

| Method | Path | Body | Response | Purpose |
|--------|------|------|----------|---------|
| `GET` | `/notification-settings/` | — | `NotificationSettingsPublic` | Catalog merged with user's effective state (one item per catalog type) |
| `PUT` | `/notification-settings/{notification_type}` | `UserNotificationSettingUpdate` (`{ email_enabled: bool }`) | `NotificationSettingItem` | Upsert one preference; returns HTTP 404 for unknown `notification_type` |

---

## Service Layer

### `SystemNotificationService` (`notification_service.py`)

All methods are static.

**`notify(db_session, *, user_id, notification_type, context) -> None`**

The single entry point for all system notifications. Guards are evaluated in order; any failing guard causes a silent return:

1. Catalog lookup — unknown type logs a warning and returns.
2. `settings.emails_enabled` — if `False`, calls `_log_disabled_once()` and returns.
3. User lookup — returns if user is missing, inactive, or has no email address.
4. Preference check — calls `NotificationSettingService.is_email_enabled()`; returns if disabled.
5. Throttle check — calls `_should_send()`; returns if suppressed.
6. Context is sanitized (`_sanitize_context()` truncates `error_text` to 500 chars).
7. Subject and HTML rendered from catalog meta.
8. `create_task_with_error_logging(_async_send(recipient, email_data))` schedules the blocking SMTP send off the event loop.
9. `_mark_sent()` records the dispatch in the throttle state.

The entire body is wrapped in `try/except`; any unhandled exception is logged and swallowed.

**`_async_send(recipient, email_data) -> None`**

Runs `send_email()` in a worker thread via `anyio.to_thread.run_sync()`. SMTP failures are caught and logged.

**`_sanitize_context(context) -> dict`**

Returns a copy of context with `error_text` truncated to 500 characters (`_MAX_ERROR_TEXT_CHARS = 500`).

**`_should_send(notification_type, context, user_id) -> bool`**

Throttle check only (does not mutate state):
- Dedup: if `meta.dedup_scope` is set, looks up `(notification_type.value, str(context[dedup_scope]))` in `_dedup_seen`. Returns `False` if last-sent timestamp is within `DEDUP_TTL_SECONDS`.
- Rate cap: looks up `user_id` in `_user_window`. Returns `False` if the deque length is `>= MAX_PER_WINDOW` after pruning.

**`_mark_sent(notification_type, context, user_id) -> None`**

Records a dispatched notification: updates `_dedup_seen` and appends to `_user_window[user_id]`.

**`_prune_locked(now) -> None`**

Removes expired dedup entries and empties per-user windows. Called under `_throttle_lock` before every check and mark.

**`log_emails_disabled_once() -> None`**

Public (the digest sweep calls it too; formerly `_log_disabled_once`). Logs the emails-disabled WARNING at most once per process lifetime using a module-level `_disabled_warned` flag.

**`enqueue(db_session, *, user_id, notification_type, subject_id, payload=None) -> None`**

Thin delegate to `NotificationDigestService.enqueue`. `notify()` returns with a warning for digest-mode types; `enqueue` does the same for immediate-mode types.

### Throttle constants and state

| Constant | Value | Meaning |
|----------|-------|---------|
| `DEDUP_TTL_SECONDS` | 1800 (30 min) | Suppresses repeat sends for the same (type, dedup-value) |
| `RATE_WINDOW_SECONDS` | 900 (15 min) | Rolling window for the per-user cap |
| `MAX_PER_WINDOW` | 5 | Maximum notifications per user per window |

State is process-local and reset on restart. Thread safety is provided by `_throttle_lock` (a `threading.Lock`).

### `NotificationSettingService` (`notification_setting_service.py`)

All methods are static.

**`is_email_enabled(db_session, user_id, notification_type) -> bool`**

Returns the stored row's `email_enabled` value, or `NOTIFICATION_CATALOG[notification_type].default_email_enabled` when no row exists.

**`list_for_user(db_session, user_id) -> list[NotificationSettingItem]`**

Fetches all rows for the user, then iterates the catalog and merges with stored overrides. Returns one `NotificationSettingItem` per catalog type.

**`set_email_enabled(db_session, user_id, notification_type, enabled) -> NotificationSettingItem`**

Upserts the preference row (`updated_at` is bumped on update) and returns the merged item. The notification_type is validated against `NotificationType` at the route layer before reaching this method.

### `NotificationDigestService` (`notification_digest_service.py`)

**`enqueue(db, *, user_id, notification_type, subject_id, payload)`** — refuses unknown/non-digest types, inserts a `PendingNotification` and commits. `IntegrityError` on `uq_pending_notification_subject` is logged and absorbed; any failure rolls back and is logged. Never raises. The caller's own work must already be committed.

**`run_sweep(db, *, now=None) -> DigestSweepResult`** — synchronous, runs on the scheduler thread (SMTP called directly). A naive `now` is treated as UTC.

1. Due users: open rows grouped by user, `HAVING min(created_at) <= now - MIN_AGE`, oldest first, `LIMIT NOTIFICATION_DIGEST_USER_BATCH_LIMIT`.
2. Per user (own try/except; on error rollback, log, continue): load every open row (not only aged ones); drop rows with `attempts >= MAX_ATTEMPTS` (`max_attempts`); then the recipient checks, each dropping all remaining rows: `settings.emails_enabled` (`emails_disabled`), user exists/active/has email (`user_inactive`), `EmailConfirmationService.is_outbound_email_allowed` (`email_unconfirmed`); group by type: unknown or non-digest type (`unknown_type`), preference off via `NotificationSettingService.is_email_enabled` (`preference_off`), then the topic's `filter_relevant` (`not_relevant`).
3. Detached copies of the kept rows are taken, drops are committed, then `attempts` is incremented with one set-based `UPDATE ... WHERE id IN` and committed **before** rendering, so a crash still counts toward `MAX_ATTEMPTS`.
4. Sections render in `section_order`; a section with `item_count == 0` is skipped, and if none remain the rows are dropped `not_relevant`. A render failure rolls back, counts the rows in `rows_failed` and leaves them open.
5. `send_email` returns the `emails` SMTP response; an exception or `response.success is not True` counts `rows_failed` and leaves the rows open (SMTP failures do not raise). Otherwise the rows get `sent_at = now`.
6. Purge: delete rows whose `sent_at` or `dropped_at` is older than `NOTIFICATION_DIGEST_RETENTION_DAYS`.

`DigestSweepResult`: `users_emailed`, `rows_sent`, `rows_dropped` (by reason), `rows_failed`, `rows_purged`. Drop reasons: `emails_disabled`, `user_inactive`, `email_unconfirmed`, `preference_off`, `unknown_type`, `not_relevant`, `max_attempts`.

Invariants: `sent_at` only after SMTP accepted; at-least-once delivery; the in-memory throttle is not used; preferences are read only here; hooks must not commit.

### Digest scheduler (`notification_digest_scheduler.py`)

`start_scheduler()` / `shutdown_scheduler()` (wired in `main.py` lifespan) add one APScheduler interval job `notification_digest` (`max_instances=1`, `coalesce=True`) unless `NOTIFICATION_DIGEST_ENABLED` is false. `run_notification_digest()` opens `leader_session(NOTIFICATION_DIGEST_LOCK_KEY)` (Postgres advisory lock from `app.core.db`); a worker that does not win the lock skips the tick.

### Digest settings (`backend/app/core/config.py`)

| Setting | Default | Meaning |
|---------|---------|---------|
| `NOTIFICATION_DIGEST_ENABLED` | `True` | Start the sweep scheduler |
| `NOTIFICATION_DIGEST_INTERVAL_MINUTES` | 10 | Sweep period |
| `NOTIFICATION_DIGEST_MIN_AGE_MINUTES` | 10 | A user is due once their oldest open row is this old |
| `NOTIFICATION_DIGEST_MAX_ATTEMPTS` | 5 | Attempts before a row is dropped `max_attempts` |
| `NOTIFICATION_DIGEST_RETENTION_DAYS` | 7 | Sent/dropped rows older than this are purged |
| `NOTIFICATION_DIGEST_USER_BATCH_LIMIT` | 200 | Max users emailed per sweep |

### `send_email` (`backend/app/utils.py`)

Now returns the `emails` SMTP response (it used to return `None`). SMTP failures still do not raise; check `response.success`. Other callers ignore the return value.

---

## Session-Error Wiring

### Choke point: `ActivityService._notify_session_error()`

`backend/app/services/events/activity_service.py`

```python
async def _notify_session_error(
    db_session: DBSession,
    chat_session: Session,
    agent_id: UUID | None,
    user_id: UUID,
    error_text: str | None,
) -> None
```

Builds the render context and calls `SystemNotificationService.notify()`. The entire body is wrapped in `try/except` so a notification failure never affects the calling code.

**Context built here:**

| Key | Source |
|-----|--------|
| `project_name` | `settings.PROJECT_NAME` |
| `agent_name` | `Agent.name` (falls back to `"your agent"` if agent missing) |
| `session_title` | `chat_session.title` (falls back to `"Untitled session"`) |
| `session_id` | `str(chat_session.id)` |
| `error_text` | `error_text` parameter (falls back to `"Session encountered an error"`) |
| `link` | `f"{settings.FRONTEND_HOST}/sessions/{chat_session.id}"` |

### Call site 1 — stream error path

`ActivityService.create_error_activity()` (~line 615):
- Called when `STREAM_ERROR` fires while the user was disconnected.
- Creates `error_occurred` activity, emits `ACTIVITY_CREATED` WebSocket event, then calls `_notify_session_error(error_text=error_message)`.

### Call site 2 — agent-declared error path

`ActivityService.handle_session_state_updated()` (~line 1118):
- Called when `SESSION_STATE_UPDATED` fires with `state="error"`.
- Creates `error_occurred` activity, emits `ACTIVITY_CREATED`, then calls `_notify_session_error(error_text=summary)` where `summary` is the agent-provided error description.

---

## Email Template

**Source (MJML):** `backend/app/email-templates/src/session_error.mjml`
**Runtime file (HTML):** `backend/app/email-templates/build/session_error.html`

`render_email_template()` in `backend/app/utils.py` reads from `email-templates/build/` and renders the HTML with Jinja2. The template receives the context dict built by `_notify_session_error()`.

**Jinja2 placeholders used:**

| Placeholder | Content |
|-------------|---------|
| `{{ project_name }}` | Platform name |
| `{{ agent_name }}` | Agent name |
| `{{ session_title }}` | Session title |
| `{{ error_text }}` | Truncated error message (≤500 chars) |
| `{{ link }}` | Deep link to the session page |

### Digest template: `notification_digest`

`email-templates/src/notification_digest.mjml` → `build/notification_digest.html`. Context: `project_name`, `sections` (`DigestSection` objects), `settings_link` (`{FRONTEND_HOST}/settings`). Section/group/item loops sit inside a single `<mj-text>` as plain HTML. **`render_email_template` uses `jinja2.Template` without autoescape**, and titles and comments are written by other users, so every interpolated value in this template must carry `|e`.

---

## Platform Email Sender

System notifications reuse the shared SMTP sender. No separate mail server table is involved.

**`backend/app/core/config.py` — relevant settings:**

| Setting | Default | Purpose |
|---------|---------|---------|
| `SMTP_HOST` | `None` | SMTP server hostname |
| `SMTP_PORT` | `587` | SMTP server port |
| `SMTP_TLS` | `True` | Enable STARTTLS |
| `SMTP_SSL` | `False` | Enable SSL/TLS wrapping |
| `SMTP_USER` | `None` | SMTP authentication username |
| `SMTP_PASSWORD` | `None` | SMTP authentication password |
| `EMAILS_FROM_EMAIL` | `None` | Sender email address |
| `EMAILS_FROM_NAME` | `None` (falls back to `PROJECT_NAME`) | Sender display name |

**`emails_enabled` computed property** (`config.py` line 121):

```python
@property
def emails_enabled(self) -> bool:
    return bool(self.SMTP_HOST and self.EMAILS_FROM_EMAIL)
```

Email sending (password reset, system notifications, new-user emails) is disabled globally when either `SMTP_HOST` or `EMAILS_FROM_EMAIL` is unset.

**`send_email()` / `render_email_template()` — `backend/app/utils.py`:**

- `render_email_template(template_name, context)` — reads `email-templates/build/{template_name}` and renders with Jinja2.
- `send_email(email_to, subject, html_content)` — sends via the `emails` library using the settings above; asserts `emails_enabled` before sending.

---

## Frontend Component

### `NotificationSettings.tsx`

`frontend/src/components/UserSettings/NotificationSettings.tsx`

A shadcn `Card` titled "Notifications". Renders one `Switch` per catalog item returned by `GET /notification-settings/`. The list is data-driven: future notification types appear automatically after client regeneration.

**React Query key:** `["notification-settings"]`
**Query:** `NotificationSettingsService.readNotificationSettings()`
**Mutation:** `NotificationSettingsService.updateNotificationSetting({ notificationType, requestBody: { email_enabled } })`

On mutation success: invalidates `["notification-settings"]` and shows a success toast. On error: invalidates to revert the optimistic change and shows an error toast. The mutating row's `Switch` is disabled while its mutation is in flight (per-row `pending` state using `updateMutation.variables?.notificationType`).

Accessibility: each `Switch` has `id={switchId}` matching its `Label htmlFor`, and `aria-describedby` pointing to the description paragraph.

**Tab registration:** `frontend/src/routes/_layout/settings.tsx` — My profile tab, in a two-column grid alongside `UserInformation` (`<NotificationSettings />` renders a bare `Card`; `UserInformation` also renders a bare `Card` so the two sit at equal half-width).

**Client regeneration note:** after backend changes run `source ./backend/.venv/bin/activate && make gen-client` to land `NotificationSettingsService` and the new types in `frontend/src/client/`.

---

## Models

### `UserNotificationSetting` (table model)

```python
class UserNotificationSetting(SQLModel, table=True):
    __tablename__ = "user_notification_setting"
    id: uuid.UUID
    user_id: uuid.UUID          # FK → user.id, CASCADE
    notification_type: str      # max 64 chars
    email_enabled: bool
    created_at: datetime
    updated_at: datetime
```

### `UserNotificationSettingUpdate` (request body)

```python
class UserNotificationSettingUpdate(SQLModel):
    email_enabled: bool
```

### `NotificationSettingItem` (per-type state)

```python
class NotificationSettingItem(SQLModel):
    notification_type: str
    label: str
    description: str
    email_enabled: bool
```

### `NotificationSettingsPublic` (GET response)

```python
class NotificationSettingsPublic(SQLModel):
    data: list[NotificationSettingItem]
```

---

## Migration

**ID:** `6e43bbbec5cc`
**File:** `backend/app/alembic/versions/6e43bbbec5cc_add_user_notification_setting_table.py`
**down_revision:** `aa44agentapi04`

Upgrade creates `user_notification_setting` with all columns, the unique constraint `uq_user_notification_setting_user_type`, and the index `ix_user_notification_setting_user_id`. Downgrade drops the index then the table. No data backfill — absent rows resolve to catalog defaults.
