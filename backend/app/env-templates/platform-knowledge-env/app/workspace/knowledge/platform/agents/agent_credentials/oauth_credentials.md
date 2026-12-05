# OAuth Credentials

## Purpose

Users grant Google service credentials (Gmail, Google Drive, Google Calendar, Google Meet, Google Tasks), and credentials for any admin-registered OAuth provider (type `oauth2_app`, see [OAuth Applications](oauth_applications.md)), to agents through an OAuth flow. Everything below applies to both unless it says Google. Instead of manually copying access tokens, users click "Grant from Google", complete authorization, and tokens are automatically stored, encrypted, refreshed, and synced to agent environments.

## Supported OAuth Types & Scopes

| Type | Service | Access | Scopes |
|------|---------|--------|--------|
| `gmail_oauth` | Gmail | Full | `gmail.modify`, `gmail.send` |
| `gmail_oauth_readonly` | Gmail | Read-only | `gmail.readonly` |
| `gdrive_oauth` | Google Drive | Full | `drive` |
| `gdrive_oauth_readonly` | Google Drive | Read-only | `drive.readonly` |
| `gcalendar_oauth` | Google Calendar | Full | `calendar` |
| `gcalendar_oauth_readonly` | Google Calendar | Read-only | `calendar.readonly` |
| `gmeet_oauth` | Google Meet | Full | `meetings.space.created`, `meetings.space.settings`, `meetings.space.readonly` |
| `gmeet_oauth_readonly` | Google Meet | Read-only | `meetings.space.readonly`, `drive.meet.readonly` |
| `gtasks_oauth` | Google Tasks | Full | `tasks` |

The `oauth2_app` type is not Google: its endpoints, client, PKCE setting and default scopes come from the OAuth Application the credential points at (`credential.oauth_app_id`). Scopes are the application's default scope list (a token response `scope` wins when present).

All Google scopes are under the `https://www.googleapis.com/auth/` prefix. Every type also requests `userinfo.email`, `userinfo.profile` and `openid`. Read-only variants provide safer access for monitoring/analysis agents.

Google Meet: `gmeet_oauth` creates and manages meeting spaces (Meet REST API v2) and, through `meetings.space.readonly`, reads every space, conference record and participant the user can access; `gmeet_oauth_readonly` reads conference records, participants, recordings, transcripts and smart notes, and needs `drive.meet.readonly` (a Google *restricted* scope) to reach the files Meet stores in Drive: recordings download via Drive, while transcripts are Google Docs, so they are exported (e.g. as plain text) or read through the Meet transcript entries API. `gmeet_oauth` therefore covers the read-only type's Meet metadata, including meetings created elsewhere, but it does not carry `drive.meet.readonly`, so it cannot download recordings or transcripts: use `gmeet_oauth_readonly` for those artifacts. Space management (`spaces.create`, `spaces.patch`, ending conferences) is unchanged and stays limited to spaces created by this app. The environment README's Meet section for the full type now also shows listing conference records and participants. Meet types have no Calendar coupling: to invite attendees, create the event with a `gcalendar_oauth` credential.

### Google-side prerequisites for Meet

- Enable the **Google Meet REST API** in the Google Cloud project that owns the OAuth client.
- Add `meetings.space.created`, `meetings.space.settings`, `meetings.space.readonly` and `drive.meet.readonly` to the OAuth consent screen's scopes.
- Scope sensitivity: `drive.meet.readonly` is **restricted** (production apps need Google restricted-scope verification, possibly a security assessment); `meetings.space.created` and `meetings.space.readonly` are **sensitive**; `meetings.space.settings` is non-sensitive.
- Recordings, transcripts and smart notes are Workspace features, so they are likely unavailable for personal Gmail accounts (unconfirmed).
- Transcript entries are deleted 30 days after the meeting ends.
- Meetings with invitees go through `gcalendar_oauth`; the Meet types carry no Calendar coupling.

Google Tasks: `gtasks_oauth` reads and writes task lists and tasks (Google Tasks API) and behaves like `gcalendar_oauth` (same authorize/callback flow, same safe env fields: `access_token`, `token_type`, `expires_at`, `scope`, `granted_user_email`, `granted_user_name`). There is no read-only variant (product decision: only full access is offered). The environment README has a `Google Tasks OAuth Credential` section with list task lists, list tasks, insert and complete examples.

### Google-side prerequisites for Tasks

- Enable the **Google Tasks API** in the Google Cloud project that owns the OAuth client.
- Add `https://www.googleapis.com/auth/tasks` to the OAuth consent screen's scopes. It is a **sensitive** scope (not restricted), so production apps need Google sensitive-scope verification but no security assessment.

## User Flows

### Granting OAuth Credentials

1. User creates a new credential, selects an OAuth type (e.g., `gmail_oauth`)
2. Form shows name, notes fields, and a "Grant from Google" button (no manual token fields)
3. User clicks "Grant from Google"
4. Backend generates authorization URL with appropriate scopes + CSRF state token
5. User is redirected to Google authorization screen
6. User grants permissions on Google's consent page
7. Google redirects back with authorization code
8. Backend exchanges code for access + refresh tokens via Google API
9. Tokens + metadata (email, name, scopes, timestamps) stored encrypted in credential
10. User redirected to credential detail page showing OAuth metadata

For `oauth2_app` the first steps differ: the user picks an enabled OAuth Application (Add Credential picker "Applications" group, or the application select on the detail page while no access token is stored), and **Authorize** sends them to that provider's authorization endpoint with a PKCE S256 challenge when the application uses PKCE (the verifier is stored encrypted on the state row). At the callback the backend exchanges the code (client authentication per the application's `token_endpoint_auth_method`), fetches the provider's userinfo when configured, and stores tokens plus `identity`. A disabled application answers 409 `oauth_app_disabled` for authorize, callback, manual refresh and the agent token endpoint.

### Re-Authorization

1. User views an existing OAuth credential
2. UI shows metadata: granted email, scopes, token expiration
3. User clicks "Re-authorize with Google" to refresh permissions
4. Same OAuth flow as initial grant, updating existing credential record
5. Updated tokens auto-synced to all linked running agent environments

### Token Status Indicators

- **Active** - Token is valid and not expiring soon
- **Expiring soon** - Token has less than `OAUTH_REFRESH_THRESHOLD_SECONDS` left (see Token Refresh Lifecycle; 30 minutes by default); the platform refreshes it automatically
- **Expired** - Token has expired (refreshed on next sync/stream/sweep, or manually)
- **App disabled** (`oauth2_app` only, status `app_disabled`) - an administrator disabled the OAuth Application; nothing is lost, and re-enabling restores the credential at once
- **No grant yet** - for `oauth2_app` the UI shows this when `expires_at == null && granted_at == null`
- **Needs re-authorization** - Google rejected the refresh token (or none was stored); automatic refresh stops until the owner re-authorizes (metadata `needs_reauthorization: true`, last failure in `refresh_error`)

## OAuth Credential Data Structure

Fields stored in `Credential.encrypted_data`:

- `access_token` - Short-lived token for API calls (~1 hour lifetime)
- `refresh_token` - Long-lived token to obtain new access tokens (persists until revoked)
- `token_type` - Always "Bearer" for Google OAuth
- `expires_at` - Unix timestamp when access token expires
- `scope` - Space-separated list of granted OAuth scopes
- `granted_user_email` - Google account email (for user reference)
- `granted_user_name` - Google account display name (for user reference)
- `granted_at` - Unix timestamp when credential was initially granted
- `refresh_attempted_at`, `refresh_error`, `refresh_error_kind` (`reauth_required` | `provider_error`), `refresh_error_at` - refresh bookkeeping; written on failure, cleared on success and on re-authorization

### Fields Exposed to Agent Environment (via whitelisting)

Only these fields reach the agent container in `credentials.json`:
- `access_token`, `token_type`, `expires_at`, `scope`, `granted_user_email`, `granted_user_name`

Excluded fields (backend-only):
- `refresh_token` - Backend handles token refresh transparently
- `client_secret` - Never leaves the backend server
- `granted_at` - Not needed by agent scripts
- `refresh_*` bookkeeping fields - backend-only (the whitelist keeps them out of the container); the owner sees only `refresh_error` / `needs_reauthorization` via the metadata endpoint

### Editing a Credential

Saving a Google OAuth credential from the edit dialog keeps the whole stored grant (tokens and grant metadata); only fields the user can type change. The same holds for an MCP provider connected through OAuth: its tokens survive an edit, but switching it to another auth mode or pointing it at a new endpoint discards them and the user must authorize again.

### `oauth2_app` data

The stored blob has the same token fields plus `identity` (the provider's full userinfo object, `{}` without a userinfo endpoint), `granted_user_email` (`identity.email`, else `identity.preferred_username`) and `granted_user_name` (`identity.name`). It is wholly server-owned: an edit never drops tokens. The application link lives in the `oauth_app_id` column, not in the blob, and can be changed only while the credential holds no `access_token` (after the first grant a different posted application is ignored; create a new credential to switch providers). The metadata endpoint additionally returns `identity` and `oauth_app {id, name, enabled}`. The agent-visible fields are listed in [Credentials Whitelist](credentials_whitelist.md).

## OAuth Status Badge

OAuth credentials you own (Google types and `oauth2_app`, placeholders included) carry a state badge on the Name cell of the `/credentials` table and on the rows of the agent Credentials tab: "Not connected" (no grant yet), "Reconnect required" (refresh token rejected; both warning) and "App disabled" (the linked application is disabled; destructive). A connected credential shows no badge (the detail page shows a "Connected" dot). Hovering shows a one-sentence explanation. While a badge is shown, the generic incomplete flag, "Setup needed" and the "still need to be filled in" count are suppressed for that row. Rows shared with you have no status. A missing application or null `oauth_app_id` counts as enabled.

## Token Refresh Lifecycle

Google access tokens live ~1 hour. Every refresh goes through one backend primitive (`OAuthRefreshService.refresh_if_needed`), so triggers never race each other. A refresh is attempted only when the token has less than `OAUTH_REFRESH_THRESHOLD_SECONDS` left (default 1800, valid 600-2400), the same for every OAuth type; the same value caps an agent's `min_ttl` (`OAUTH_ON_DEMAND_MAX_MIN_TTL_SECONDS`). **New-token guard:** the credential stores `token_obtained_at` (unix seconds, written at the callback and at every refresh); a token obtained less than 300 s ago and not yet expired is never refreshed automatically (sync, stream, sweep, agent/desktop endpoints). Credentials stored before the field existed have no guard. An owner-forced refresh always runs. Reason: rotating providers such as Odoo revoke the previous access token, so refreshing again right after an issue killed the token just handed to the agent. Consequence: a 900 s token is refreshed by the first automatic check after it is 5 minutes old, in practice every sweep pass. The guard lives inside the refresh primitive, so every trigger and the re-check under the lock agree.

### Triggers

1. **On sync** - environment start and every credential push to running environments (`sync_credentials_to_agent_environments`) refresh expiring tokens first, then push.
2. **Per turn, every stream path** - refreshed in `SessionStreamProcessor` right after the stream starts, so UI chat, channel follow-up turns, A2A and MCP turns all get it. If anything was refreshed, the credentials are pushed to the running environment.
3. **Background sweep** - every 10 minutes (`OAUTH_REFRESH_SWEEP_INTERVAL_MINUTES`) the leader worker refreshes expiring tokens of credentials linked to agents with a running environment and pushes them, so idle environments do not hold an expired token. Also covers `mcp_provider` `oauth_dcr` credentials.
4. **On demand from the container** - a script calls `credentials.access_token(id)` (see below) and the platform refreshes if needed.
5. **Owner's manual refresh** - `POST /credentials/{id}/oauth/refresh` forces a refresh and bypasses the failure state below; its follow-up push does not refresh again.

With Google's 30-minute threshold and the 10-minute sweep, a token in a running environment stays valid for at least ~20 minutes.

### Concurrency

A refresh takes a per-credential in-process lock plus a Postgres advisory lock (non-blocking try-lock, re-read after acquiring), so concurrent triggers on one or many workers refresh once. If another worker holds the lock for ~5 s the caller proceeds with the current token. If the data changed while a refresh was in flight, the provider's response is still applied (providers such as Odoo revoke the grant on replay) when the stored `refresh_token` is unchanged, merged onto the current data; if the owner re-authorized (a different `refresh_token`), the stale response is discarded.

### Failure States

- **`reauth_required`** - no refresh token, or Google answered `invalid_grant` / `unauthorized_client`. Automatic attempts (sync, stream, sweep, container endpoint) stop until the owner re-authorizes or manually refreshes. Re-authorization (the OAuth callback rebuilds the stored data) clears the error.
- **`app_disabled`** (`oauth2_app`) - the application is disabled: automatic refresh returns `failed` without a network call and writes nothing to the stored tokens.
- **`provider_error`** - Google 5xx, timeout or network failure; for an `oauth2_app`, also `invalid_client` (400/401) from the token endpoint, recorded with the marker `refresh_error_code: "invalid_client"` (not matched on provider text). The agent and desktop access-token endpoints return it as 502 `provider_error` with `Retry-After` and the message "<label> rejected the OAuth application's client credentials (invalid_client). An administrator must check the OAuth application's client credentials." (the user's grant is fine, so no reauthorization); other provider errors say "...try again shortly." Retried after a 60 s cooldown (`OAUTH_REFRESH_COOLDOWN_SECONDS`).
- Failures never block streaming or syncing: the stale token is pushed as-is and the error is recorded on the credential.
- Known gap: `mcp_provider` `oauth_dcr` refresh has no failure cooldown; a failing one is retried on every sync, start and stream.

### Agent-Facing Access Token

Scripts that run longer than a token lifetime should call the SDK instead of reading `credentials.json` once:

```python
from core.cinna_api import credentials
token = credentials.access_token(credential_id, min_ttl=300)
```

It returns the synced token when it has more than `min_ttl` seconds left (no network; `BACKEND_URL` must reach the container, so the compose templates forward it, otherwise the call silently returns the synced token), otherwise asks the platform (`POST /api/v1/agent/credentials/{id}/access-token`, scoped environment token), which refreshes if needed. When `min_ttl` exceeds the life of a token issued in the last five minutes, the endpoint returns that token with its real `expires_at` and `refreshed: false` (200, no error). Only credentials linked to the calling agent and of an OAuth type (Google or `oauth2_app`) are served; a disabled application answers 409 `oauth_app_disabled`. Failures raise `CredentialRefreshError` with a `code` (`credential_not_linked`, `not_refreshable`, `reauthorization_required`, `provider_error`, `refresh_in_progress`, `oauth_not_configured`, `unauthorized`, `unavailable`); relay `str(exc)` to the user. If the platform is unreachable but the synced token is still valid, that token is returned; `unauthorized` (HTTP 401/403) means the environment should be restarted or rebuilt, and has no local fallback. The generated credentials README tells agents that tokens are checked before every turn, on env start and about every 10 minutes, and that an `AttributeError` on `credentials.access_token` means the environment needs a rebuild (use the HTTP fallback).

**Rebuild caveat:** the SDK lives in the per-environment copy of the core, so it exists only in environments created or rebuilt after this feature. Older environments can call the same endpoint with `curl` (documented in the generated credentials README); the backend-side refresh triggers work without a rebuild.

Technical details: [OAuth Credentials Tech](oauth_credentials_tech.md).

## Security

### CSRF Protection
- State tokens generated for each OAuth flow initiation
- Stored in the `credential_oauth_state` table with a 10-minute expiration, only as a SHA-256 hash
- Row carries credential id, user id and origin (`web` | `desktop` | `mobile`)
- Single-use: the callback deletes the row (committed) before talking to Google, so a failed
  exchange cannot be replayed; expired rows are purged when a new flow starts
- Callback validates state token ownership before saving tokens

### Authorization Rules
- Only credential owner can initiate OAuth flow
- Only credential owner can view OAuth metadata (email, scopes)
- OAuth callback validates state token ownership before saving

### Desktop-started authorization

Cinna Desktop starts a flow through its own endpoints (see
[Desktop Credential Delivery](../../application/desktop_credentials/desktop_credentials.md)); the
state carries a `desktop.` prefix and `origin="desktop"`, and the user finishes consent in a browser
that normally has no Cinna session, so the public callback cannot rely on a login.

- **Session binding.** If the callback request carries a valid Cinna session, it must be the state's
  user, else 403 with a generic message and the state is burned (a phishing link dies on first use).
  A sessionless browser is accepted.
- **Masked owner on the page.** The callback response includes `owner_email_masked`
  (`ev***@example.com`) and the page shows it. This mitigates consent phishing: an attacker starts a
  flow for their own credential and sends the link to a victim, hoping the victim's Google grant is
  stored in the attacker's credential. The victim sees an account that is not theirs and can stop.
- **503 vs 501.** Desktop endpoints answer 503 `oauth_not_configured` when Google OAuth is not
  configured; the web `authorize` endpoint answers 501.

### Mobile-started authorization

Cinna Mobile starts the same owner-only `POST /api/v1/credentials/{credential_id}/oauth/authorize`
with an optional body `{"return_scheme": "cinna-mobile"}` (or a hyphenated variant such as
`cinna-mobile-dev`). The scheme must fully match `cinna-mobile(-[a-z0-9]+)*`, at most 64 characters,
otherwise 422. With a valid scheme the row's origin is `mobile` and the state is
`mobile.<scheme>.<token>`; with no body the flow is the unchanged web flow. The response also
carries `expires_at` (epoch seconds).

- **Hand-back.** The callback page reads the scheme from the URL state (Google's `?error=` never
  reaches the backend) and, on success, opens `<scheme>://oauth-done?credential_id=<id>` once
  automatically, with a "Return to Cinna" button. On failure it does not navigate, shows the reason
  and the button targets `<scheme>://oauth-done?status=error`. A scheme that fails the pattern falls
  back to the plain web view. The link is only a nudge: the app re-reads setup-status.
- **Placeholder.** A successful callback (any origin) clears `is_placeholder` in the same commit as
  the tokens when the stored data is complete, so an install's setup banner clears once the install is ready.

### Token Exposure Control
- Refresh tokens never exposed in API responses or to frontend
- Access tokens only sent to agent environments (never to frontend)
- All tokens encrypted at rest using Fernet encryption
- Sensitive values redacted in agent prompt README

## Integration

- Builds on existing credential storage, encryption, and agent environment sync infrastructure
- Provider responses are size-capped (userinfo 16 KiB, token response 64 KiB) for application providers.
- Uses same Google OAuth configuration as user authentication (`GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`)
- No new environment variables needed - reuses existing Google Cloud Console OAuth app
- Google Cloud Console requires additional redirect URI for credential OAuth callback
- All 8 OAuth types use unified UI component and identical backend flow

## Changelog

- OAuth refresh guard and list status: one refresh threshold for every OAuth type plus a 300 s new-token guard (`token_obtained_at`); the per-token threshold (`token_lifetime`) is gone. `/credentials` rows and the agent Credentials tab show an `oauth_status` badge (see [OAuth Status Badge](#oauth-status-badge)).

- Generalised from Google to Google and OAuth Applications (`oauth2_app`): per-credential provider, PKCE, `app_disabled` status, `oauth_app_disabled` refusal, userinfo `identity`. See [OAuth Applications](oauth_applications.md).
- OAuth refresh hardening: single locked refresh primitive, 30-minute threshold, refresh on sync / every stream path / background sweep, recorded failure state with re-authorization, container `credentials.access_token()` and endpoint.
- Authorization state moved from an in-process dict to the hashed, single-use `credential_oauth_state` table (works across workers and restarts); callback session binding and masked owner email; Desktop-started flows.
