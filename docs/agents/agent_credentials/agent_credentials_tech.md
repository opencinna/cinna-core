# Agent Credentials - Technical Details

## File Locations

### Backend - Models
- `backend/app/models/credentials/credential.py` - Credential model with encrypted_data, credential types enum, agent link model
- `backend/app/models/credentials/link_models.py` - AgentCredentialLink many-to-many junction table

### Backend - Services
- `backend/app/services/credentials/credentials_service.py` - Core credential preparation, syncing, redaction, whitelisting
- `backend/app/services/credentials/oauth_credentials_service.py` - OAuth token refresh and flow management
- `backend/app/services/environments/environment_lifecycle.py` - Credential sync during environment lifecycle events

### Backend - Routes
- `backend/app/api/routes/credentials.py` - Credential CRUD with auto-sync triggers
- `backend/app/api/routes/oauth_credentials.py` - OAuth flow endpoints (authorize, callback, metadata, refresh)
- `backend/app/api/routes/agents.py` - Agent credential link/unlink with auto-sync

### Agent Environment (Inside Container)
- `backend/app/env-templates/app_core_base/core/server/agent_env_service.py` - Writes credential files to workspace
- `backend/app/env-templates/app_core_base/core/server/routes.py` - POST /config/credentials endpoint
- `backend/app/env-templates/app_core_base/core/server/prompt_generator.py` - Loads credentials README for prompt

### Frontend
- `frontend/src/components/UserSettings/UserDetailsSettings.tsx` — "User's Details" card in Settings → My profile. Card body always shows the normalized `details_parsed` map as read-only `KEY="value"` lines (`<pre>`, or "No details set yet."). A header **Edit** button (with `Pencil` icon) seeds `details_raw` and opens a `Dialog` containing a `<Textarea>` + Cancel/Save; Save calls `PATCH /users/me/details`; 422 errors render inline in the modal (editor stays open); non-422 errors show a toast. The card never normalizes locally — the server-returned `details_parsed` is the display source of truth.
- `frontend/src/components/UserSettings/UserPreferences.tsx` — "Communication & Locale" card in Settings → My profile. Compact label-left / control-right rows for `conversation_style` (plain `Select`), `language`, `locale`, and `timezone` (searchable dropdowns via `SearchableSelect`). No Save button: each control auto-saves on change by firing a per-field `PATCH /users/me` (skips the call when the value is unchanged from `currentUser`). The Language row carries a `(?)` tooltip noting the agent replies in the language you wrote in and this setting is only a fallback.
- `frontend/src/components/Common/SearchableSelect.tsx` — reusable single-select with an in-popover client-side search box (Popover + filter `Input` + filtered list, case-insensitive label match). Used for long static lists (languages, locales, timezones); a leading empty-value "Not set" option clears the preference.
- `frontend/src/components/UserSettings/UserInformation.tsx` — "User Information" card; the **Edit** button (with `Pencil` icon) moved to the card header and opens the profile-edit `Dialog` (controlled `open` state; Cancel/Save right-aligned in the dialog).
- `frontend/src/routes/_layout/settings.tsx` — My profile tab card order: `UserInformation`, `UserDetailsSettings`, `UserPreferences`, `NotificationSettings`.
- `frontend/src/components/Agents/AgentCredentialsTab.tsx` - Link/unlink credentials to agents; now also surfaces incomplete credential state: a top-of-card amber `Alert` when one or more linked credentials have `is_placeholder=true` or `status === "incomplete"`, and a per-row "Setup needed" badge next to the credential name. The credential name is a link to `/credential/$credentialId` (the standard edit page) — clicking it is the fix entry point. The "Add Credential" modal uses a searchable, credential-type-grouped badge picker (icon + name per badge) backed by `CREDENTIAL_TYPE_GROUPS` and `getCredentialTypeMeta` from `frontend/src/components/Credentials/credentialTypes.ts`
- `frontend/src/components/Credentials/` - Full credential management UI (create, edit, delete, share)
- `frontend/src/components/Credentials/CredentialForms/ApiTokenCredentialForm.tsx` - API token form (see [API Token Credentials tech](api_token_credentials_tech.md))
- `frontend/src/components/Credentials/CredentialForms/OAuthCredentialForm.tsx` - OAuth flow handler
- `frontend/src/components/Credentials/CredentialFields/OAuthCredentialFields.tsx` - Unified OAuth UI for all 8 OAuth types (grant button, metadata display)
- `frontend/src/routes/credentials/oauth/callback.tsx` - OAuth callback handler route (desktop branch hands back via `cinna://oauth-done`, see [Desktop Credentials](../../application/desktop_credentials/desktop_credentials_tech.md))

### Tests
- `backend/tests/api/credentials/test_credentials.py` - Credential CRUD tests
- `backend/tests/utils/credential.py` - Test utilities for credential creation

### Migrations
- `backend/app/alembic/versions/dff3725fe567_*.py` - Initial credentials table with encryption
- `backend/app/alembic/versions/8deb1f26c518_*.py` - Agent-credential many-to-many link
- `backend/app/alembic/versions/774f47bf7fdd_*.py` - API token credential type
- `backend/app/alembic/versions/a52c4af4a9e5_*.py` - Additional OAuth credential types
- `backend/app/alembic/versions/e1f2g3h4i5j6_*.py` - Email SMTP credential type

## Database Schema

### Credential Table
- `id` (UUID, PK) - Unique credential identifier
- `name` (str) - User-defined credential name
- `credential_type` (enum) - Type of credential (email_imap, email_smtp, odoo, gmail_oauth, api_token, etc.)
- `encrypted_data` (str) - Fernet-encrypted JSON blob with credential fields
- `owner_id` (UUID, FK → User) - Credential owner
- `user_workspace_id` (UUID, FK → UserWorkspace, nullable) - Optional workspace assignment
- `allow_sharing` (bool) - Whether credential can be shared with other users
- `is_placeholder` (bool) - True for install-time placeholder credentials (PBU/PBT specs not yet filled in). Cleared to `False` by `CredentialsService.update_credential` when `check_credential_completeness` returns `"complete"`. Both `is_placeholder=True` and `status="incomplete"` trigger the "Setup needed" badge in `AgentCredentialsTab`

### User Table (additions for current_user context)
Two nullable columns added in migration `6e6af979678c_add_user_details_columns.py`:
- `details_raw` (`Text`, nullable) — verbatim env-file text as the user typed it; the editor re-opens exactly this
- `details_parsed` (`JSON`, nullable) — normalized `{UPPER_SNAKE: "value"}` map; source of truth for the `custom_details` block. `NULL` means no details (treated as `{}` by `build_current_user_block`).

Four locale/communication preference columns (migration adds these to `user`):
- `timezone` (`VARCHAR(64)`, nullable) — IANA timezone string, e.g. `Europe/Berlin`. `NULL` when unset.
- `language` (`VARCHAR(64)`, nullable) — preferred communication language. `NULL` when unset.
- `locale` (`VARCHAR(64)`, nullable) — BCP-47 formatting locale, e.g. `en-US`. `NULL` when unset.
- `conversation_style` (`VARCHAR(32)`, NOT NULL, `server_default='ai_default'`) — tone hint; existing rows backfill to `ai_default` via the server default. Validated at the route layer against `VALID_CONVERSATION_STYLES`.

### AgentCredentialLink Table
- `agent_id` (UUID, FK → Agent) - Linked agent
- `credential_id` (UUID, FK → Credential) - Linked credential
- Composite primary key on (agent_id, credential_id)

## API Endpoints

### Credential CRUD (triggers environment sync)
- `backend/app/api/routes/credentials.py`
  - `POST /api/v1/credentials/` - Create credential (encrypts data)
  - `PUT /api/v1/credentials/{id}` - Update credential (triggers sync to all linked running environments)
  - `DELETE /api/v1/credentials/{id}` - Delete credential (triggers sync to remove from environments)

### Agent-Credential Linking (triggers environment sync)
- `backend/app/api/routes/agents.py`
  - `GET /api/v1/agents/{id}/credentials` - List all credentials linked to an agent. Decrypts each credential and returns `is_placeholder` (bool) + `status` (`"complete"` / `"incomplete"`, derived from `CredentialsService.check_credential_completeness`) alongside the standard credential fields. Used by `AgentCredentialsTab` to drive the per-row "Setup needed" badge and the summary alert
  - `POST /api/v1/agents/{agent_id}/credentials/{credential_id}` - Link credential to agent. Attaching a `file` credential over the 10 MiB per-agent total is refused with 400 `detail={"code": "file_credentials_total_too_large", "message": ...}`; see [Secret File Credentials](file_credentials_tech.md)
  - `DELETE /api/v1/agents/{agent_id}/credentials/{credential_id}` - Unlink credential from agent

### User Details and Locale Endpoints
- `backend/app/api/routes/users.py`
  - `GET /api/v1/users/me/details` — Returns `UserDetailsPublic {details_raw, details_parsed}`. Owner-scoped (`CurrentUser`); no admin path.
  - `PATCH /api/v1/users/me/details` — Body: `UserDetailsUpdate {details_raw}`. Enforces 10 KB cap (422), parses/normalizes via `parse_user_details` (ValueError → 422 with line-referencing message), persists raw + parsed, then best-effort awaits `event_user_details_updated`. A sync failure must not 500 the save (try/except around the fan-out call). Returns `UserDetailsPublic`.
  - `PATCH /api/v1/users/me` (`update_user_me`) — In addition to existing profile fields, now also accepts `timezone`, `language`, `locale`, and `conversation_style` (from `UserUpdateMe`). `conversation_style` is validated against `VALID_CONVERSATION_STYLES` → HTTP 400 on mismatch; explicit `null` is also rejected (400) since the column is NOT NULL. When any of the four locale/style fields change, a best-effort `event_user_details_updated` fan-out re-syncs all owned agents' running environments (identical semantics to `/me/details`). Returns `UserPublic`.
  - `PATCH /api/v1/users/me/locale-defaults` — Body: `UserLocaleDefaults {timezone?, language?, locale?}`. NULL-only fill: writes a field **only when** the stored value is currently `NULL`, so an explicit user choice is never overwritten by a later browser session. Idempotent (returns HTTP 200 even when nothing was changed). `conversation_style` is deliberately absent from this endpoint — it is never browser-detected. Triggers `event_user_details_updated` only when at least one field was actually filled. Returns `UserPublic`.

### OAuth Flow Endpoints
- `backend/app/api/routes/oauth_credentials.py`
  - `POST /api/v1/credentials/{credential_id}/oauth/authorize` - Initiate OAuth flow, returns authorization URL
  - `POST /api/v1/credentials/oauth/callback` - Handle OAuth callback, exchange code for tokens
  - `GET /api/v1/credentials/{credential_id}/oauth/metadata` - Get OAuth metadata (email, scopes, expiration)
  - `POST /api/v1/credentials/{credential_id}/oauth/refresh` - Manually trigger token refresh (forced)

### Agent Environment Credential Route
- `backend/app/api/routes/agent_env_credentials.py`
  - `POST /api/v1/agent/credentials/{credential_id}/access-token` - Scoped env token; returns a valid Google OAuth access token, refreshing if needed. See [OAuth Credentials Tech](oauth_credentials_tech.md)

### Agent Environment Internal API
- `backend/app/env-templates/app_core_base/core/server/routes.py`
  - `POST /config/credentials` - Receives credential data from backend, writes to workspace

## Services & Key Methods

### CredentialsService (`backend/app/services/credentials/credentials_service.py`)
- `prepare_credentials_for_environment()` - Decrypts credentials, applies field whitelisting, appends the synthetic `current_user` block, returns JSON and README data. Single builder covering both the env-start sweep and live-sync paths.
- `get_agent_credentials_with_data()` - Decrypts each linked credential and emits `{id, name, type, notes, service_uri, is_placeholder, credential_data}`. `service_uri` and `is_placeholder` are **top-level and type-agnostic**, outside `credential_data`, so the whitelist and the README redaction (which act on `credential_data` only) cannot drop or mask them — see [Credentials Whitelist](credentials_whitelist.md). For `api_token` it additionally runs `_process_api_token_credential()` and keeps the older in-data `service_uri` copy. Sole caller is `prepare_credentials_for_environment()`
- `generate_credentials_readme()` - Creates redacted README with ID-based lookup examples. When it encounters a `type == "current_user"` entry it emits a `## Current User` prose section with the owner's name/email, a **Communication preferences** block documenting all four locale/style fields (`language`, `locale`, `timezone`, `conversation_style`) with per-field instructions for the agent, and an extended Python access snippet showing how to read `language`, `locale`, and `timezone` alongside identity fields. The `current_user` entry is never redacted and does not go through the `SENSITIVE_FIELDS` machinery.
- `redact_credential_data()` - Replaces sensitive field values with `***REDACTED***` (only for non-empty values)
- `_process_api_token_credential()` - Wraps `api_token_auth.derive`: converts API token input (scheme, template/username/query name, params, token) to a ready-to-use header or query pair plus `auth_scheme`, `params`, `secret_param_keys` (see [API Token Credentials tech](api_token_credentials_tech.md)). The non-secret `service_uri` slot id is added separately in `get_agent_credentials_with_data()` (it is a `Credential` column, not part of `credential_data`)
- `sync_credentials_to_agent_environments()` - Syncs credential files to all running environments of an agent
- `prepare_fresh_credentials_for_environment()` - Refresh step then `prepare_credentials_for_environment()`; used by env start and live sync
- `refresh_expiring_credentials_for_agent()` - Refreshes OAuth (via `OAuthRefreshService`) and `mcp_provider` `oauth_dcr` tokens linked to the agent that expire within `settings.OAUTH_REFRESH_THRESHOLD_SECONDS`; never emits events or syncs, never raises
- `check_credential_completeness(credential_type, credential_data)` - Returns `"complete"` or `"incomplete"` based on whether the per-type required fields are all non-empty in the decrypted `credential_data`. Used by `GET /agents/{id}/credentials` to populate the `status` field on each row
- `event_credential_updated()` - Event handler: syncs updated credential to all linked agents' running environments
- `event_credential_deleted()` - Event handler: syncs removal to all linked agents' running environments
- `event_credential_shared()` / `event_credential_unshared()` - Event handlers for credential link changes
- `AGENT_ENV_ALLOWED_FIELDS` - Dict mapping credential types to their whitelisted field names. `type="current_user"` has no entry here — it bypasses the allowlist entirely (it is a synthetic entry, not a `Credential` row).

### UserDetailsService (`backend/app/services/users/user_details_service.py`)

New service responsible for the `current_user` credentials.json block and the "User's Details" profile card.

- `parse_user_details(raw: str) -> dict[str, str]` — Pure parser. Reads env-file style text (`KEY = value` lines); ignores blank lines and `#` comments; splits on first `=` only; normalizes keys to `UPPER_SNAKE` (trim → uppercase → collapse non-alnum runs to `_` → strip leading/trailing `_`); strips one layer of surrounding quotes from values. Raises `ValueError` with a line-referencing message on any rule violation. Limits: raw text ≤ 10 KB, ≤ 100 keys, key ≤ 64 chars, value ≤ 1 KB. Duplicate normalized keys are an error (not last-wins). Empty input is valid and returns `{}`.
- `format_user_details(parsed: dict[str, str] | None) -> str` — Renders a normalized map as `KEY="value"` lines for the editor's display view. Values always double-quoted; inner `"` escaped as `\"`. Returns `""` when there are no details.
- `build_current_user_block(user: User) -> dict` — Builds the synthetic credentials.json list entry `{id, name, type, notes, credential_data}`. `credential_data` contains `username`, `full_name`, `email`, `email_confirmed`, `timezone`, `language`, `locale`, `conversation_style` from the `User` row, and `custom_details = user.details_parsed or {}`. The locale/style fields are always present: `timezone`/`language`/`locale` are `null` when unset; `conversation_style` is always a non-null string. Sentinel constants: `CURRENT_USER_ID = "current_user"`, `CURRENT_USER_TYPE = "current_user"`, `CURRENT_USER_NAME = "Current User"`.
- `event_user_details_updated(session, user_id)` — `async`; enumerates all `Agent` rows where `owner_id == user_id` and calls `CredentialsService.sync_credentials_to_agent_environments` per agent (which filters to running envs). Imports `CredentialsService` locally to avoid a circular import. Mirrors `event_credential_updated` but with a broader enumeration root.

### OAuthCredentialsService (`backend/app/services/credentials/oauth_credentials_service.py`)
- `initiate_oauth_flow()` - Generates state token (stored hashed in `credential_oauth_state`, single-use; see [OAuth Credentials Tech](oauth_credentials_tech.md)), builds Google authorization URL with type-specific scopes
- `handle_oauth_callback()` - Consumes state token (403 on signed-in account mismatch), exchanges code for tokens, stores encrypted in credential
- `refresh_oauth_token()` - Refreshes OAuth access token using stored refresh token
- `get_oauth_scopes_for_type()` - Maps credential type to required Google OAuth scopes
- `get_oauth_metadata()` - Extracts non-sensitive metadata (email, scopes, expiration) for display

### EnvironmentLifecycleManager (`backend/app/services/environments/environment_lifecycle.py`)
- `_sync_agent_data()` - Called after start/restart/rebuild, syncs prompts and credentials to container

### AgentEnvService (`backend/app/env-templates/app_core_base/core/server/agent_env_service.py`)
- `update_credentials()` - Writes `credentials.json` and `README.md` to workspace/credentials/. For `file` credentials it takes the sibling `secret_files` payload (`[{credential_id, filename, content_base64}]`): the files are written to `credentials/files/<id>/<filename>` first, `credentials.json` is replaced, and only then are stale files under `credentials/files/` swept. See [Secret File Credentials](file_credentials_tech.md)
- `get_credentials_readme()` - Loads README content for inclusion in agent prompt

### PromptGenerator (`backend/app/env-templates/app_core_base/core/server/prompt_generator.py`)
- `_load_credentials_readme()` - Reads credentials README from workspace
- `generate_building_mode_prompt()` - Includes credentials documentation in system prompt with security warnings

## Configuration

- `OAUTH_REFRESH_THRESHOLD_SECONDS` (default 1800) - OAuth refresh threshold; other `OAUTH_REFRESH_*` settings in [OAuth Credentials Tech](oauth_credentials_tech.md)
- Encryption uses Fernet symmetric encryption with PBKDF2-HMAC-SHA256 key derivation
- Encryption key derived from `SECRET_KEY` environment variable (`backend/app/core/security.py`)
- `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` - Shared with user OAuth login, used for credential OAuth flows
- OAuth state tokens stored in-memory with 10-minute expiration
- Google Cloud Console requires redirect URI for credential OAuth callback (separate from user auth callback)

## Security

### Encryption at Rest
- All credential data encrypted via `encrypt_field()` / `decrypt_field()` in `backend/app/core/security.py`
- Stored as single encrypted blob in `Credential.encrypted_data` field
- Decryption only happens when preparing data for environment sync

### Field Whitelisting
- `CredentialsService.AGENT_ENV_ALLOWED_FIELDS` defines per-type allowed fields
- Only whitelisted fields pass from backend to agent container
- OAuth `refresh_token` and `client_secret` excluded from all types
- Unknown credential types produce empty dict (fail-safe)

### Prompt Redaction
- Sensitive fields redacted with `***REDACTED***` in README (prompt-visible data)
- Redaction applies only to non-empty values; empty fields shown as-is
- README structure identical to credentials.json structure (minus sensitive values)

### Access Control
- Only credential owner (or users with share access) can manage credentials
- Agent-credential linking restricted to agents owned by the current user
- Environment sync only targets running environments owned by the agent's owner
