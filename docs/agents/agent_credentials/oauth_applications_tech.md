# OAuth Applications - Technical Details

Business logic: [OAuth Applications](oauth_applications.md). Shared flow: [OAuth Credentials Tech](oauth_credentials_tech.md).

## File Locations

- `backend/app/models/credentials/oauth_app.py` - `OAuthApp` table and schemas
- `backend/app/services/credentials/oauth_app_service.py` - `OAuthAppService`, `OAuthAppError`
- `backend/app/services/credentials/oauth_provider.py` - `OAuthProvider` value object, resolution, HTTP helpers, PKCE
- `backend/app/core/service_uri.py` - `normalize_service_uri`, `dedupe_match_uris`, `validate_match_uris` (`MATCH_URIS_MAX_ENTRIES = 20`, `MATCH_URI_MAX_LENGTH = 2048`)
- `backend/app/alembic/versions/b3e8d41c7a92_oauth_app_default_service_uri.py`, `backend/app/scripts/resync_oauth_app_agents.py` - default Service URI backfill and the one-off agent re-sync
- `frontend/src/components/Admin/OAuthApps/OAuthAppServiceUriField.tsx`, `oauthAppDraft.ts` (`deriveDefaultServiceUri`, display-only TS port), `oauthAppErrors.ts` - admin form field
- `backend/app/services/credentials/oauth_app_match.py` - the match rule: `match_length`, `app_match_score`, `rank_apps`, `default_match_uris` (pure functions; re-exports the `service_uri` helpers)
- `backend/app/alembic/versions/a7c3e91f5d20_plugin_credential_slots.py` - adds `oauth_app.issuer` / `match_uris` (backfill `[api_base_url]`), plus the plugin-link and marketplace columns ([Plugin Marketplaces tech](../../application/plugin_marketplaces/plugin_marketplaces_tech.md))
- `backend/app/api/routes/admin_oauth_apps.py` - superuser registry routes
- `backend/app/api/routes/oauth_apps.py` - signed-in user list of enabled apps
- `backend/app/alembic/versions/34f5d0a694f6_add_oauth_app_registry.py` - migration (down revision `b53978f22fba`)
- Frontend: `frontend/src/components/Admin/OAuthApps/OAuthAppsCard.tsx` (card on Server Configuration → Credentials; compact `ListRow` list via `OAuthAppRow.tsx` with `CompactPager`, 5 per page; "Add" in the header, accessible name "Add application") and the rest of `frontend/src/components/Admin/OAuthApps/`, `frontend/src/routes/_layout/admin/oauth-apps.tsx` (redirect-only), `frontend/src/components/Credentials/OAuthAppPills.tsx` (its admin link now targets `/admin/server-configuration#credentials` (link text "Admin › Server Configuration › Credentials")), `CredentialFields/OAuthAppSelect.tsx`, `useEnabledOauthApps.ts`
- Tests: `backend/tests/api/credentials/test_oauth_apps_admin.py`, `test_oauth2_app_credentials.py`, `test_oauth2_app_refresh.py`, `test_oauth2_app_env_sync.py`, `backend/tests/api/external/test_desktop_oauth2_app_credentials.py`, `backend/tests/unit/test_oauth_provider.py`, `test_oauth2_app_secret_handling.py`; helpers `backend/tests/utils/oauth_app.py`

## Data Model

Table `oauth_app` (`OAuthApp`): `id`, `name` (unique, max 255), `description`, `authorization_endpoint`, `token_endpoint`, `revocation_endpoint`, `userinfo_endpoint`, `api_base_url`, `client_id`, `client_secret_encrypted` (Fernet via `encrypt_field`, write-only), `scopes` (space-separated), `token_endpoint_auth_method` (VARCHAR, default `client_secret_basic`), `agent_params` (JSONB, default `{}`), `use_pkce` (default true), `enabled` (default true), `issuer` (Text, nullable), `match_uris` (JSONB list, NOT NULL, default `[]`), `default_service_uri` (Text, NOT NULL, unique index `uq_oauth_app_default_service_uri`), `created_by_id` (FK user, SET NULL), `created_at`, `updated_at`.

Column `default_service_uri` comes from migration `backend/app/alembic/versions/b3e8d41c7a92_oauth_app_default_service_uri.py` (inline copy of the derivation helpers; adds the column nullable, backfills, sets NOT NULL, creates the unique index, rewrites app-bound credentials whose `service_uri` is NULL/blank or covered by the app's `match_uris` to the default, bumps `server_config.addons_directory_version`; downgrade drops the column and does not revert credential rewrites). `backend/app/scripts/resync_oauth_app_agents.py` (`python -m app.scripts.resync_oauth_app_agents`) runs `resync_affected_agents` for every app.

Other tables touched by the original migration:

- `credential.oauth_app_id` - UUID, FK `oauth_app.id` **ON DELETE RESTRICT**, indexed. The single source of truth for which application a credential uses (never inside the encrypted blob). NULL for every other type and for CLI drafts and force-private placeholders.
- `credential_oauth_state.code_verifier_encrypted` (Text, nullable, `encrypt_field`) and `oauth_app_id` (UUID, nullable, FK CASCADE).
- `CredentialType.OAUTH2_APP = "oauth2_app"`.

Schemas: `OAuthAppCreate`, `OAuthAppUpdate` (every field optional; explicit null refused for non-nullable fields), `OAuthAppAdminPublic` (adds `has_client_secret`, `credential_count`, `redirect_uri`; never the secret), `OAuthAppsAdminPublic {data, count, redirect_uri}` (top-level `redirect_uri` is present even when `data` is empty), `OAuthAppPublic {id, name, description, api_base_url, match_uris, default_service_uri}` (`OAuthAppAdminPublic` also carries it; `OAuthAppCreate.default_service_uri` None or blank = derive, `OAuthAppUpdate.default_service_uri` null = unchanged, blank = 422); `OAuthAppRef {id, name}` (the matched app on directory and install rows) and `OAuthAppsPublic`, `OAuthAppDiscoverRequest {issuer_url}` / `OAuthAppDiscoverResponse`. Validators: `validate_http_url` (http/https with a host), `validate_default_service_uri`, `normalize_scopes`, `validate_agent_params` (`AGENT_PARAMS_MAX_BYTES = 4096`), `auth_method_rule_violation` (see below).

## Routes

| Method | Path | Auth | Notes |
|---|---|---|---|
| GET | `/api/v1/admin/oauth-apps` | superuser | list + counts + `redirect_uri` |
| POST | `/api/v1/admin/oauth-apps` | superuser | 201; 409 `oauth_app_name_taken` / `oauth_app_service_uri_taken`; 422 auth-method/secret/PKCE rule |
| POST | `/api/v1/admin/oauth-apps/discover` | superuser | `{issuer_url}` -> discovery prefill, nothing stored |
| GET / PATCH / DELETE | `/api/v1/admin/oauth-apps/{app_id}` | superuser | PATCH resyncs agents on `RESYNC_FIELDS`; DELETE 204 or 409 |
| GET | `/api/v1/oauth-apps` | `CurrentUser` | enabled apps only, six fields (adds `match_uris`, `default_service_uri`) |
| GET | `/api/v1/oauth-apps/match?service_uri=` | `CurrentUser` | `{data, count}` ranked: exact `default_service_uri` first, then longest URI; 422 `invalid_service_uri` |

Routers are registered without a prefix in `backend/app/api/main.py` (the routes carry their own). Settings: `settings.credentials_oauth_redirect_uri` is a read-only property that returns `GOOGLE_CREDENTIALS_REDIRECT_URI` (no new env var); Google and application flows both use it.

## OAuthAppService

`get`, `credential_count`, `to_admin_public`, `get_admin`, `list_admin`, `list_enabled`, `create(session, data, admin)`, `async update(session, app_id, data)`, `delete`, `async resync_affected_agents`, `discovery_urls`, `async discover`.

- `require_usable(session, app_id, *, disabled_status_code=409)`: None -> 422 `oauth_app_required`; unknown -> 422 `oauth_app_not_found`; disabled -> `oauth_app_disabled` with the given status.
- `update`: `client_secret` omitted or null = unchanged, `""` = clear. Auth rules are checked on the merged row. `RESYNC_FIELDS = ("name", "api_base_url", "agent_params", "enabled")`; when one of them changed, `resync_affected_agents` runs `CredentialsService.sync_credentials_to_agent_environments` for each distinct affected agent (best effort, errors logged).
- `delete`: refuses with `oauth_app_in_use` when `credential_count > 0`; an `IntegrityError` from the RESTRICT FK is converted to the same error.
- `discover`: tries RFC 8414 then OpenID configuration; response body capped at `DISCOVERY_MAX_BYTES = 256 KiB`.
- `match_enabled(session, service_uri)`: `rank_apps` over `list_enabled`. `create` stores `data.match_uris or default_match_uris(issuer, api_base_url)`; `update` treats `match_uris` null as unchanged and `[]` as reset to the defaults of the merged row. Both bump `AddonsDirectoryVersion`. Model validators (`validate_match_uris`) trim and dedupe on the normalised form.
- Default Service URI: `create` uses `data.default_service_uri` after `_ensure_service_uri_free`, else `derive_default_service_uri(issuer, api_base_url, match_uris, name)` + `with_clash_suffix(...)` against `_taken_service_uris` (helpers in `backend/app/core/service_uri.py`, which also hold `validate_default_service_uri`, `usable_host`). `update` never re-derives; a changed value is checked with `_ensure_service_uri_free`, then in the same transaction `UPDATE credential SET service_uri=new WHERE oauth_app_id=app AND service_uri=old`, and counts as a resync trigger. `_commit` maps the unique-index violation to `oauth_app_service_uri_taken`.
- Matching: `oauth_app_match.rank_apps` gives an enabled app whose `default_service_uri == service_uri.strip()` score `EXACT_DEFAULT_SCORE` (`sys.maxsize`), above every `app_match_score`; it applies even when the slot does not normalise. `normalize_service_uri` is unchanged.
- `OAuthAppError(code, status_code, message, **extra)`; `.detail` is `{"code", "message", **extra}`.

## oauth_provider.py

- `OAuthProvider` (frozen dataclass): `kind` (`google`|`app`), `display_name`, endpoints, `client_id`, `client_secret` (repr hidden), `auth_method`, `scopes`, `use_pkce`, `redirect_uri`, `extra_authorize_params`, `app_id`. The secret is decrypted only when `app_provider(app)` builds this object.
- `resolve_provider(session, credential)` picks `google_provider(type)` or `app_provider(load_app(...))`; failures raise `OAuthProviderUnavailable(kind, message)` whose `to_http_exception()` yields 501 plain for Google not configured, otherwise coded 422 (`oauth_app_required`, `oauth_app_not_found`) or 409 (`oauth_app_disabled`).
- `provider_http_client(timeout=10.0)` - `httpx.AsyncClient` with redirects off; the test seam for token, userinfo and discovery calls.
- `request_capped(client, method, url, *, max_bytes, **kw)` streams the raw body and aborts with `ProviderResponseTooLarge` (an `httpx.HTTPError`) past the cap. It sends `Accept-Encoding: identity` and accepts at most one gzip layer (decoded with a capped decompressor); the cap applies to both wire and decoded bytes, and stacked encodings, another real coding (`deflate`, `br`, `zstd`, `compress`) or a corrupt/truncated gzip raises `httpx.DecodingError`, while an unknown single token (`utf-8`, `none`) is read as a plain body. The returned response is decoded, with `content-encoding`/`content-length`/`transfer-encoding` dropped. Used with `USERINFO_MAX_BYTES = 16 KiB` and `TOKEN_RESPONSE_MAX_BYTES = 64 KiB` (`oauth_credentials_service.py`). Discovery checks the status first and reads the body with the same rules through `read_capped(response, max_bytes)` (`DISCOVERY_MAX_BYTES = 256 KiB`).
- `client_auth(...)` builds the token request auth per method (`client_secret_basic` uses RFC 6749 section 2.3.1 form-encoding of id and secret; `client_secret_post` sends them in the body; `none` sends only `client_id`). `pkce_pair()` and `authorization_url(provider, state, code_challenge)` build the S256 challenge and the authorization URL.

## Flow integration (OAuthCredentialsService)

`initiate_oauth_flow` resolves the provider, generates a PKCE pair when `use_pkce`, and stores `code_verifier_encrypted` and `oauth_app_id` on the state row. `handle_oauth_callback` rejects a state whose `oauth_app_id` differs from the credential's current application, then calls `_app_grant(provider, code, code_verifier)` (`_exchange_authorization_code(code, provider=..., code_verifier=...)` and `_fetch_userinfo`) and writes the blob: token fields, `scope` (token response, else the provider's scopes), `identity`, `granted_user_email`, `granted_user_name`, `granted_at`. Google seams keep their single positional argument (`_exchange_refresh_token(refresh_token)`, `_exchange_authorization_code(code)`); only application calls pass `provider=` / `code_verifier=`. `OAuthCallbackResponse` gains `provider_name`.

`oauth_status(data, app_enabled=True)` returns `pending_authorization` | `ready` | `reauth_required` | `app_disabled`; it is no longer a pure function of the blob for `oauth2_app`. The metadata response (`OAuthMetadataResponse`) adds `identity` and `oauth_app {id, name, enabled}`; `status` is `app_disabled` when the application is disabled. The UI treats "no grant yet" as `expires_at == null && granted_at == null`.

Refresh: `OAuthRefreshService.refresh_if_needed` resolves the provider per credential; for a disabled application it returns `failed` with kind `app_disabled` (`REFRESH_ERROR_APP_DISABLED`) without a network call and writes nothing to the blob. The sweep (candidates of `oauth2_app` credentials whose application is enabled) and `refresh_expiring_credentials_for_agent` include `oauth2_app`. `issue_access_token` raises `AgentEnvTokenError("oauth_app_disabled", 409, ...)`.

## CredentialsService

- Create (`create_credential(..., require_oauth_app=True)`): for `oauth2_app` validates `credential_data.oauth_app_id` via `validate_oauth_app_choice` (disabled app = 422 here, not 409) and stores it in the column, never in the blob. CLI drafts call it with `require_oauth_app=False`, so the row can have `oauth_app_id = NULL`.
- Update (`_apply_oauth_app_update`): pops `oauth_app_id` from the payload; applied only while the stored blob has no `access_token` (decision D-1b), otherwise ignored. `apply_server_owned_fields` carries every stored blob field for `oauth2_app` (tokens and `identity` survive an edit). `with-data` echoes `oauth_app_id` inside `credential_data` so the edit dialog round-trips; responses expose top-level `CredentialPublic.oauth_app_id`.
- Whitelist: `AGENT_ENV_ALLOWED_FIELDS["oauth2_app"]` and `SENSITIVE_FIELDS["oauth2_app"] = ["access_token", "refresh_token"]` (mirrored in the in-container `credential_guard.py`); required field `access_token`. `_apply_oauth_app_fields` injects `api_base_url`, `agent_params`, `oauth_app_name` from the application at materialization in one query; for a disabled application it removes `access_token` and sets the entry's top-level `unavailable_reason = "oauth_app_disabled"`. `_oauth_app_readme_lines` adds the usage block to the generated credentials README.
- Templates: `PublishService._TEMPLATE_FORCE_PRIVATE_TYPES` includes `oauth2_app`; `CredentialProvisioner` creates install-side placeholders of force-private types with an empty blob regardless of what the bundle carries. The installer's `PUT /installs/.../credential` (route `installs.py`) turns an `OAuthAppError` into a coded HTTP error.

- `fill_service_uri_from_app(session, credential, previous_app_id=None) -> bool` (no commit): for an `oauth2_app` credential with `oauth_app_id`, sets `service_uri` to the app's default when it is empty, or when the app just changed and the value equals the previous app's default; any other value is kept. Call sites: `create_credential` (after the row is built), `select_oauth_app_for_authorize` (returns True when it filled, so the caller emits `event_credential_updated`), and the credential update path, after the posted fields so a posted custom value wins.

## Desktop

`DesktopCredentialService` lists `oauth2_app` with `oauth_status` including `app_disabled`; the per-credential revision (ETag) mixes the application's `updated_at|enabled` (`_app_stamp`) so an admin edit or disable changes the revision without a credential write. Materialize refuses with `oauth_app_disabled` (`DesktopCredentialRefusalReason`). `DesktopOAuthCredentialCreate` takes `oauth_app_id` (required for `oauth2_app`); `DesktopOAuthService` resolves the application (422 `oauth_app_required` / `oauth_app_not_found`, 409 `oauth_app_disabled`) and `create_oauth_credential` resolves the effective slot first (blank `service_uri` becomes the app's default via `require_usable`) so a repeat create finds the pending row; after `select_oauth_app_for_authorize` fills the value, linked agents are re-synced. Pending-credential reuse matches owner, type, application and `service_uri`.

## Error codes (`detail = {"code", "message"}`)

| HTTP | code | Where |
|---|---|---|
| 422 | `oauth_app_required` | create/update/authorize with no application |
| 422 | `oauth_app_not_found` | unknown application id |
| 422 | `oauth_app_mismatch` | desktop authorize with a different application while a token is stored |
| 422 | `oauth_app_disabled` | web create / update validation (`disabled_status_code=422`) |
| 409 | `oauth_app_disabled` | authorize, callback (state already consumed), manual refresh, agent access-token endpoint, desktop authorize (including `select_oauth_app_for_authorize`) / create / access-token |
| 409 | `oauth_app_in_use` | admin DELETE, with `credential_count` |
| 409 | `oauth_app_name_taken` | admin create / rename to an existing name |
| 409 | `oauth_app_service_uri_taken` | admin create / edit with a `default_service_uri` another app holds (checked up front and on the unique-index `IntegrityError`) |

The pre-existing callback 400s stay plain strings: "Invalid or expired state parameter", "Failed to exchange authorization code", "Failed to fetch user info from the provider". Automatic refresh of a disabled application does not raise; it records the outcome `failed` / `app_disabled`.

## Container side

`core/cinna_api/credentials.py` maps `oauth_app_disabled` to a relayable message. `credential_guard.py` in `core/server/security/` redacts `oauth2_app` tokens (`access_token`, `refresh_token`) from agent output. A unit test checks that every OAuth type is present in both maps.
