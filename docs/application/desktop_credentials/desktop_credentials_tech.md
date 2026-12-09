# Desktop Credential Delivery — Tech

## File Locations

### Backend

- `backend/app/api/routes/external_credentials.py` — HTTP only: claims extraction, ETag/cache
  headers, `DesktopCredentialError` → `HTTPException` mapping. No business logic.
- `backend/app/services/credentials/desktop_credential_service.py` — `DesktopCredentialService`,
  the whole authorization rule, list/materialize, rate limiting, audit.
- `backend/app/services/credentials/desktop_oauth_service.py` — `DesktopOAuthService`: Google OAuth
  create / reconnect / access-token for Desktop (see Google OAuth section).
- `backend/app/models/credentials/credential_oauth_state.py` — `CredentialOAuthState` table (pending
  authorization states).
- `backend/app/models/credentials/desktop_credential.py` — request/response schemas
  (`DesktopCredentialList`, `DesktopCredentialListItem`, `DesktopCredentialMaterializeRequest`,
  `DesktopCredentialMaterializeResponse`, `DesktopMaterializedCredential`,
  `DesktopCredentialRefusal`, `DesktopCredentialRefusalReason`, `DesktopOAuthCredentialCreate`,
  `DesktopOAuthAuthorizeResponse`, `DesktopOAuthStatus`). No tables — response/request shapes only.
- `backend/app/services/credentials/credentials_service.py` — `CredentialsService.credential_to_env_dict`
  (the single pre-whitelist entry shape, shared with cloud sync's
  `get_agent_credentials_with_data`), `prepare_credentials_for_environment` (accepts
  `selected_credentials` + `desktop_owner` kwargs so Desktop delivery reuses the exact same
  whitelist/redaction/service-account-split/`current_user`-block pipeline as environment sync, with
  no `Agent` row involved), `classify_credential_category`, `classify_owned_credentials`.
- `backend/app/models/credentials/credential.py` — `Credential.allow_local_use`,
  `Credential.updated_at` (the revision source).
- `backend/app/models/events/security_event.py` — `CREDENTIAL_MATERIALIZED_LOCAL`,
  `CREDENTIAL_OAUTH_AUTHORIZE_LOCAL`, `CREDENTIAL_TOKEN_ISSUED_LOCAL` event-type constants.
- `backend/app/services/common/rate_limiter.py` — `RateLimiter`, the per-process sliding window
  used for the 60/minute cap.
- `backend/app/services/desktop_auth/desktop_auth_service.py` —
  `DesktopAuthService.is_cli_exchanged_session`, consulted both in `_require_live_client` and via
  the route's `ensure_not_cli_exchanged_session` call.
- `backend/app/api/deps.py` — `CurrentClientClaims`, `ensure_not_cli_exchanged_session` (the shared
  credential-export gate also used by the desktop-auth minting surfaces).

### Frontend

- `frontend/src/utils/credentialLocalUse.ts` — `LOCALLY_DELIVERABLE`, a `Record<CredentialType,
  boolean>` mirror of the backend's `LOCALLY_COMPATIBLE_TYPES`; `isLocallyDeliverableCredentialType`.
  The `Record` shape means a new backend `CredentialType` fails the frontend typecheck here until
  someone decides whether it is locally deliverable.
- `frontend/src/routes/credentials/oauth/callback.tsx` — callback page; picks the desktop vs web
  (or mobile, `mobile.<scheme>.` prefix, see OAuth Credentials) terminal view from the response `origin` or the `desktop.` state prefix (so Google `?error=` still
  works), shows `owner_email_masked`.
  Desktop branch only: on success a ref-guarded one-shot `window.location` navigation to
  `cinna://oauth-done?credential_id=${encodeURIComponent(id)}`, plus an `<a href>` "Open Cinna Desktop"
  button to the same link (user-gesture fallback); on failure no auto-navigation, the button targets
  `cinna://oauth-done?status=error`. Test: `frontend/tests/oauthCallback.test.mjs`
  (`npm run test:oauth-callback:ui`, Vite + Playwright harness).
- `frontend/src/components/Credentials/CredentialSharing.tsx` — the "Allow use on recipients'
  computers" `Switch`, gated on `allowSharing && isLocallyDeliverableCredentialType(credential.type)`;
  its mutation calls `CredentialsService.updateCredential({ requestBody: { allow_local_use } })`.
- the credential edit surface — unrelated to consent, but shares it: `agent_api` and `mcp_provider` credentials save metadata only, so a
  server-minted or -refreshed token field is never echoed back on save (`SECRET_MANAGED_TYPES` at
  the top of the file).

### Local Agent Kit

- `docs/local_agent_kit/templates/agent/scripts/cinna_credentials.py` (mirrored to
  `backend/app/env-templates/platform-knowledge-env/app/workspace/knowledge/local-kit/templates/agent/scripts/cinna_credentials.py`
  by `sync_platform_knowledge.py`) — `HELPER_VERSION = "1.39.0"` (1.39.0 adds `api_token_auth(slot)` / `credential_param(slot, key)` and the `.env` names `<P>PARAM_<KEY>`, `<P>BASIC_USERNAME`, `<P>QUERY_PARAM_NAME`; 1.35.1 reads the `CINNA_SLOTS_*` names; kit contract 1.29.0 adds the Credentials Lock broker reader, below, and 1.29.1 stops it re-creating the scratch root; 1.23.0: an `api_token` slot from env/`.env` also gets `http_header_name` / `http_header_value`, derived as core's `_process_api_token_credential` does; `api_token_headers(slot)`). Reads, in order:
  `CINNA_SLOTS_FILE`, else the older `CINNA_CREDENTIALS_PATH` (if set), then `credentials/credentials.json` (array or `{"credentials":
  [...]}` envelope), then the legacy root object, then environment variables, then
  `credentials/.env`. `by_slot` / `require_slot` match on `service_uri` only, never on name or
  type. An attached entry the host could not deliver carries `unavailable_reason` (the Core refusal
  reason string, e.g. `local_use_not_allowed`); `_UNAVAILABLE_HINTS` turns it into a human sentence,
  and it blocks the environment-variable fallback exactly like a placeholder does.

#### Credentials Lock broker (kit reader, contract 1.29.0)

Cinna Desktop owns the broker and the env it sets; the kit reader is the consumer. Desktop's
own `core.cinna_api` fork is separate, and core's env-side reader (a cloud environment) is
unchanged: the cloud never sets these variables.

- **Env** (what the kit reader reads for a locked agent; each by its new name, then the older
  one when the new is unset or empty): `CINNA_SLOTS_BROKER_URL`, older `CINNA_CREDENTIALS_URL`
  (full URL of the loopback `POST /credentials/all`); `CINNA_SLOTS_BEARER`, older
  `CINNA_CREDENTIALS_TOKEN` (per-agent bearer); `CINNA_SLOTS_SCRATCH`, older
  `CINNA_CREDENTIALS_SCRATCH` (a `0700` directory). The injected file variable
  (`CINNA_SLOTS_FILE` / `CINNA_CREDENTIALS_PATH`) is ignored when a broker URL is set. With the URL set and the token missing, or a non-http(s) URL, the
  reader raises `CredentialError`.
- **Request:** `POST {URL}`, body `{}`, bearer token, never through a proxy, 120 s timeout.
- **Status mapping** (the status decides; `detail.message` / `detail.code` only add to the
  error text): `200` -> `{"credentials": [...]}` used exactly like `credentials.json`, a side
  file arriving inline as `service_account_file`; `423` and a refused connection ->
  `CredentialLocked` (a `CredentialError` subclass); `401` (the agent does not hold its folder
  now), `403` (a refused Host or Origin) and `404` (lock off, unknown agent, or the lock
  turned off during a held read) -> `CredentialError`; any other status, a
  cut-off or unreachable broker, or an answer without a `credentials` array ->
  `CredentialError`. Refusal bodies nest under `detail`.
- **Cache:** a `200` answer only, per process, at most 5 s, keyed by (URL, bearer).
- **Precedence:** a slot the answer covers is never filled from the environment or `.env`,
  which still fill a slot it does not cover; no credential file is read.
- **Scratch files:** `service_account_file_path(slot)` writes the inline key to
  `$CINNA_SLOTS_SCRATCH/<pid>/<id>.json` (older `$CINNA_CREDENTIALS_SCRATCH`; directory `0700`, file `0600`), removed at
  exit by the writing pid only (a forked child leaves its parent's); without the scratch
  variable it raises. Only `<pid>/` is created: the scratch root is Desktop's (removed at lock)
  and never re-created, so a missing root raises `CredentialLocked` (contract 1.29.1). The entry id must be a safe file name.
- **Errors reach callers:** `get_credential` and `has_credential` raise even with
  `required=False`; the helper's `main()` prints the error once and returns 1 instead of
  asking per slot.
- A host that locks a folder must refuse when its helper reports a `HELPER_VERSION` older
  than 1.29.0, and than 1.35.1 when it sets the lock through the `CINNA_SLOTS_*` names (see
  the kit `CHANGELOG.md`).

### Migrations

- `backend/app/alembic/versions/dc920creds01_desktop_credential_delivery.py` (after `ba517c930def`)
  — adds `credential.allow_local_use` (boolean, default false) and `credential.updated_at`
  (timestamp, default now); creates `credential_touch_revision()` (`BEFORE UPDATE ON credential`)
  and `credential_share_touch_revision()` (`AFTER INSERT OR UPDATE OR DELETE ON credential_shares`,
  bumps the parent credential's `updated_at`), so every credential write and every share
  insert/update/delete changes the revision. Downgrade drops both triggers/functions and both
  columns.

### Migrations (OAuth state)

- `backend/app/alembic/versions/90a3fecdf28b_credential_oauth_state.py` (after `31f1c9c4a952`) —
  creates `credential_oauth_state`.

### Tests

- `backend/tests/api/external/test_desktop_credentials.py` — owner/recipient/stranger/superuser
  access across the share lifecycle, list metadata + ETag transitions, materialize token gating
  (revoked client, CLI-exchanged session), incompatible types neither listed nor delivered,
  service-account side-file delivery + the 50-id request bound, editing an OAuth credential keeps
  its server-refreshed tokens (regression guard, not itself desktop-specific), materialization
  audit events for requester and owner, the 60/minute rate limit, cloud-env-sync and desktop
  delivery producing the same `api_token` shape, `email_smtp` completeness without `from_email`,
  OpenAPI naming the response models, automatic (`agent_api` connection) and bundle/skill-install
  shares neither listed nor delivered.
- `backend/tests/unit/test_local_kit_credentials_reader.py` — `cinna_credentials.py`'s precedence
  order and `unavailable_reason` handling.
- `backend/tests/api/external/test_desktop_oauth_credentials.py` — create/reuse, reconnect, access
  token, refusals, audit; `backend/tests/api/credentials/test_oauth_state_db.py` — hashed single-use
  state and callback binding; `backend/tests/utils/oauth_credential.py` — helpers.
- `backend/tests/utils/desktop_credentials.py` — shared test helpers for this suite.

## Database Schema

- `credential` table (existing, from `backend/app/models/credentials/credential.py`) gains
  `allow_local_use: bool` (default `False`, owner-only to set) and `updated_at: datetime`
  (server-maintained, never written by application code — it exists purely as the revision
  source).
- New table `credential_oauth_state` (mig `90a3fecdf28b`): `id`, `state_hash` (unique, sha256 hex of
  the state; the raw state is never stored), `credential_id` (FK, CASCADE), `user_id` (FK, CASCADE),
  `origin` (`web` | `desktop`, plain string), `created_at`, `expires_at` (indexed). Never exposed by
  the API. Replaces the former in-process `_oauth_states` dict.
- `credential_shares` is unchanged in shape; its insert/update/delete now also
  touches its parent credential's `updated_at` via trigger.

## API Endpoints

- `GET /api/v1/external/credentials` (`external_credentials.py:list_credentials`, tag `external`) —
  `CurrentUser` auth. Optional `?include=agent_api_keys` (comma-separated `include`, unknown values
  ignored; `_includes_agent_api_keys`) opts in to the caller's own issued `agent_api` keys. Reads `If-None-Match`; on a match returns `304` with the same `ETag` /
  `Cache-Control: private, no-cache` headers and no body. Otherwise decrypts only the visible rows
  and returns `DesktopCredentialList`. A `file` credential with content and `local_use_allowed` also carries `file_facts: DesktopFileFacts {filename, size, sha256}` (the server-computed values from the stored blob via `_file_facts`; never the content); null for other types, an empty draft, and without local-use consent.
- `POST /api/v1/external/credentials/materialize` (`external_credentials.py:materialize_credentials`)
  — `CurrentUser` + `CurrentClientClaims` (must resolve to `kind == "desktop"` with a `client_id`,
  else `403`). Calls `ensure_not_cli_exchanged_session` before touching the service. Body:
  `DesktopCredentialMaterializeRequest {credential_ids: UUID[0..50], include_current_user: bool}`.
  Same optional `?include=agent_api_keys`. Response: `Cache-Control: no-store`;
  `DesktopCredentialMaterializeResponse`.

### OAuth Applications (`oauth2_app`)

`DesktopOAuthCredentialCreate` has `oauth_app_id`; `DesktopOAuthStatus` includes `app_disabled`; `DesktopCredentialRefusalReason` includes `oauth_app_disabled`. `DesktopCredentialService._oauth_app_state` loads `(enabled, updated_at)` per credential; `_app_stamp` (`"<updated_at>|<enabled>"`) is mixed into the revision so admin edits move the ETag. `DesktopOAuthService` requires a usable application on create and authorize, and pending-credential reuse also matches `oauth_app_id`. See [OAuth Applications Tech](../../agents/agent_credentials/oauth_applications_tech.md).

### Google OAuth endpoints (`external_credentials.py`, tag `external`, all `CurrentUser` + `CurrentClientClaims`)

All use `_desktop_client_id` (403 unless `kind == "desktop"`; `ensure_not_cli_exchanged_session`) and
`_http_error` (coded `DesktopCredentialError` -> `detail={"code","message"}`).

- `POST /api/v1/external/credentials/oauth` (201) — body `DesktopOAuthCredentialCreate {type, name?, service_uri?}`
  (`service_uri` normalised by `normalize_service_uri` in `credential.py`: strip, empty -> null; desktop
  model only, ordinary credential create/update unchanged)
  -> `DesktopOAuthAuthorizeResponse {credential_id, authorization_url, expires_at, service_uri}`
  (the record's value after create/reuse; `/{id}/oauth/authorize` returns it too). 422
  `unsupported_type`, 503 `oauth_not_configured`.
- `POST /api/v1/external/credentials/{credential_id}/oauth/authorize` — owner only; optional body
  `DesktopOAuthReauthorize {oauth_app_id?}` (`oauth2_app` only; applied by
  `CredentialsService.select_oauth_app_for_authorize`, which raises where the web save path ignores). 404
  `credential_not_found`, 422 (`oauth_app_required` / `oauth_app_not_found` / `oauth_app_mismatch`), 409
  `oauth_app_disabled`, 503.
- List items (`DesktopCredentialListItem`) for `oauth2_app` add `oauth_app_id`, `oauth_app_name` (one batched `OAuthApp` name lookup) and `granted_user_name` (only when `local_use_allowed`).
- `POST /api/v1/external/credentials/{credential_id}/access-token` — body
  `AgentCredentialAccessTokenRequest` -> `AgentCredentialAccessTokenResponse`, `Cache-Control:
  no-store`. 404 `credential_not_found` (any `local_access_refusal`), 422 `not_refreshable`, 409
  `reauthorization_required`, 502 `provider_error` / `refresh_in_progress` (`Retry-After`), 503.
- `POST /api/v1/credentials/oauth/callback` (public, see [OAuth Credentials Tech](../../agents/agent_credentials/oauth_credentials_tech.md)).

## Services & Key Methods

`DesktopOAuthService` (`desktop_oauth_service.py`): `create_oauth_credential`,
`_find_pending_credential` (same owner/type, `user_workspace_id IS NULL`, `allow_local_use`, not
placeholder, `service_uri` equal to the requested one (null matches only null), decrypted
`oauth_status == pending_authorization`; ordered `updated_at desc, id desc`;
no lock), `reauthorize_oauth_credential`, `_authorize` (calls `OAuthCredentialsService.initiate_oauth_flow(...,
origin="desktop")`, logs `CREDENTIAL_OAUTH_AUTHORIZE_LOCAL`), `access_token` (rule =
`local_access_refusal`, token via `OAuthRefreshService.issue_access_token`, audits
`CREDENTIAL_TOKEN_ISSUED_LOCAL` only when `resp.refreshed`, plus the owner for a share). Limits:
`AUTHORIZE_LIMIT_PER_MINUTE = 10` (scope `oauth`), `TOKEN_LIMIT_PER_MINUTE = 120` (scope `token`);
`DesktopCredentialService._check_rate_limit` gained `scope` / `limit_per_minute`. Default names via
`default_credential_name` ("Gmail (read-only)", ...).

`DesktopCredentialService` additions: `_ensure_oauth_token` (materialize, Google types: status
`pending_authorization` / `reauth_required` short-circuit, else `issue_access_token` with
`MATERIALIZE_OAUTH_MIN_TTL_SECONDS = 600`; maps `reauthorization_required` -> same,
`not_refreshable` -> `pending_authorization`, anything else -> `token_unavailable`; re-reads the row
after a refresh); list populates `oauth_status` / `granted_user_email`; `DesktopCredentialError` gained
an optional `code`. Refusal reasons added: `pending_authorization`, `reauthorization_required`,
`token_unavailable`.


`DesktopCredentialService` (`desktop_credential_service.py`):

- `local_access_refusal(credential, user_id, shared_sources, categories) ->
  DesktopCredentialRefusalReason | None` — the single authorization rule: `not_found` → `no_access`
  (not owned and (no share or `allow_sharing` now false)) → `not_local_category` (category ≠
  "mine") → `local_use_not_allowed` (not owned and `allow_local_use` false). A non-owned share with `source == "skill_local_install"` (`SHARE_SOURCE_SKILL_LOCAL_INSTALL`) passes the category step although its category is `automatic`. Used identically by
  list visibility and by materialize.
- `revision(credential, key_state=None) -> str` — non-keys: `sha256(str(credential.updated_at))[:32]`
  (byte-for-byte unchanged). Issued keys: `sha256(f"{updated_at}|{key_status}|{expires_at}|{base_url}")[:32]`
  with `key_status` computed at read time (D25), so expiry/revoke/pause/removal change it without a
  write. Surfaced in list items and materialized items.
- `key_facts(key_state) -> DesktopAgentApiKeyFacts` — non-secret facts `{producer_agent_id,
  producer_name, issuer_email, base_url, spec_url, expires_at}`; URLs from
  `AgentApiTokenService.build_base_url/build_spec_url(token.agent_id)` (public origin,
  `settings.backend_base_url`); producer fields null once the producer is removed, `issuer_email`
  null once the issuer is removed.
- `_key_states(...)` — one `key_states_by_credential` query for the `agent_api` rows of a request
  (empty without the opt-in). Eligibility in `local_access_refusal`: `agent_api` is local-compatible
  only with the opt-in, owned by the caller, an issued key, `subject_user_id == caller`; otherwise
  `unsupported_type`.
- `_shared_sources` / `_categories` — batch helpers: one query for every `CredentialShare.source`
  the caller holds, one call to `CredentialsService.classify_owned_credentials` for owned rows plus
  `classify_credential_category` per shared row.
- `list_credentials(session, user, if_none_match) -> (etag, DesktopCredentialList | None)` — selects
  `Credential` rows that are owned-or-shared **and** already type-filtered to
  `LOCALLY_COMPATIBLE_TYPES` in SQL; visibility keeps rows refused with `None` or
  `local_use_not_allowed` only (a shared-but-not-consented row is still listed, flagged
  `local_use_allowed=false`, so Desktop can explain the gap). The ETag hashes the full metadata
  list; a match short-circuits before any `decrypt_credential_data` call.
- `materialize(session, user, client_id, request) -> DesktopCredentialMaterializeResponse` —
  `_require_live_client` (401 on missing/revoked/CLI-exchanged), `_check_rate_limit` (429 + `Retry-
  After`), then per requested id: `local_access_refusal`, and if `None`, an additional
  `credential.type not in LOCALLY_COMPATIBLE_TYPES` check yielding `unsupported_type` (`agent_api` is allowed only for an eligible issued key under the opt-in). For a key, a status gate follows: `unavailable_reason_for(status)` → refusal `key_revoked` | `key_expired` | `key_paused` carrying `key_status`; a key whose status changed between the gate and the builder is refused, never delivered. Selected
  entries are shaped with `CredentialsService.credential_to_env_dict` and passed as
  `selected_credentials` to `prepare_credentials_for_environment(session, None,
  selected_credentials=selected, desktop_owner=user)` — the `agent_id=None` / `desktop_owner=user`
  combination is what makes the shared pipeline attach a `current_user` block built from the
  Desktop caller instead of an agent's owner. Anything the builder itself dropped (e.g. an
  `mcp_provider` row that slipped through, defensively) is refused as `unsupported_type` rather than
  silently omitted.
- `_audit_delivery(session, user, client_id, credential_id, owner_id)` — always logs
  `CREDENTIAL_MATERIALIZED_LOCAL` (severity `high`) on the requester; if the credential's owner
  differs from the requester (a shared credential), logs a second event on the owner naming the
  recipient's id and email. Neither event carries a value.
- `LOCALLY_COMPATIBLE_TYPES: frozenset[CredentialType]` — `EMAIL_IMAP`, `EMAIL_SMTP`, `ODOO`,
  `API_TOKEN`, `GOOGLE_SERVICE_ACCOUNT`, and the eight Google OAuth types (`AGENT_API` is conditional, see above).
- `MATERIALIZE_LIMIT_PER_MINUTE = 60`.

`CredentialsService` additions this feature relies on (`credentials_service.py`):

- `credential_to_env_dict(credential, credential_data) -> dict` — the pre-whitelist entry shape
  (`id`, `name`, `type`, `notes`, `service_uri`, `is_placeholder`, `credential_data`), including the
  `api_token` derivation (`api_token_auth.derive`: header or query pair, `auth_scheme`, `params`, `secret_param_keys`). Used by both `get_agent_credentials_with_data` (cloud
  sync) and Desktop delivery.
- `prepare_credentials_for_environment(session, agent_id, *, selected_credentials=None,
  desktop_owner=None)` — accepts either an `agent_id` (cloud path, looks up linked credentials and
  the agent's owner) or an explicit `selected_credentials` list with `desktop_owner` (Desktop path,
  no `Agent` row). Same drop/whitelist/redact/`current_user`-block pipeline either way; see
  [Credential Materialization](../../flows/credential_materialization.md) for the full internal
  ordering.

## Issued-key schema additions (`models/credentials/desktop_credential.py`)

- `DesktopCredentialRefusalReason` gains `key_revoked`, `key_expired`, `key_paused`.
- `DesktopCredentialListItem`: `key_status: str | None` (an `AgentApiKeyStatus` value; unknown
  future values mean unavailable), `agent_api: DesktopAgentApiKeyFacts | None`, and the existing
  `expires_at` filled with the key's expiry (ISO-8601 UTC) or null. Keys list as `relation="owned"`,
  `local_use_allowed=true`, `status="complete"`, `service_uri` = the slot.
- Refusal items carry `key_status`. `DesktopCredentialMaterializeResponse.owner_identity` stays
  `None`: issued keys bind identity to the key.
- Delivered entry (active keys only), same shape as a cloud `credentials.json` entry:
  `credential_data = {base_url, spec_url, token, label, producer_agent_id}`; a cloud entry for a
  non-active key is the token-less form with `unavailable_reason` + `key_status` (see
  [Credential Materialization](../../flows/credential_materialization.md)). The pipeline marks key
  entries so `prepare_credentials_for_environment` never builds an `owner_identity` block for them
  (`CredentialsService._shape_agent_api_keys_for_env(..., for_desktop=True)` recomputes URLs).

## Frontend Components

- `frontend/src/components/Credentials/CredentialSharing.tsx` — sharing card; renders the
  local-use `Switch` only when `allowSharing && isLocallyDeliverableCredentialType(credential.type)`;
  copy next to it states that disabling cannot recall already-delivered values.
- `frontend/src/utils/credentialLocalUse.ts` — the frontend's compatibility table (the eight Google
  OAuth types are `true`), kept in sync by hand with `LOCALLY_COMPATIBLE_TYPES`; its `Record<CredentialType, boolean>` type fails to compile
  if a new `CredentialType` is added without an explicit `true`/`false` here.

## Configuration

No dedicated settings or environment variables. `MATERIALIZE_LIMIT_PER_MINUTE` (60) and
`LOCALLY_COMPATIBLE_TYPES` are both plain module constants in `desktop_credential_service.py`, not
config-driven.

## Security

- Authorization is a single ordered rule (`local_access_refusal`) applied identically to list
  visibility and to materialize, so the two surfaces can never disagree about who may see what.
- Materialize requires `CurrentClientClaims` to resolve to an interactive `kind="desktop"` client
  and is refused for a session whose current grant came from the CLI account-token exchange
  (`ensure_not_cli_exchanged_session` in the route, `_require_live_client`'s
  `is_cli_exchanged_session` check in the service — the same predicate enforced twice, once per
  request stage).
- `POST /materialize` responses carry `Cache-Control: no-store`; `GET` list responses carry
  `Cache-Control: private, no-cache`.
- `DesktopMaterializedCredential.secret_file` (`{filename, content_base64}` or `None`) carries a `file` credential's content; `entry.credential_data` carries metadata and the cloud `file_path`, which Desktop rewrites. An empty-draft file credential is delivered with `entry.credential_data == {}` and `secret_file: null`. The 10 MiB per-agent total does not bound a materialize request (up to 50 ids). `file` is in `LOCALLY_COMPATIBLE_TYPES`. See [Secret File Credentials](../../agents/agent_credentials/file_credentials_tech.md).
- `DesktopMaterializedCredential.ssh_key` and `DesktopCredentialMaterializeResponse.owner_identity`
  are typed fields that are always `None` — kept in the schema only so an older Desktop client that
  still parses them does not break; neither `ssh_key` nor `mcp_provider` credentials, nor `agent_api` connections, are
  ever delivered (issued `agent_api` keys are, under the opt-in).
- The refresh token and OAuth client secret never leave Core; audit events and errors never carry
  a token. Access-token refusals are all the same 404.
- Rate limiting is per-process (`RateLimiter`), keyed on `f"{user_id}:{client_id}"`, not a
  distributed quota.
- Auditing never records a credential value, only ids/emails, via `SecurityEventService.create_event`.
