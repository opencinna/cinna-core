# Agent REST API — Technical Details

## File Locations

### Backend — Models

- `backend/app/models/agent_api/agent_api_token.py` — `AgentApiToken` (table, with `credential_id` FK, `kind`, `subject_user_id`, `expires_at`), `AgentApiTokenKind` (`str` enum: `CONNECTION` / `EXTERNAL`), `AgentApiTokenBase`, `AgentApiTokenCreate`, `AgentApiTokenPublic`, `AgentApiTokenCreated`, `AgentApiConnectedAgent`, `AgentApiConnectionInfo`, `AgentApiProducerConnection`, `AgentApiProducerConnections`, `ConnectAgentApiRequest`, `ConnectAgentApiResponse` — plus the **issued key** models: `AgentApiKeyStatus` (the seven-value status enum), `AgentApiKeyUnavailableReason` (`Literal["key_revoked","key_expired","key_paused"]`), `AgentApiKeyCreate` (`label?`, `issued_to_user_id?`, `service_uri?`, `scopes?`, `read_only_override`, `expires_in_days?`), `AgentApiKeyUser`, `AgentApiKeyPublic` (issuer's view, adds `status`, `revoked_at`, `rotated_at`, `linked_agent_count`), `AgentApiKeyCreated` (`token` is `None` unless self-issued), `AgentApiAccessEntry` / `AgentApiAccessList` (producer's per-person access list), `AgentApiKeyProducer`, `AgentApiKeyHolderInfo` (recipient's view), `AgentApiKeyRotateResponse`, `AgentApiKeyRevealResponse` (single `token: str` field, returned by the dedicated reveal endpoint — see [Reveal endpoint](#reveal-endpoint-post-credentialsidagent-api-keyreveal-and-the-with-data-strip)) (no manual token-CRUD models for connections — `AgentApiTokenUpdate`/`AgentApiTokensPublic` were removed)
- `backend/app/models/agents/agent.py` — `agent_api_enabled: bool`, `agent_api_identity_enabled: bool`, and `agent_api_external_access_enabled: bool` (default `false` — producer opt-in + live kill switch for external keys) fields on `Agent` (table), `AgentUpdate`, and `AgentPublic`
- Frontend: `AgentApiAccessCard.tsx` Groups list (first 5 + Show all in `AllApiAccessSheet`), rows in `ApiAccessGroupRow.tsx`, `ApiAccessSwitchLine.tsx`, and `ApiAccessScopesDialog.tsx` taking a person-or-group target.
- `backend/app/models/agent_api/agent_api_access_group_grant.py` — `AgentApiAccessGroupGrant` (table `agent_api_access_group_grant`, migration `be8f767e32ed`), `AgentApiAccessGroupGrantCreate` (`group_id`, `scopes`) / `Update` / `Public` / `AgentApiAccessGroupGrantsPublic`
- `backend/app/models/agent_api/agent_api_access_grant.py` (new) — `AgentApiAccessGrant` (table), `AgentApiAccessGrantBase/Create/Update/Public`, `AgentApiAccessGrantsPublic`, `AgentApiGrantUser`, plus the scope-catalog models `AgentApiScope` / `AgentApiScopeCatalog`
- `backend/app/models/environments/environment.py` — `agent_api_spec_parsed`, `agent_api_spec_fetched_at`, `agent_api_spec_error`, `agent_api_policy_cache` cache columns on `AgentEnvironment`
- `backend/app/models/credentials/credential.py` — `AGENT_API` added to `CredentialType` enum
- `backend/app/models/__init__.py` — re-exports all agent_api models

### Backend — Routes

- `backend/app/api/routes/agent_api.py` — owner-preview routes + connect helper + producer connections list/delete + the **owner-gated grant routes** (`/grants*`) + the **owner-gated issued-key routes** (`/access`, `/keys`, `/keys/{key_id}/revoke`); prefix `/api/v1/agents/{agent_id}/agent-api`
- `backend/app/api/routes/agent_api_public.py` — consumer serving routes (token auth); prefix `/api/v1/agent-api/{agent_id}`. The `consumer_proxy` handler also does the L2 identity verify / strip / inject (see [Caller Identity](#caller-identity--producer-scopes))
- `backend/app/api/routes/agent_api_request_tools.py` — `/agent/api-requests/{list,get,update-status}`, the producer's capability-request tools (env token; see [Capability requests](#capability-requests-routes-and-tools))
- `backend/app/api/routes/credentials.py` — `GET /credentials/{id}/agent-api-connection` (connection detail for the credential page)
- `backend/app/api/main.py` — both agent_api routers registered

### Backend — Services

- `backend/app/services/agent_api/agent_api_service.py` — `AgentApiService` + exception hierarchy; `policy.yaml` `scopes:` parsing + optional edge scope enforcement; `resolve_identity_enabled()`; rate-limit bucket pruning
- `backend/app/services/agent_api/agent_api_token_service.py` — `AgentApiTokenService`; `find_valid_token()` is the single validation path for both token kinds, `validate_token()` adds the `last_used_at` bump (expiry, kill switch, issuer-removed and the rotation-grace lookup live here)
- `backend/app/services/agent_api/agent_api_identity_service.py` (new) — `AgentApiIdentityService`: mints/verifies the L2 `owner_identity_token` JWT, builds the synthetic credentials.json entry, resolves the trusted `X-Cinna-Caller-*` headers (`resolve_caller_headers` for a connection's L2 token, `resolve_caller_headers_for_user` for an external key's bound subject — both share one header-building implementation); exports the header-name constants shared with the proxy
- `backend/app/services/agent_api/agent_api_grant_service.py` (new) — `AgentApiGrantService`: owner-gated grant CRUD, `upsert_grant()` (used by key mint), scope sanitization, scope catalog read, live per-call scope resolution, SecurityEvent audit
- `backend/app/services/agent_api/agent_api_key_status.py` (new) — the one place an issued key's status is computed: `key_status(token, agent, now)`, `is_terminal`, `unavailable_reason_for(status)`, `previous_valid_until`, `key_states_by_credential(session, credential_ids)` (one batched query → `KeyState{token, agent, issuer_email, status}`), `AGENT_API_KEY_ROTATION_GRACE = timedelta(minutes=5)`
- `backend/app/services/agent_api/agent_api_key_service.py` (new) — `AgentApiKeyService`: issued-key issue / access list / soft revoke / rotate / reveal / holder view / spec; see [Issued Keys](#issued-keys-agentapikeyservice) below
- `backend/app/services/environments/adapters/docker_adapter.py` — `get_agent_api_status()`, `get_agent_api_spec()`, `proxy_agent_api()`
- `backend/app/services/environments/environment_lifecycle.py` — `agent_api/` added to `dirs_to_copy`
- `backend/app/services/credentials/credentials_service.py` — `AGENT_ENV_ALLOWED_FIELDS["agent_api"]` + `SENSITIVE_FIELDS["agent_api"]` + `_rewrite_agent_api_urls_for_env()` (swaps the stored public URL host for `AGENT_ENV_BACKEND_URL` on env sync); injects the synthetic `owner_identity_token` block in `prepare_credentials_for_environment()` and documents it in `generate_credentials_readme`; `_shape_agent_api_keys_for_env()` decides which `agent_api` credentials reach an env or device (connections whose producer exists; issued keys only to their recipient's own envs; token-less with `unavailable_reason` when not active); `write_credential_data()` replaces a credential's encrypted payload for callers that own a field the generic update refuses (key rotation); `classify_credential_category()` / `classify_owned_credentials()` fold in `agent_api_kind`; `assert_sharing_allowed()` rejects turning on `allow_sharing`/`allow_template_sharing` for a restricted `agent_api` credential; `update_credential()` carries the stored `token` forward for a bound **external key** when the incoming payload omits it, so the generic Edit dialog (which seeds from `with-data`, no longer carrying `token` for a key) can't blank the credential's only stored copy on a metadata-only save — see [Reveal endpoint](#reveal-endpoint-post-credentialsidagent-api-keyreveal-and-the-with-data-strip)
- `backend/app/core/config.py` — `AGENT_ENV_BACKEND_URL` (container-reachable backend origin; also the env's `BACKEND_URL`); `AGENT_API_IDENTITY_TOKEN_EXPIRE_DAYS` (default `30` — TTL of the L2 identity token)
- `backend/app/models/events/security_event.py` — `AGENT_API_GRANT_CREATED` / `AGENT_API_GRANT_UPDATED` / `AGENT_API_GRANT_DELETED` event-type constants

### Backend — Migrations

| Revision ID | File | What it does |
|-------------|------|-------------|
| `aa11agentapi01` | `aa11agentapi01_add_agent_api_enabled_to_agent.py` | Adds `agent_api_enabled BOOL NOT NULL DEFAULT false` to `agent` |
| `aa22agentapi02` | `aa22agentapi02_add_agent_api_cache_to_environment.py` | Adds `agent_api_spec_parsed` (JSON), `agent_api_spec_fetched_at`, `agent_api_spec_error` (VARCHAR 512), `agent_api_policy_cache` (JSON) to `agent_environment` |
| `aa33agentapi03` | `aa33agentapi03_add_agent_api_token_table.py` | Creates `agent_api_token` table, including the `credential_id` FK (`ON DELETE CASCADE`) + its index (see schema below) |
| `aa44agentapi04` | `aa44agentapi04_add_agent_api_to_credential_type_enum.py` | `ALTER TYPE credentialtype ADD VALUE IF NOT EXISTS 'AGENT_API'` (non-transactional, mirrors prior enum migrations) |

| `c7e2a9f4b1d8` | `c7e2a9f4b1d8_backfill_agent_api_credential_workspace.py` | **Data-only backfill** for Automatic Credentials grouping. Sets `user_workspace_id` on legacy `agent_api` credentials where it is currently `NULL` and the credential is linked to exactly one agent that carries a non-null workspace. Leaves `NULL` when the link is ambiguous (zero links, multiple links, or linked agent is in the default workspace). Downgrade is a no-op. Credentials that were already `NULL` and stay `NULL` appear in the Automatic Credentials section only under the default-workspace / unfiltered view — correct grouping, no data loss. |

| `25a74abc7f4a` | `25a74abc7f4a_add_agent_api_access_grant_table_and_.py` | Creates the `agent_api_access_grant` table (see schema below) with its unique constraint and the `producer_agent_id` / `user_id` indexes, and adds `agent_api_identity_enabled BOOL NOT NULL DEFAULT false` to `agent` (added with a `server_default` to backfill existing rows, then the default is dropped so the model-level `Field(default=False)` is the source of truth). `down_revision = c70a14722869`. Hand-trims an unrelated autogen drift on `cli_device_login_request` (a pre-existing `TIMESTAMP → DateTime` diff not introduced by this change). |

| `e4c1b7d92f08` | `e4c1b7d92f08_add_agent_api_external_keys.py` | **External Keys.** One migration for all four columns: `agent_api_token.kind VARCHAR(20) NOT NULL DEFAULT 'connection'` (`server_default` then dropped, same backfill-then-drop pattern as `25a74abc7f4a`); `agent_api_token.subject_user_id UUID FK → user, ON DELETE CASCADE`, indexed, nullable (NULL for connection tokens); `agent_api_token.expires_at TIMESTAMPTZ`, nullable; `agent.agent_api_external_access_enabled BOOL NOT NULL DEFAULT false` (same server_default-then-drop treatment). `down_revision = 878bc3f6579f` — a clean single head, no branch merge needed. |

| `49c748e2c50a` | `49c748e2c50a_add_agent_api_issued_key_columns.py` | **Issued Keys.** Adds `revoked_at`, `revoked_reason VARCHAR(32)`, `previous_token_hash VARCHAR(64)` (indexed), `previous_token_expires_at`, `rotated_at`, `issuer_saw_value BOOL` to `agent_api_token`; makes `agent_id` and `owner_id` NULLABLE with `ON DELETE SET NULL`. Data: keys issued to someone else move credential ownership to `subject_user_id`, drop issuer-side links and shares, clear `user_workspace_id`, set `issuer_saw_value`; external-key credentials with no `service_uri` get `<slug(producer)>-api`. Downgrade is partial (ownership and slot backfill not reversed; rows with a NULL producer/issuer are deleted). `down_revision = e5a9c3d7f2b4`. |

Chain: `aa11 → aa22 → aa33 → aa44`. These migrations were authored together and never released; `aa33` was edited in place to carry `credential_id` (no separate migration). `c7e2a9f4b1d8` is a later, independent data-only migration. `25a74abc7f4a` is the caller-identity / scopes migration (descends from `c70a14722869`). `e4c1b7d92f08` is the external-keys migration (descends from `878bc3f6579f`). A fresh `alembic upgrade head` yields the current schema.

### Env-Core (inside container)

- `backend/app/env-templates/app_core_base/core/cinna_api/__init__.py` — SDK public surface: `api`, `credentials`, `error`, ergonomic re-exports
- `backend/app/env-templates/app_core_base/core/cinna_api/credentials.py` — fresh-read `credentials.json` accessor. Beyond `get` / `by_type` / `all_by_type` it carries the **slot** helpers: `by_slot(slot)`, `require_slot(slot)` (raises `CredentialMissing`, whose `str()` names the slot and the fix and is written to be relayed verbatim) and `agent_api_session(slot)` → an `AgentApiSession(requests.Session)` pre-loaded with `Authorization: Bearer <token>` plus the `X-Cinna-Caller-Identity` header taken from the env's synthetic `owner_identity` entry, exposing `.base_url` / `.spec_url`. Normal request methods suppress the session headers for non-producer origins; explicit per-request headers remain the caller's responsibility. Redirects away from the producer drop both headers (`rebuild_auth`). Low-level `send(prepare_request(...))` bypasses the initial-request guard, so scripts should use `get` / `post` / `request`. A session keeps its construction-time headers; create it again after a credential or identity refresh. `requests` is imported on first use so the module stays importable without it, and the synthetic `current_user` / `owner_identity_token` entries never satisfy a slot (**needs env rebuild**)
- `backend/app/env-templates/app_core_base/core/cinna_api/caller.py` (new) — request-scoped `caller` dependency + `Caller` dataclass; reads the trusted `X-Cinna-Caller-*` headers (**needs env rebuild**)
- `backend/app/env-templates/app_core_base/core/cinna_api/errors.py` — `error()` structured-error helper
- `backend/app/env-templates/app_core_base/core/cinna_api/supervisor.py` — `AgentApiSupervisor` class + `agent_api_supervisor` singleton
- `backend/app/env-templates/app_core_base/core/cinna_api/discovery.py` — module discovery and FastAPI app construction
- `backend/app/env-templates/app_core_base/core/cinna_api/harvest.py` — import-only spec harvest subprocess entry point (`python -m core.cinna_api.harvest`)
- `backend/app/env-templates/app_core_base/core/cinna_api/serve.py` — `app = FastAPI()` entry point for the uvicorn child
- `backend/app/env-templates/app_core_base/core/server/routes.py` — `GET /agent-api/_status`, `GET /agent-api/openapi.json`, `ANY /agent-api/proxy/{path}`, `POST /environments/{id}/agent-api-reloaded`
- `backend/app/env-templates/app_core_base/core/scripts/scaffold_agent_api.py` — scaffolder that writes a working `orders.py` (incl. `API_TITLE`/`API_DESCRIPTION`/`API_VERSION` example constants) + `policy.yaml` stub
- `backend/app/env-templates/app_core_base/core/prompts/REST_API_BUILDING.md` — the building guide injected into the producer agent (SDK usage, spec-naming constants, policy, stray-file pitfall, scaffolding)

### Frontend

- `frontend/src/components/Agents/AgentRestApiCard.tsx` — producer "Agent REST API" card: enable toggle, error banner (compact summary + Details toggle + Retry), a View Spec + Refresh button row (View Spec opens the spec viewer tab via `openAgentApiSpec()`; Refresh calls `refreshAgentApiStatus` to re-harvest the spec + re-parse policy on demand), and the Connections list (consumer Bot badges + owner email + Disconnect). Hosted by `AgentIntegrationsTab.tsx`. Module helpers `parseHttpStatus()` / `summarizeBootError()` turn a raw `last_error` into the one-line summary.
- `frontend/src/components/Agents/AgentIntegrationsTab.tsx` — renders `AgentRestApiCard`; passes `agentApiIdentityEnabled` into `AgentApiAccessScopesCard`
- `frontend/src/components/Credentials/AgentApiCredentialDetail.tsx` (new) — the `agent_api` credential-detail dispatcher. Resolves the bound token's `kind` via `useAgentApiKeyForCredential` and renders `AgentApiKeyView` for an external key or `AgentApiConnectionView` (+ `CredentialSharing`, no `CredentialTemplateSharing`) for a connection; a loading state avoids flashing the wrong view, and an unresolvable kind shows an explicit error instead of silently defaulting to the connection view.
- `frontend/src/components/Credentials/AgentApiConnectionView.tsx` — **connection**-only detail panel, a single card split into two columns: **left** = editable name/notes form (metadata-only `updateCredential`); **right** = a "Producer" header row (producer rendered via the shared `AgentBadge` — the whole pill is clickable/colour-tinted, not just a label — plus an optional `read-only` badge and a **View Spec** button pushed to the right next to the producer, no raw `base_url` shown) above a compact bordered list of connected consumer agents, each row = `AgentBadge` + the owner's `name · email` (mirrors the A2A access-token list style; no table header). Owner name+email disambiguate identical agent names across bundle installs.
- `frontend/src/components/Credentials/AgentApiKeyView.tsx` — recipient key page (see Frontend Components)
- `frontend/src/components/Credentials/agentApiKeyCopy.ts` (new) — single shared copy source for the "Agent API Key" label and the curl-snippet builder, so the not-yet-finalized picker label stays a one-line change.
- `frontend/src/components/Credentials/agentApiKeyMintHandoff.ts` (new) — in-memory one-shot handoff of the just-minted token value, keyed by credential id, from `AgentApiKeyDialog`'s success handler to `AgentApiKeyView`.
- `frontend/src/routes/agent-api-spec/$agentId.tsx`, `frontend/src/components/Agents/OpenApiSpecViewer.tsx`, `frontend/src/utils/agentApiSpec.ts` — the rendered spec viewer (route + renderer + launch helper). See [spec_viewer_tech.md](spec_viewer_tech.md).
- `frontend/src/components/Credentials/ConnectAgentApiDialog.tsx` — "Connect Agent API"; thin wrapper over the shared `AgentSelectorDialog`, filtered to API-enabled agents. Lives only on the agent's own Credentials tab now (see `AddCredential.tsx` below).
- `frontend/src/components/Credentials/AgentApiKeyDialog.tsx` — "Give API access" form; `initialMode` `key` | `connection` (`AgentApiAccessMode`); `defaultRecipientToMe` (default true) pre-selects the caller as recipient, and the "Issued Credentials" empty-state button passes false so it starts empty. Connection mode calls `connectAgentApi` with `credential_label` and `service_uri` only (no consumer), invalidates `["credentials"]` + `["agentApiConnections", producerId]`, then navigates to the new credential page. Split into `AgentApiAccessModeInfo.tsx` (key vs connection explainer + switch link), `AgentApiKeyFields.tsx`, `AgentApiConnectionFields.tsx`, `AgentApiProducerField.tsx`, `AgentApiKeyIssuedPanel.tsx`. Entry points: the `/credentials` New pills and `AgentApiAccessCard.tsx`'s "Create shareable connection" link; external access gates keys only.
- `frontend/src/components/Credentials/IssuedCredentialsTable.tsx`, `issuedCredentialColumns.tsx`, `issuedCredentials.ts` — the **Issued Credentials** section on `/credentials` (`useIssuedCredentials` over `GET /credentials/issued`; API keys are one of three kinds; revoke through the per-producer revoke route; row opens the producer's integrations; see [Credential Sharing](../agent_credentials/credential_sharing.md#issued-credentials-issued)). `CredentialsEmptySection.tsx` is the shared section empty state.
- `frontend/src/components/Common/AgentSelectorDialog.tsx` — shared agent picker (Bot badge + colour preset) reused by the connect dialog and the key mint dialog. Since the skills work it exports **two** things: `AgentSelectorList` (the picker as a *form field*) and `AgentSelectorDialog` (the picker as a dialog, closing on select). Both render one internal `AgentCloud` — the search box over the colour-preset agent cloud — so the two shapes cannot drift into two ways of choosing an agent. The list takes `mode`: `multi` (default) renders the cloud inline, every agent on screen with the selected pills outlined; `single` renders a **select trigger** carrying the chosen agent's `AgentBadge` (or the placeholder), which opens the cloud in a `Popover` anchored to itself and closes on the choice, with an `X` beside it (under `allowDeselect`) as the only way to empty the field. There is no "Change" button — the trigger *is* how it is changed. A `Popover` and not a nested `Dialog` because the field's hosts are form dialogs (§2 "Disclosure depth"); the alternative it replaced — a plain `SearchableSelect` of names — picked agents by a different vocabulary from every other surface. The dialog's own props omit `mode`: it closes on select, so it is always the multi cloud
- `frontend/src/components/Credentials/AddCredential.tsx` — global "New credential" picker. Offers two `agent_api` entries, "Agent API Key" and "Agent API connection", routed through `credentialTypes.ts`'s `action` (`agent_api_key` / `agent_api_connection`) into `AgentApiKeyDialog` with `initialMode` `key` / `connection`, not the default create-empty-draft flow. The consumer-linking "Connect Agent API" (`ConnectAgentApiDialog`) is not offered here.
- `frontend/src/components/Agents/AgentCredentialsTab.tsx` — per-agent "Connect Agent API" button (passes the consumer agent id) — unchanged, this is where Connect still makes sense
- `frontend/src/components/Credentials/credentialTypes.ts` — two separate concerns for `agent_api`. **Picker:** an "Agent API Key" entry inside the **API & Access** group (`action: "agent_api_key"`, `KeySquare`) — a key is just an API key for external use, so it is an ordinary pill rather than a standalone row above the groups. `action` opts the entry out of the picker's default "create an empty draft, open its detail page" flow, because a key is bound to a producer and a subject user at mint time and so must go through `AgentApiKeyDialog` first (`defaultName` is unused for it). The sibling `agent_api_connection` entry (label "Agent API connection") opens the same dialog in connection mode, minting a consumer-less connection. **Display:** `DISPLAY_ONLY_META` is applied after the groups and therefore wins for rendering, so every `agent_api` credential (key or connection) keeps the one neutral "Agent REST API" badge
- `frontend/src/routes/_layout/credential/$credentialId.tsx` — `agent_api` branch renders `AgentApiCredentialDetail`, which itself picks the key or connection view (see above) and owns whether `CredentialSharing` is shown at all (never for a key — `allow_sharing` is forced off server-side). `CredentialTemplateSharing` is **not rendered** for `agent_api` credentials of either kind — template sharing is meaningless for a credential that has no user-fillable private fields.
- `frontend/src/routes/_layout/credentials.tsx` — partitions the single `["credentials", workspaceFilter, "all-pages"]` query result into two sections: **My Credentials** (`type !== "agent_api"`) and **Automatic Credentials** (`type === "agent_api"`). The Automatic Credentials section is hidden when empty; when visible it shows the same table (`DataTable` + `credentialColumns.tsx`) with a one-line explainer ("Connections created by 'Connect Agent API'. Manage name, notes, and sharing here."). Workspace filter applies automatically because the query is shared and agent_api credentials are now workspace-stamped at connect time.
- `frontend/src/components/Agents/AgentEnvironmentsTab.tsx` — `agent_api_enabled` toggle
- `frontend/src/components/Environment/EnvironmentPanel.tsx` — "Agent API" tab in the workspace file tree

### Tests

- Account CLI access verbs (`/cli/account/agent-api/access|keys|keys/revoke|access/scopes`) are covered by `backend/tests/api/cli/test_account_cli_agent_api_access.py` and documented in [account_cli_workspace_tech.md](../../application/cinna_cli_integration/account_cli_workspace_tech.md).

- `backend/tests/api/agents/agent_api/agents_agent_api_test.py` — 31 scenario-based API tests (see test coverage section below)
- `backend/tests/api/agents/agent_api/agents_agent_api_grants_test.py` — 15 caller-identity + scopes tests (see test coverage section below)

---

## Database Schema

### `agent` table (modified)

| Column | Type | Default | Description |
|--------|------|---------|-------------|
| `agent_api_enabled` | `BOOL NOT NULL` | `false` | Whether the Agent REST API feature is active for this agent |
| `agent_api_identity_enabled` | `BOOL NOT NULL` | `false` | Producer opt-in for **per-user scopes** + optional edge enforcement. Identity *attribution* headers are injected regardless; only `X-Cinna-Caller-Scopes` and edge scope enforcement are gated by this flag |
| `agent_api_external_access_enabled` | `BOOL NOT NULL` | `false` | Producer opt-in for **external keys** (migration `e4c1b7d92f08`). Gates minting (`400` while off) AND is re-checked by the proxy on every call — a live kill switch that stops every issued key at once without deleting any of them or touching connections. **Not** snapshotted into `AgentBundleRevision` (unlike the two flags above) — every bundle install starts with it off. |

### `agent_environment` table (modified)

| Column | Type | Description |
|--------|------|-------------|
| `agent_api_spec_parsed` | `JSON` (nullable) | Cached harvested OpenAPI spec dict; populated on reload notification or on-demand harvest |
| `agent_api_spec_fetched_at` | `TIMESTAMPTZ` (nullable) | When the spec cache was last refreshed |
| `agent_api_spec_error` | `VARCHAR(512)` (nullable) | Last harvest/boot error message; coexists with a previously good spec |
| `agent_api_policy_cache` | `JSON` (nullable) | Parsed `policy.yaml` dict; uses `DEFAULT_POLICY` when absent; `FAIL_CLOSED_POLICY` on parse error |

### `agent_api_token` table (new)

| Column | Type | Notes |
|--------|------|-------|
| `id` | `UUID PK` | |
| `agent_id` | `UUID FK → agent` (nullable) | Producer agent; `ON DELETE SET NULL` — a NULL means `producer_removed` and never matches at the proxy |
| `owner_id` | `UUID FK → user` (nullable) | The **issuer** (producer owner who issued the row). `ON DELETE SET NULL` — NULL means `issuer_removed`; the proxy rejects it. |
| `credential_id` | `UUID FK → credential` (nullable) | The `agent_api` credential this token backs (connection **or** key) — the row **is** a credential's secret in both modes; `ON DELETE CASCADE` (deleting the credential = disconnect / revoke). Nullable only transiently during mint, and for legacy orphan tokens. |
| `token_hash` | `VARCHAR(64)` | SHA256 hex digest of the opaque token; unique indexed |
| `token_prefix` | `VARCHAR(12)` | First 8 chars of the token value, for display |
| `label` | `VARCHAR(255)` (nullable) | Connection or key label |
| `read_only_override` | `BOOL NOT NULL` | `true` forces GET/HEAD-only; may only narrow the policy, never widen |
| `kind` | `VARCHAR(20) NOT NULL` | `"connection"` (default) \| `"external"` — `AgentApiTokenKind`, the single source of truth for which of the two products (plan §2 / [External Keys](#issued-keys-agentapikeyservice)) this row is. Deliberately plain `VARCHAR`, not a Postgres native enum (`ALTER TYPE` is non-transactional). |
| `scopes` | `JSON NOT NULL`, server default `'[]'` | Owner-chosen scope names of a **connection** token (migration `c4e8a2f17b93`; `[]` for existing rows and always for `kind="external"`, whose scopes live on the grant). Read fresh by `validate_token` each call, so an edit applies on the next call. Sanitized by `sanitize_scopes`. |
| `subject_user_id` | `UUID FK → user` (nullable), `ON DELETE CASCADE`, indexed | The **recipient** of an issued key: who it is issued to, who it acts as, and the owner of its credential. `NULL` for connection tokens. Immutable. |
| `expires_at` | `TIMESTAMPTZ` (nullable) | Optional expiry for external keys. `NULL` = never expires (always `NULL` for connection tokens). Checked in `AgentApiTokenService.validate_token` / `is_expired()`; an expired key returns the same `401` as an invalid one. |
| `is_active` | `BOOL NOT NULL` | `false` after an issuer soft-revoke |
| `revoked_at` / `revoked_reason` | `TIMESTAMPTZ` / `VARCHAR(32)` (nullable) | Soft revoke; only `revoked_by_issuer` is ever stored |
| `previous_token_hash` / `previous_token_expires_at` | `VARCHAR(64)` (indexed) / `TIMESTAMPTZ` | Rotation grace: the replaced hash authenticates until the expiry (`AGENT_API_KEY_ROTATION_GRACE`, 5 min); a second rotate replaces it |
| `rotated_at` | `TIMESTAMPTZ` (nullable) | Last rotate |
| `issuer_saw_value` | `BOOL NOT NULL` default `false` | Legacy keys minted to someone else before recipient ownership; cleared by a rotate |
| `last_used_at` | `DATETIME` (nullable) | Bumped on each successful `validate_token()` call — including for a key, but **never** when the call is rejected by the `agent_api_external_access_enabled` kill switch, so a disabled key never reads as "still working" |
| `created_at` | `DATETIME NOT NULL` | |
| `updated_at` | `DATETIME NOT NULL` | |

Indexes: unique on `token_hash`; btree on `agent_id`; btree on `credential_id`; btree on `subject_user_id` (added by `e4c1b7d92f08`).

### `agent_api_access_grant` table (new)

One row per `(producer_agent_id, user_id)` granting a platform user a set of scope names on a producer's API. Carries **no secret** — only scope names.

| Column | Type | Notes |
|--------|------|-------|
| `id` | `UUID PK` | |
| `producer_agent_id` | `UUID FK → agent` | The API-exposing agent (Agent A); `ON DELETE CASCADE`; indexed |
| `user_id` | `UUID FK → user` | The granted cinna-core user; `ON DELETE CASCADE`; indexed |
| `scopes` | `JSON` (list[str]) | Scope names from the producer's `policy.yaml` catalog. Empty list = "known user, no scopes" |
| `created_by` | `UUID FK → user` | The producer owner who created the grant (audit/provenance); `ON DELETE CASCADE` |
| `created_at` | `DATETIME NOT NULL` | |
| `updated_at` | `DATETIME NOT NULL` | |

Constraints: unique `(producer_agent_id, user_id)` (`uq_agent_api_access_grant_producer_user`) — one grant per (producer, user); btree indexes on `producer_agent_id` and `user_id`.

### `agent_api_access_group_grant` table

One row per `(producer_agent_id, group_id)` holding scope names for a user group. Added by migration `be8f767e32ed` (down revision `7896e6f51c03`). Separate from the person table so a read site unaware of groups fails closed.

| Column | Type | Notes |
|--------|------|-------|
| `id` | `UUID PK` | |
| `producer_agent_id` | `UUID FK → agent` | `ON DELETE CASCADE`; indexed |
| `group_id` | `UUID FK → user_group` | `ON DELETE CASCADE`; indexed |
| `scopes` | `JSON` (list[str]) | Empty list allowed |
| `created_by` | `UUID FK → user`, nullable | `SET NULL`, `DEFERRABLE INITIALLY DEFERRED` |
| `created_at`, `updated_at` | `DATETIME` | |

Unique `(producer_agent_id, group_id)` (`uq_agent_api_access_group_grant_producer_group`).

### `credential` table (enum modified)

`CredentialType` PostgreSQL native enum extended with `'AGENT_API'`. The `credential_data` (encrypted) shape for this type: `{ base_url, token, spec_url, label, producer_agent_id }`.

> The L2 `owner_identity_token` is **not** a `CredentialType` and has **no DB row** — it is a synthetic, host-computed credentials.json entry (`id="owner_identity"`, `type="owner_identity_token"`), mirroring `current_user`. See [Caller Identity](#caller-identity--producer-scopes).

---

## Credential Pipeline

### `AGENT_ENV_ALLOWED_FIELDS["agent_api"]`

`["base_url", "spec_url", "token", "label", "producer_agent_id", "improvement_requests_url"]` — all six fields are synced into `credentials.json`, but only for a **connection** credential. The consumer's code needs `token` to authenticate and `base_url` to call the proxy.

**Issued keys reach only their recipient's environments.** `CredentialsService._shape_agent_api_keys_for_env(session, credentials, env_owner_id, for_desktop)` runs before the whitelist filter (it replaced `_drop_external_agent_api_keys`). Connections are kept when bound to a `kind="connection"` token whose producer still exists. An issued key is kept only when `credential.owner_id == token.subject_user_id == env_owner_id`; otherwise it is dropped. An **active** key ships as-is; a **non-active** key ships **token-less**: `credential_data` is cut to `UNAVAILABLE_AGENT_API_KEY_FIELDS` (`base_url`, `spec_url`, `label`, `producer_agent_id`) and the entry gains `unavailable_reason` (`key_revoked` | `key_expired` | `key_paused`, from `unavailable_reason_for`) and `key_status` (detail), both top-level (outside `credential_data`). With `for_desktop=True`, key URLs are recomputed from the public origin (`AgentApiTokenService.build_base_url`, never `AGENT_ENV_BACKEND_URL`); with no producer left the stored URLs stay. Issued-key entries carry an internal marker so `prepare_credentials_for_environment` does not count them as a connection: **a key never triggers the `owner_identity` block** (`has_agent_api_cred` is connections only, and never on the Desktop path). The container-network URL rewrite (`_rewrite_agent_api_urls_for_env`) applies to key entries in cloud envs like to connections; the Desktop path skips it and uses the public origin.

It fails closed: if the token/owner/state lookup raises, **every** `agent_api` credential in the batch is dropped; orphans (no bound token) are dropped. Producer-side changes that alter every key's status without writing a row (producer deleted, API or external access toggled) call `AgentApiKeyService.resync_issued_key_credentials` to touch `updated_at` and re-sync the recipients' envs.

### `SENSITIVE_FIELDS["agent_api"]`

`["token"]` — the proxy token is redacted (`***REDACTED***`) when the platform writes `README.md` / credential summaries injected into the agent's building prompt. `base_url` and `spec_url` are shown in clear (they are safe to display; the consumer needs to know where to call). An active issued key reaches the recipient's own containers with its token (redacted in the README); a non-active one has no token.

### Sharing ban for issued keys (`assert_sharing_allowed`)

`CredentialsService.assert_sharing_allowed(session, credential)` is a no-op for every credential type except `agent_api`, where it raises `ValueError` if the credential is **restricted** (`AgentApiTokenService.is_restricted_agent_api_credential` — `kind == "external"` or no bound token at all) and the caller is trying to turn on `allow_sharing` or `allow_template_sharing`. `CredentialShareService.share_credential` calls it before creating a share, so both distribution channels are covered. A key's `allow_sharing` is additionally forced `False` at creation time (`AgentApiKeyService.create_key`) — the check here is the backstop against turning it on afterwards. Sharing an identity-bound key would mean "here, act as user X"; cross-user access to a producer is what the `agent_api_access_grant` scope grant is for.

### Reveal endpoint (`POST /credentials/{id}/agent-api-key/reveal`) and the `with-data` strip

`GET /credentials/{id}/with-data` (`backend/app/api/routes/credentials.py`) is the reveal path for every credential type **except a bound `agent_api` external key**. For a key, the route calls `AgentApiKeyService.is_external_key_credential(session, credential_id, credential_type=...)` (the `credential_type` argument short-circuits to `False` — no query — for every non-`agent_api` credential) and, when true, strips `token` out of the returned `credential_data` before responding. It writes **no** audit event on this path: `with-data` fires on every detail-page open, so auditing there would record "page opened," not "secret revealed."

The **only** path that returns a key's value after mint is `POST /credentials/{id}/agent-api-key/reveal` → `AgentApiKeyService.reveal_external_key(session, credential_id, user_id)`. It decrypts the credential, returns the stored `token`, and writes exactly **one** `severity="high"` `SecurityEvent` (`AGENT_API_EXTERNAL_KEY_REVEALED`, details `{key_id, subject_user_id, token_prefix}` — never the value or its hash) per call. Gating: `404` when the credential does not exist or the caller is not its owner — **credential owner (the recipient) only, no superuser bypass** — no existence leak, and the issuer cannot read a key issued to someone else; `409` when the key is in a terminal status; `400` when the credential is real but is not a bound external key (a connection, whose token is machine-only and never reachable this way, or a key whose stored value is empty — e.g. edited before this guard existed — which must be revoked and re-issued instead).

The consistency axis for this gate is `CredentialsService.get_credential_with_data` — also hard owner-only — the endpoint this route replaces; honouring a superuser bypass here would silently widen who can read another user's secret as a side effect of the refactor. This is a deliberate asymmetry with `revoke_key` (which does keep its `is_superuser` bypass — see [External Keys](#issued-keys-agentapikeyservice) below): revoke is containment, which a platform admin plausibly needs, while reveal is disclosure, which they do not — an admin who suspects a key is compromised should kill it, not read it. Do not "fix" this into matching revoke; the asymmetry is the point.

The audit write itself is best-effort (never raises), but resolution failures upstream of it (no bound token, empty stored value) *do* raise, since the return value is the point of the call, unlike the old best-effort hook this endpoint replaced.

Connections never reach either branch specially — `with-data` never returned their token in the first place (only `base_url`/`spec_url`/etc. are meaningful there), and they have no reveal route. The frontend keeps a key's value masked behind an explicit "Reveal" click (or a one-time auto-reveal right after minting, read from the `POST /keys` response body, never re-fetched from the reveal endpoint) rather than fetching/showing it eagerly, so the audit trail reflects real look-at-the-value moments, not incidental page loads.

### URL rewrite on env sync (`_rewrite_agent_api_urls_for_env`)

The credential **stores** the public proxy URL (`{FRONTEND_HOST}/api/v1/agent-api/{id}`, built by `AgentApiTokenService.build_base_url`) so the UI shows a human-clickable address. But a consumer agent reads `base_url` from `credentials.json` and calls it **from inside its Docker container**, where the public host is not the backend — `http://localhost:5173` (local dev) resolves to the container itself, and the public domain may not be routable from the agent network.

`prepare_credentials_for_environment` therefore rewrites `agent_api` `base_url`/`spec_url` **before filtering**: it swaps only the scheme+host (netloc) to `settings.AGENT_ENV_BACKEND_URL` (the same value injected as `BACKEND_URL` into the env's `.env`), preserving the `/api/v1/agent-api/{id}[/openapi.json]` path. The rewrite happens only on the env-synced copy (and the matching README) — the stored credential and the credential detail UI keep the public URL. Both write paths (initial env creation in `environment_lifecycle.py` and `sync_credentials_to_agent_environments`) flow through `prepare_credentials_for_environment`, so every `credentials.json` write is covered.

`AGENT_ENV_BACKEND_URL` (config.py, default `http://backend:8000`) is the single source of truth for the container-reachable backend origin, used both here and as the env's `BACKEND_URL`.

---

## API Routes

### Owner Preview (`backend/app/api/routes/agent_api.py`)

Prefix: `/api/v1/agents/{agent_id}/agent-api`; requires authenticated owner (or superuser).

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/_status` | Build/run status. Never spawns the serving child. Works regardless of `agent_api_enabled` (reports `disabled`). |
| `POST` | `/_refresh` | Force an import-only re-harvest (`get_spec(force_refresh=True)` + `load_policy(force_refresh=True)`) and return the updated status. Refreshes the cached spec **and** re-parses `policy.yaml`, and, because `harvest_spec` ignores a stale `_boot_error`, a previous error no longer blocks it; a successful harvest clears the error. **Wake-on-refresh:** when the producer env is not running, the handler first attempts to wake it via `resolve_running_producer_env` (same cold-start machinery used by the consumer proxy: kicks `EnvironmentService.activate_environment`, then blocks up to `ACTIVATION_WAIT_SECONDS` via `_wait_for_running_env`). The re-harvest runs only once the env reaches `running`. On a successful wake, `update_last_activity` is bumped so the newly-woken env is not immediately re-suspended. The whole wake attempt is wrapped in `try/except AgentApiError` — best-effort, never raises; the returned `state` reflects reality (see **State semantics** below). No route signature or response-model change; no client regeneration was needed. Drives the producer card's **Refresh** and **Retry** buttons. |
| `GET` | `/openapi.json` | Harvested spec from cache, or import-only harvest. Requires `agent_api_enabled`. |
| `ANY` | `/proxy/{path:path}` | Full HTTP passthrough for owner testing. Requires running env. No policy enforcement (owner-only). Excluded from OpenAPI schema. |
| `POST` | `/connect` | "Connect Agent API" helper — mints token + creates connection credential + optional consumer link. Returns `ConnectAgentApiResponse`. |
| `GET` | `/connections` | List the connections (consumers) of this producer. Returns `AgentApiProducerConnections`. |
| `DELETE` | `/connections/{token_id}` | Disconnect — deletes the connection credential (cascade-deletes the token) or an orphaned token directly. |
| `PUT` | `/connections/{credential_id}/scopes` | Replace a connection's scopes. Body `AgentApiConnectionScopesUpdate {scopes}` (required, max 100 items, `[]` clears); returns `AgentApiConnectionScopesPublic` (`credential_id`, `producer_agent_id`, `token_id`, `scopes`). Producer owner or superuser only, via `AgentApiTokenService.update_connection_scopes`. Coded errors `{"detail": {"code", "message"}}` (`_handle_token_error` uses `AgentApiTokenError.http_detail`): `unknown_scope` 400, `not_a_connection` 400, `not_owner` 403 (credential holder, not producer owner), `not_found` 404, `producer_removed` 409. Not a `/credentials` path, so the CLI `api` escape hatch reaches it. Frontend: `AgentApiConnectionScopesDialog`. |
| `GET` | `/grants/scope-catalog` | Available scopes the producer declared in `policy.yaml`, projected to `{name, description}` for the picker. Graceful empty catalog. Returns `AgentApiScopeCatalog`. |
| `GET` | `/grants` | List per-user access grants for this producer. Each grant resolves the granted user's `{id, email, full_name}`. Returns `AgentApiAccessGrantsPublic` (`count` = page size = list length). |
| `POST` | `/grants` | Create a grant for `(producer, body.user_id)`. 404 if the granted user does not exist; 409 if a grant for that user already exists. Returns `AgentApiAccessGrantPublic`. |
| `PUT` | `/grants/{grant_id}` | Update a grant's `scopes` (identity is immutable). Takes effect on the next call. Returns `AgentApiAccessGrantPublic`. |
| `DELETE` | `/grants/{grant_id}` | Remove a grant. Takes effect on the next call. Returns `Message`. |
| `GET` | `/group-grants` | List group scope grants (`AgentApiAccessGroupGrantsPublic`; each with group `name` and active `member_count`). |
| `POST` | `/group-grants` | Body `{group_id, scopes}`. 404 unknown group, 409 duplicate. |
| `PUT` | `/group-grants/{grant_id}` | Update `scopes`; 404 if the grant belongs to another producer. |
| `DELETE` | `/group-grants/{grant_id}` | Remove. Next-call effect. |
| `POST` | `/keys` | Issue a key. Body `AgentApiKeyCreate` (`label?`, `issued_to_user_id?` default issuer, `service_uri?` default `<slug>-api`, `scopes?`, `read_only_override`, `expires_in_days?`). `400` unless both `agent_api_enabled` and `agent_api_external_access_enabled` are on; `404` unknown recipient. `scopes` (when given) upserts the `(producer, recipient)` grant. Returns `AgentApiKeyCreated`: public `base_url`/`spec_url` and `token` **only on a self-issue** (`null` otherwise). |
| `GET` | `/access` | The producer's API access list grouped by person: grant (`grant_id`, `scopes`) plus every key (terminal keys included) with `status`, `linked_agent_count`, never a value or agent names, plus `external_access_enabled` and `identity_enabled`. Returns `AgentApiAccessList`. Replaces `GET /keys`. |
| `POST` | `/keys/{key_id}/revoke` | **Soft** revoke, idempotent: sets `is_active=false`, `revoked_at`, `revoked_reason="revoked_by_issuer"`, closes the rotation grace, touches the credential and re-syncs the recipient's envs. The credential and the `(producer, recipient)` grant are left alone. Returns `AgentApiKeyPublic`. Replaces `DELETE /keys/{key_id}` (removed, no shim). |

All `/grants*`, `/access` and `/keys*` routes are **owner-gated** via `AgentApiService.resolve_agent_only` (404 — no existence leak — for a non-owner or missing agent; superuser bypasses ownership). There are **no** token-CRUD routes for **connections**; connection tokens are created only via `/connect` and removed only via `/connections/{token_id}` (or by deleting the credential). Issued keys have their own routes since a key is handed to a person.

### Credential Connection Detail & Key Recipient Routes (`backend/app/api/routes/credentials.py`)

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/credentials/issued` | The Issued Credentials list; its `agent_api_key` rows come from `AgentApiKeyService.list_issued_to_others` (keyed on `owner_id`=issuer; `kind=external`; self-issued excluded; `scopes` null with no grant row, holder null if the account is gone). Shared route, params, response and ordering are documented in [Credential Sharing (tech)](../agent_credentials/credential_sharing_tech.md). Replaces `GET /credentials/issued-keys` and `IssuedAgentApiKeysPublic`. |
| `GET` | `/credentials/{id}/agent-api-connection` | Connection detail for an `agent_api` credential: producer agent (`producer_agent_name` + `producer_ui_color_preset` for the `AgentBadge`), `base_url`/`spec_url`, `read_only`, and linked consumer agents (with `ui_color_preset`, `owner_name`, and `owner_email`). Returns `AgentApiConnectionInfo`. Owner-only (404 on non-owner). |
| `GET` | `/credentials/{id}/agent-api-key` | The **recipient's** view of an issued key: `AgentApiKeyHolderInfo` (`status`, `service_uri`, producer, issuer, scopes, `read_only`, `expires_at`, `last_used_at`, `rotated_at`, `previous_valid_until`, `issuer_saw_value`, public `base_url`/`spec_url`, linked agents). Credential owner only (404 otherwise). |
| `POST` | `/credentials/{id}/agent-api-key/rotate` | Rotate in place (recipient only). `AgentApiKeyService.rotate_key`: new value written through `update_credential`, previous hash valid 5 min, `409` on a terminal status, `400` not a key, `404` not the owner. Returns `AgentApiKeyRotateResponse {token, token_prefix, previous_valid_until}`. Audits `AGENT_API_EXTERNAL_KEY_ROTATED`. |
| `GET` | `/credentials/{id}/agent-api-key/spec` | The producer's OpenAPI spec for the recipient (`expose_spec` honoured). Owner only; `409` unless the key is active; `502` on transport failure. |
| `POST` | `/credentials/{id}/agent-api-key/reveal` | Reveal an **issued key**'s value. `AgentApiKeyService.reveal_external_key()`; **credential owner (recipient) only, `409` on a terminal status** (404 no-leak — a non-owner superuser gets the same 404 as anyone else, no bypass), `400` for a non-key credential (a connection, or a key with no stored value). Returns `AgentApiKeyRevealResponse {token}`. Writes exactly one `AGENT_API_EXTERNAL_KEY_REVEALED` `SecurityEvent` per call. The **only** path that returns a key's value after mint. |

### Consumer Serving (`backend/app/api/routes/agent_api_public.py`)

Prefix: `/api/v1/agent-api/{agent_id}`; token auth via `Authorization: Bearer <token>`.

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/openapi.json` | Spec passthrough; subject to `expose_spec` in policy. `403` when `expose_spec=false`. |
| `ANY` | `/{path:path}` | Full HTTP passthrough: validate token → enforce policy → compute request-loop headers → keep-alive → auto-activate producer env → adapter proxy. Excluded from OpenAPI schema. |

| `POST` | `/_cinna/improvement-requests` | Capability request, caller side (identified callers; 413/422/429). See [Capability requests](#capability-requests-routes-and-tools). |
| `GET` | `/_cinna/improvement-requests` | The caller's own capability requests (≤ 50). |
| `ANY` | `/_cinna`, `/_cinna/{rest:path}` | Reserved prefix: 404/405 after token validation; never forwarded, never wakes the env. |

The `_cinna` routes are registered above the `{path:path}` passthrough. The capability-request pair appears in `frontend/openapi.json` (the body is read raw, so the request schema is injected through `openapi_extra`); the reserved catch-alls are `include_in_schema=False`.

Agent disabled or not found → `404` (no existence leak). Invalid/revoked/expired token, or an external key while `agent_api_external_access_enabled=false` → `401` (all indistinguishable from the caller's point of view — see `_validate_token_or_401` / `AgentApiTokenService.validate_token`). A rejected external-key call never bumps `last_used_at`.

---

## Services and Key Methods

### `AgentApiService` (`backend/app/services/agent_api/agent_api_service.py`)

**Environment resolution:**
- `resolve_producer_environment(session, agent_id, user_id, is_superuser, require_agent_api_enabled)` — delegates to `WebappService.resolve_agent_environment()` verbatim (same env-selection rule, stable across blue-green swap/rebuild), then re-checks `agent_api_enabled`. Raises `AgentApiNotFoundError` (404), `AgentApiDisabledError` (400), `AgentApiNotRunningError` (503).
- `resolve_agent_only(session, agent_id, user_id, is_superuser)` — resolves + ownership-checks the agent without requiring a running env. Used by `_status`.
- `resolve_running_producer_env(session, agent)` — resolves on behalf of the producer owner. **Fast path:** env running → return it. **Cold path:** env suspended/stopped/mid-activation → kick off activation and **block up to `ACTIVATION_WAIT_SECONDS` (10s)** for the container to come up, then return the now-running env so the call is forwarded (the consumer's first call after idle just takes a little longer; subsequent calls hit the fast path). Raises `AgentApiNotRunningError` (503) only when activation errors or the env is still not running after the grace window (consumer retries — by then the env is typically up).
- `_wait_for_running_env(session, environment_id)` — polls the env status every `ACTIVATION_POLL_INTERVAL` (0.5s) until `running`. Each poll reads through a **short-lived `create_session()`** (fresh session per iteration) — this releases the connection before each `asyncio.sleep` (so concurrent cold starts can't pin/starve the pool) and observes the background activation task's commits (it runs in its own session). Mirrors `SessionService._wait_for_environment_ready`. Status is checked once *before* the first sleep, so an already-ready env returns with no polling delay; on success the env is re-read + `refresh`ed into the request `session` for the caller. Raises `AgentApiNotRunningError` (503) on `error` status or when the 10s budget elapses.
- `authorize_consumer_request(session, agent, token, method, path, body_size, incoming_headers, caller_scopes=None)` → `(environment, hop_headers)` — orchestrates: load cached policy → enforce it (passing `caller_scopes` and `resolve_identity_enabled(agent, token)` through to `enforce_policy` for the optional edge scope check) → compute request-loop headers → resolve + auto-activate-and-wait for env. Policy enforcement runs BEFORE env resolution so a 405/413/429/403 never wakes a suspended env.

**Status and spec:**
- `get_status(session, agent, environment)` → `dict` — reports `state`, spec availability, last error, policy summary, and `spec_fetched_at` (ISO timestamp of the last successful harvest, from `agent_api_spec_fetched_at`). `state` tracks the *serving child's* current health (see **State semantics** below) while `spec_fetched_at` dates the *cached spec* — the two are reported separately so a stale spec is visible instead of masquerading as current. Never spawns the serving child.
- `get_spec(session, environment, force_refresh)` → `dict` — serves from `agent_api_spec_parsed` cache when present; otherwise calls `adapter.get_agent_api_spec()` (import-only harvest via env-core, no child spawn). Caches result. Raises if env not running and cache is cold.
- `cache_spec(session, environment, spec)` — persists spec + clears prior error.
- `refresh_spec_cache(environment_id)` — async class method called on the env-core reload notification, by `handle_environment_activated` and by the capability-request completion refresh; re-harvests + re-caches spec + policy; emits `AGENT_API_STATUS_CHANGED` event. Skips an env that is not `running` (never wakes it). Best-effort, never raises.
- `handle_environment_activated(event_data)` — static async `ENVIRONMENT_ACTIVATED` handler (registered in the `backend/app/main.py` lifespan; the event fires on env start / activate / rebuild / status repair). Reads `meta.environment_id`, returns unless the agent has `agent_api_enabled`, then awaits `refresh_spec_cache`. Exists because env-core's startup notify can land before the status flips to `running`. Best-effort, never raises.
- Capability-request completion: `ImprovementRequestService.update_status` calls `_schedule_producer_spec_refresh` when status becomes `completed` and `kind == agent_api`; it schedules `refresh_spec_cache(target.active_environment_id)` via `create_task_with_error_logging` (fire-and-forget, after `IMPROVEMENT_REQUEST_UPDATED` is emitted, no `agent_api_enabled` gate, fires on every set-to-completed). It does not guarantee a fresh spec when the status event reaches clients, and a Mutagen sync may not have flushed yet.

**Keep-alive and activation:**
- `update_last_activity(session, environment)` — bumps `last_activity_at` so the suspension scheduler respects active API consumers, exactly like the webapp.
- `keep_alive_while_streaming(environment_id, stream, still_allowed)` — wraps the response stream in both proxy routes. Data that is still flowing rechecks the caller and calls `update_last_activity` again at most once per `STREAM_ACTIVITY_INTERVAL_SECONDS` (60s), in a worker thread with its own short session; chunks are never held back for it. A refused caller is not bumped for and the stream is aborted at the next chunk by raising `AgentApiStreamRevokedError` (one info log line), so the server drops the connection and the client sees an incomplete body, not a finished one; a check that errors leaves it running.
- `owner_still_allowed` / `consumer_still_allowed` — what that recheck asks: the API toggle plus agent access and an unrevoked sign-in (owner), or the presented key and the endpoint's scopes (consumer). The expiry of the sign-in or identity JWT does not end a stream. The recheck records no use and is not rate limited.
- `auto_activate_if_wakeable(session, agent, environment)` → `dict` — kicks off activation for an env in any `WAKEABLE_ENV_STATUSES` (`"suspended"`, `"stopped"`) via `EnvironmentService.activate_environment()` (which internally starts the container for both cases); returns `{status: activating|running|error, message}`. `creating`/`starting`/`activating` report `activating` without re-kicking; any other status reports `error`.

**Policy:**
- `load_policy(session, environment, force_refresh)` → `dict` — fetches `agent_api/policy.yaml` via the adapter, parses it, caches on `agent_api_policy_cache`. Missing file → `DEFAULT_POLICY`. Parse error → `FAIL_CLOSED_POLICY` (deny-all).
- `get_effective_policy(session, agent)` → `dict` — returns `agent_api_policy_cache` from the active env row, or `DEFAULT_POLICY` if not yet cached.
- `enforce_policy(policy, method, path, body_size, token, hop_depth=0, caller_scopes=None, identity_enabled=False)` — raises `AgentApiPolicyError` (405/413/429/403). Token `read_only_override` may only narrow. Rate limit is per-token, with the limit taken from the producer's `policy.yaml`. `caller_scopes` + `identity_enabled` drive the optional edge scope enforcement (`_enforce_scopes`, see [`policy.yaml` scopes catalog](#policyyaml-scopes-catalog--edge-enforcement)).
- `parse_policy(raw)` — pure function; merges parsed YAML over `DEFAULT_POLICY`; `FAIL_CLOSED_POLICY` on error.
- `resolve_identity_enabled(agent, token)` → `bool` — **the one expression (plan D3)** both scope injection and edge enforcement read: `bool(agent.agent_api_identity_enabled) or token.kind == "external"`. The producer's opt-in means "attribute and scope my *anonymous connection* callers"; an external key's identity was deliberately assigned by the owner at mint time, so it is self-evidently intentional and enables scopes on its own, independent of the connection-facing flag.

**Request-loop protection:**
- `next_hop_headers(incoming_headers)` → `dict` — computes the `x-cinna-agent-api-deadline-ms` (shrinks by `HOP_DEADLINE_SHRINK_MS=1000ms` per hop) and `x-cinna-agent-api-hop-depth` (increments) headers to forward downstream. Raises `AgentApiPolicyError` (403) if budget exhausted or depth exceeds `MAX_HOP_DEPTH=4`.
- `incoming_hop_depth(incoming_headers)` → `int` — extracts current depth from headers.

**Rate-limit state (plan D11):**
- `_rate_limit_hits: dict[uuid.UUID, list[float]]` — an in-module dict keyed by `token.id`, one sliding-window bucket per token (connection **and** external key share the same dict — key rows grow the same key-space a connection token did). Written only on the request path in `_enforce_rate_limit`.
- `_prune_rate_limit_state(now)` — drops buckets whose most recent hit is older than `_RATE_LIMIT_ENTRY_TTL`; runs at most once per `_RATE_LIMIT_PRUNE_INTERVAL` (amortised to near-zero cost), called at the top of `_enforce_rate_limit` before any early return so a producer that removes `rate_limit` from `policy.yaml` doesn't leave its accumulated buckets in memory forever. Fixes the leak that external keys would otherwise make worse (revoked connections and expired/revoked keys used to accumulate dead entries for the life of the process).
- **Per-worker limit is NOT exact — documented, not fixed (plan D11).** `_rate_limit_hits` is a plain process-local dict, not a shared store. Under N gunicorn workers, each worker enforces the configured `rate_limit` independently against its own slice of traffic, so the **effective** aggregate limit across the fleet is **N × the configured `rate_limit`**, not the configured value itself. This is an accepted trade-off (a shared store — e.g. Redis — is explicitly out of scope for this feature) and must not be assumed to be a hard per-token ceiling when reasoning about abuse scenarios or capacity planning.

**Exception hierarchy:**
- `AgentApiError(message, status_code)` — base
- `AgentApiNotFoundError` → 404
- `AgentApiDisabledError` → 400
- `AgentApiNotRunningError` → 503
- `AgentApiAuthError` → 401
- `AgentApiPolicyError(message, status_code, retry_after)` — 405/413/429/403

**Constants:**
- `DEADLINE_HEADER = "x-cinna-agent-api-deadline-ms"`
- `HOP_DEPTH_HEADER = "x-cinna-agent-api-hop-depth"`
- `MAX_HOP_DEPTH = 4`
- `DEFAULT_DEADLINE_MS = 60_000`
- `HOP_DEADLINE_SHRINK_MS = 1_000`
- `ACTIVATION_WAIT_SECONDS = 10.0` — cold-start grace window: how long a consumer request blocks waiting for a suspended/stopped producer env to come up before returning 503
- `ACTIVATION_POLL_INTERVAL = 0.5` — env-status re-check cadence during the cold-start wait
- `WAKEABLE_ENV_STATUSES = ("suspended", "stopped")` — env statuses a consumer request will auto-activate
- `DEFAULT_POLICY` — `{read_only: true, auth: required, max_body_bytes: 10MB, rate_limit: "60/min", expose_spec: true, allowed_paths: ["*"]}`
- `FAIL_CLOSED_POLICY` — deny-all (`allowed_methods: []`, `rate_limit: "0/min"`, `expose_spec: false`, `allowed_paths: []`)

### `AgentApiTokenService` (`backend/app/services/agent_api/agent_api_token_service.py`)

- `build_base_url(agent_id)` → absolute consumer-facing proxy URL (`{FRONTEND_HOST}/api/v1/agent-api/{agent_id}`)
- `build_spec_url(agent_id)` → `{base_url}/openapi.json`
- `create_token(session, agent_id, user_id, data, is_superuser)` → `AgentApiTokenCreated` — internal mint for a **connection** token: `secrets.token_urlsafe(32)` value, SHA256 hash, 8-char prefix; `kind` defaults to `"connection"`, never expires. Called only by `connect_agent_api` (not exposed via a route). External-key minting is a separate code path — see `AgentApiKeyService.create_key` below.
- `validate_token(session, agent_id, token_value, external_access_enabled=True)` → `AgentApiToken | None` — **the single validation path for both token kinds.** Lookup matches `token_hash == h` **or** (`previous_token_hash == h` and `previous_token_expires_at > now`, the rotation grace); `agent_id == agent_id` never matches a NULL producer. Then: inactive → `None`; expired → `None`; for `kind == "external"`: `owner_id is None` (issuer removed) or `external_access_enabled` false → `None` (kill switch, checked per call). Otherwise bumps `last_used_at`. Every rejection lives here so none can bump `last_used_at`. `external_access_enabled` is `agent.agent_api_external_access_enabled`, passed in by the proxy.
- `is_expired(token, now=None)` → `bool` — `token.expires_at is not None and expires_at <= now`. Always `False` for a connection token (`expires_at` is always `NULL`). Tolerates a naive `datetime` (read as UTC) so a value that round-trips through a driver or test fixture never raises.
- `connect_agent_api(session, producer_agent_id, user_id, data, is_superuser)` → `ConnectAgentApiResponse` — mints token + creates the `agent_api` credential stamped with `user_workspace_id` (see workspace derivation rule below) + back-fills `token.credential_id` so the token is bound to the credential (cascade) + optionally links the credential to a consumer agent. Raises `AgentApiTokenError(400)` if `agent_api_enabled=false`.

  **Workspace derivation rule (consumer-first):** the `user_workspace_id` on the created credential is derived as follows: (1) if `data.consumer_agent_id` is provided, use the consumer agent's `user_workspace_id`; (2) otherwise (a consumer-less connect, e.g. from the global picker) use the producer agent's `user_workspace_id`; (3) if neither agent has a workspace, the credential's `user_workspace_id` stays `NULL` (default workspace, unchanged from pre-feature behaviour). The credential is created with `allow_sharing=False` — the owner enables sharing explicitly afterwards.

  **Consumer agent ownership validated up front:** when `data.consumer_agent_id` is provided, the service immediately looks it up (`session.get(Agent, consumer_agent_id)`). If the agent does not exist it raises `AgentApiTokenError(404, "Consumer agent not found")`; if it exists but the caller does not own it (and is not superuser) it raises `AgentApiTokenError(403, "You do not own the consumer agent")`. This check runs **before** any token or credential is minted, so a rejected request leaves no orphaned credential behind.
- `get_connection_info(session, credential_id, user_id, is_superuser)` → `AgentApiConnectionInfo` — decrypts the credential, resolves the producer agent name + `producer_ui_color_preset` (so the frontend renders the producer with the same `AgentBadge` as any other agent), reads `read_only` from the bound token, and lists linked consumer agents (via `_build_connected_agent`, with `ui_color_preset`, `owner_name`, and `owner_email`). Owner-only (404 otherwise). Drives the credential detail page.
- `list_producer_connections(session, agent_id, user_id, is_superuser)` → `list[AgentApiProducerConnection]` — one entry per token on this producer, each with its credential name + linked consumer agents (via `_build_connected_agent`, with `ui_color_preset`, `owner_name`, and `owner_email`). Drives the producer card's Connections list.
- `list_connected_producers(session, consumer_agent_id, user_id, is_superuser)` → `list[ConnectedProducerRow]` — the inverse direction of `list_producer_connections`: walks the **consumer** install's linked `agent_api` credentials to find the producers it calls. For each credential, decrypts only `producer_agent_id` (the token value is never read), resolves the producer `Agent` row, dedupes by `producer_agent_id`, and annotates `identity_enabled` (`producer.agent_api_identity_enabled`), `can_manage` (`is_superuser or producer.owner_id == user_id`), and `owner_email`. Returns only producers with `identity_enabled=True`; skips dangling or malformed credentials (logs, never raises). Read-only. Powers [Agent Bundles — Permissions management](../agent_bundles/agent_bundles.md#managing-permissions-across-bundle-access-and-producer-scopes-publisher) via `BundlePermissionsService.build_overview` (see `docs/agents/agent_bundles/agent_bundles_tech.md`).
- `_build_connected_agent(session, agent)` → `AgentApiConnectedAgent` — shared projection helper that resolves the agent owner's name + email (`session.get(User, agent.owner_id)` → `full_name`/`email`) so identical agent names stay distinguishable in the UI. Used by both retrieval methods above.
- `update_connection_scopes(session, agent_id, credential_id, user, scopes)` → `AgentApiConnectionScopesPublic` — visibility first (superuser, credential holder via `CredentialShareService.can_user_access_credential`, or producer owner; else 404), then `not_a_connection`, `producer_removed`, agent mismatch (404), `not_owner`, then `_validate_connection_scopes` (sanitize, strict check against `AgentApiGrantService.declared_scope_names`; `unknown_scope` lists the names). A list equal to the stored one returns without a write or event. Otherwise stores `token.scopes` and emits `AGENT_API_CONNECTION_SCOPES_UPDATED` (severity medium; details `producer_agent_id`, `credential_id`, `token_prefix`, `scopes_before`, `scopes_after`). `create_token` / `connect_agent_api` take `data.scopes` and validate before minting (a 400 leaves no token or credential). `get_connection_info` adds `connection_scopes` and `can_edit_scopes` (owner of producer or superuser); `list_producer_connections` rows add `connection_scopes`. `AgentApiTokenError.http_detail` is the coded detail or the plain message.
- `delete_producer_connection(session, agent_id, token_id, user_id, is_superuser)` — disconnect: deletes the bound credential via `CredentialsService.delete_credential` (cascade-deletes the token + triggers the credential-removed sync), or deletes an orphaned token directly. Owner-only. **Connections only** (`kind == "connection"`) — a matching key row raises `AgentApiTokenNotFoundError`, keeping the two disconnect/revoke surfaces disjoint.
- `_verify_agent_ownership(session, agent_id, user_id, is_superuser)` — returns agent or raises `AgentApiTokenNotFoundError` (404, no existence leak).
- `get_kinds_by_credential(session, credential_ids)` → `dict[UUID, str]` — batched (one query) `credential_id → AgentApiToken.kind` map for a page of credentials; a credential with no bound token is simply absent (callers treat that as legacy `"connection"`).
- `get_kind_for_credential(session, credential_id)` → `str | None` — single-credential convenience wrapper over the above.
- `is_restricted_agent_api_credential(session, credential_id)` → `bool` — the single predicate behind both **security** rules for `agent_api` credentials (the tab-split cosmetic rule is separate — see `classify_credential_category`): `True` when `kind == "external"` **or** the credential has no bound token row at all (an orphan is fail-closed too, since the platform can no longer tell which mode it was). Backs `assert_sharing_allowed` and `_drop_external_agent_api_keys`.

### Issued Keys (`AgentApiKeyService`)

`backend/app/services/agent_api/agent_api_key_service.py`. Issuer-side methods are producer-owner-gated; recipient-side methods are credential-owner-gated (`_load_holder_key`, 404-shaped). Statuses come from `agent_api_key_status.key_status` (see below); service errors are `AgentApiKeyError(message, status_code)`. `AgentApiError.__init__(message, status_code=400, code=None)` carries an optional machine `code` (`AgentApiNotFoundError` defaults `agent_not_found`); `create_key` sets `external_access_disabled` / `api_disabled` / `recipient_not_found`, `_load_owned_key` sets `key_not_found`. The account CLI routes surface it as `detail.code`; web routes keep string `detail`. `key_status_value(session, credential, key_states=None)` in `agent_api_key_status.py` is the shared status helper (also used by `AccountCLIService`).

- `default_service_uri(producer_name)` → `str` — `<slug>-api`: lowercase, runs of non-`[a-z0-9]` → `-`, trimmed, slug capped at 40, empty → `agent` (`"CRM Agent"` → `crm-agent-api`). The migration backfill uses the same rule in SQL.
- `create_key(session, producer_agent_id, owner_user_id, data, is_superuser)` → `AgentApiKeyCreated`, in order (a rejected request leaves no live key):
  1. Owner-gate the producer (404) and check both opt-ins (`agent_api_external_access_enabled`, `agent_api_enabled`; 400 each).
  2. Resolve the recipient (`data.issued_to_user_id` or the issuer; 404 if unknown).
  3. If `data.scopes is not None`, upsert the `(producer, recipient)` grant via `AgentApiGrantService.upsert_grant` before minting.
  4. Mint the opaque token (`secrets.token_urlsafe(32)`, `kind=EXTERNAL`, `owner_id` = issuer, `subject_user_id` = recipient) and its `agent_api` credential **owned by the recipient** (`allow_sharing=False`, `service_uri` = given or default, `credential_data={base_url, spec_url, token, label, producer_agent_id}`). Compensated: if credential creation fails the token row is removed.
  5. Audit CREATED on the issuer's account. The token is returned only on a self-issue.
- `list_access(session, producer_agent_id, user_id, is_superuser)` → `AgentApiAccessList` — union of grants and keys grouped by person, terminal keys included, linked-agent counts only.
- `revoke_key(...)` → `AgentApiKeyPublic` — soft, idempotent (see route). Audits REVOKED on the issuer **and** the recipient. Keeps its superuser bypass (containment).
- `rotate_key(session, credential_id, user_id)` → `AgentApiKeyRotateResponse` — recipient only; locks the token row, re-derives status from it, moves `token_hash` to `previous_token_hash` with `previous_token_expires_at = now + AGENT_API_KEY_ROTATION_GRACE`, writes the new value via `CredentialsService.update_credential` (so `updated_at` moves and linked envs re-sync), clears `issuer_saw_value`, audits ROTATED. `409` terminal.
- `reveal_external_key(session, credential_id, user_id)` → `str` — recipient only, **no superuser bypass** (reveal is disclosure; an admin who suspects a leak revokes). `404` no-leak, `400` not a key, `409` terminal. Exactly one `AGENT_API_EXTERNAL_KEY_REVEALED` event (`severity="high"`, never the value) per call.
- `get_holder_info(...)` → `AgentApiKeyHolderInfo`; `get_holder_spec(...)` → spec dict (active keys only).
- `on_holder_delete(session, credential)` — called by `CredentialsService.delete_credential` before the row goes; audits `AGENT_API_EXTERNAL_KEY_DELETED_BY_HOLDER` on the issuer's account.
- `issued_key_credential_ids(session, producer_agent_id)` / `resync_issued_key_credentials(session, credential_ids)` — after a producer delete or an API / external-access toggle, touch `updated_at` and re-sync the recipients' envs (best-effort, never raises). `AgentService` (agent update and delete paths) uses them.
- `is_external_key_credential(session, credential_id, credential_type=None)` → `bool` — the single predicate behind the `with-data` token strip and the `update_credential` token carry-forward guard.
- `_audit` — writes the `SecurityEvent` (`{key_id, subject_user_id, token_prefix}`, never the value or hash); best-effort.

**`agent_api_key_status.py`.** `key_status(token, agent, now)` precedence: `revoked_at`/`!is_active` → `revoked_by_issuer`; `agent_id` NULL or agent missing → `producer_removed`; `owner_id` NULL → `issuer_removed`; past `expires_at` → `expired`; `!agent_api_enabled` → `api_disabled`; `!agent_api_external_access_enabled` → `external_access_paused`; else `active`. `unavailable_reason_for`: first three → `key_revoked`, `expired` → `key_expired`, last two → `key_paused`, active → `None`. The credentials list route (`GET /agents/{id}/credentials`) and `CredentialPublic` carry `agent_api_key_status` for key rows.

**Security events** (`models/events/security_event.py`): `AGENT_API_EXTERNAL_KEY_CREATED`, `_REVOKED`, `_REVEALED`, `_ROTATED`, `_DELETED_BY_HOLDER`.

### Docker Adapter (`backend/app/services/environments/adapters/docker_adapter.py`)

- `get_agent_api_status()` → `dict` — `GET {base_url}/agent-api/_status`
- `get_agent_api_spec()` → `dict` — `GET {base_url}/agent-api/openapi.json` (import-only harvest in env-core; no serving child)
- `proxy_agent_api(method, path, headers, body, stream, timeout, query_string)` → `(status_code, resp_headers, stream)` — `ANY {base_url}/agent-api/proxy/{path}` with header/body/streaming passthrough (inbound `host`, `content-length`, `connection`, `authorization` and `accept-encoding` are not forwarded; `Accept-Encoding: identity` is always sent towards env-core, and `content-length` is omitted from the returned headers when the upstream response carried `content-encoding`, since it counts the compressed bytes of a body that is passed on decoded); supports multipart. With `stream=True` each chunk is passed on as it arrives (env-core does the same from 1.0.3), and the owner/consumer routes add `X-Accel-Buffering: no`, so SSE events are not held back. `query_string` (raw, already-encoded, no leading `?`) is appended to the env-core URL so the consumer's query params reach the producer's handler; the owner/consumer routes thread `request.url.query` here. Without it the query is silently dropped and `Query(...)` params fall back to defaults.

---

## Env-Core: `cinna_api` SDK

Located at `backend/app/env-templates/app_core_base/core/cinna_api/`. Importable inside the container as `cinna_api` (placed on `PYTHONPATH`).

### Public Surface (`__init__.py`)

```python
from cinna_api import api, credentials, error
from cinna_api import UploadFile, File, Query, Body, StreamingResponse, BaseModel, Field
```

- `api` — a pre-created `APIRouter`. `@api.get/post/put/patch/delete(...)` are pass-throughs to FastAPI decorators; all FastAPI parameter parsing, validation, and schema generation applies unchanged.
- `credentials` — typed accessor over `/app/workspace/credentials/credentials.json`. **Reads the file fresh on every call** — the serving child is long-running; caching at import would serve stale secrets across an OAuth refresh or credential resync. `credentials.access_token(credential_id, *, min_ttl=300)` returns a Google OAuth access token valid for at least `min_ttl` seconds (synced token if long enough, else the platform's `POST /api/v1/agent/credentials/{id}/access-token`); failures raise `CredentialRefreshError(code, credential_id)` whose `str()` is written to be relayed verbatim (**needs env rebuild**). See [OAuth Credentials Tech](../agent_credentials/oauth_credentials_tech.md).
- `error(status, detail)` — structured JSON error helper.
- Ergonomic re-exports: `UploadFile`, `File`, `Query`, `Body`, `StreamingResponse`, `BaseModel`, `Field`.

### Workspace Layout

```
/app/workspace/agent_api/
├── app.py            # optional explicit entrypoint; takes precedence if defined
├── orders.py         # decorated endpoint functions
├── policy.yaml       # platform-enforced guardrails
├── requirements.txt  # optional extra deps → installed into agent_api/.venv
└── README.md         # optional documentation
```

Discovery (`discovery.py`, `build_app(base_url)`): env-core imports every `*.py` module under `agent_api/` whose name does not start with `__` (single-underscore files are **not** skipped), triggering `@api.*` registration on the shared singleton `cinna_api.api` router. It then builds a fresh `FastAPI()` and mounts `api` as a router. If `app.py` defines its own `app = FastAPI()`, that takes precedence (the author controls its `title`/etc directly).

- **Title/description/version** come from `_collect_api_metadata()` — module-level `API_TITLE` / `API_DESCRIPTION` / `API_VERSION` constants found in any imported module (first non-empty wins per field), falling back to generic defaults (`"Agent API"`, etc.). `build_app` takes **no** `agent_name`/`ENV_NAME` (an earlier version used the env image name, which leaked an internal name into the spec).
- **Idempotency + de-dup:** `build_app` calls `cinna_api.api.routes.clear()` before re-importing (so a second build in one process doesn't accumulate), and `_dedupe_routes()` after importing drops duplicate `(path, methods)` routes. This makes the harvest tolerant of a stray non-endpoint file that re-imports an endpoint module (which would otherwise register every route twice → operationId collision → `app.openapi()` failure). Dropped duplicates are logged as a warning.
- `serve.py` and `harvest.py` call `build_app(base_url=...)` with the consumer-facing `CINNA_API_BASE_URL` only.

### Supervised Process Lifecycle (`supervisor.py`)

`AgentApiSupervisor` class (`agent_api_supervisor` singleton):

- **Lazy spawn-on-first-call:** child is NOT started on env start. On first proxied request to `/agent-api/proxy/{path}`, `ensure_running()` spawns `uvicorn core.cinna_api.serve:app --host 127.0.0.1 --port 9100 --reload --reload-dir agent_api` (internal port only, never exposed outside the container). If the child is not healthy within `STARTUP_TIMEOUT=20s`, returns `503 + Retry-After`.
- **Idle reap:** `_reap_loop` stops the child after `IDLE_REAP_SECONDS=300s` (5 min) without API traffic; each response chunk passed on counts as traffic (from env-core 1.0.3), so a live stream is not reaped. A stream that sends nothing for 60s is cut by the proxy read timeout. Reaper check interval: `REAP_CHECK_INTERVAL=30s`.
- **Open streams end on a stop or reload:** the child runs with `--timeout-graceful-shutdown 3`, so an edit to the API code ends open streams; without it uvicorn waits for them forever, and a stop orphans the worker.
- **Health check:** `_is_healthy()` pings `GET {BASE_URL}/openapi.json` (FastAPI's built-in; always exists). Polls every 0.5s up to `STARTUP_TIMEOUT`.
- **Boot-error capture + self-heal:** `_drain_stderr()` keeps a bounded 100-line tail of stderr. Lines containing "Error", "Traceback", or "Exception" update `_boot_error`; an `"Application startup complete"` line **clears** it (a uvicorn `--reload` restart re-imports in-process without `_spawn`, so a fixed file self-heals). `get_status()` additionally treats live child health as ground truth — a healthy child clears any stale `_boot_error` and reports `running`, so a transient boot error never sticks once the API is actually serving (the "poisoned API" symptom). The harvest path's error is persisted separately on the env row (`agent_api_spec_error`).
- **Stale-bytecode guard:** before each harvest and child spawn, `_purge_source_pycache()` removes `__pycache__` under the `agent_api/` source tree (the deps venv's caches are left intact), and both subprocesses run with `PYTHONDONTWRITEBYTECODE=1` (`harvest.py` also sets `sys.dont_write_bytecode`). Fast edit→sync→import cycles otherwise hit CPython's 1-second mtime-resolution `.pyc` reuse, so a corrected file could be shadowed by bytecode from the previous broken version — making `refresh` keep harvesting the old error.
- **Import-only spec harvest:** `harvest_spec()` runs `python -m core.cinna_api.harvest` in a short-lived subprocess (timeout `HARVEST_TIMEOUT=30s`). This imports the agent modules and calls `app.openapi()` WITHOUT spawning the serving child, then writes a single JSON object to stdout (`{"ok": true, "spec": …}` or `{"ok": false, "error": …, "traceback": …}`); the supervisor `json.loads` it. `harvest.py` wraps the build+`openapi()` in `contextlib.redirect_stdout(sys.stderr)` so any agent `print`, library logging, or warning (e.g. FastAPI's "Duplicate Operation ID") goes to stderr and can **never** corrupt the stdout JSON channel — the prior cause of the cryptic "spec harvest produced no JSON. stderr: …" failure. The final JSON is written to the saved real stdout. `harvest_spec()` holds `_harvest_lock` (separate from `_start_lock`) and runs `_harvest_spec_locked()`, so harvests never overlap. Each harvest ignores a stale `_boot_error` and records its own outcome there (install failure, timeout, no JSON, `ok: false`); a success clears it.
- **Reload watcher (`_agent_api_reload_watcher` in `core/main.py`):** polls a signature (path + mtime) of `agent_api/**/*.py` plus `requirements.txt` and `policy.yaml` (`POLICY_FILE`), pruning `AGENT_API_VENV`; debounces until writes settle, then calls `notify_backend_reload()`. The baseline is empty, so a non-empty tree notifies once about two polls after startup; a missing or empty dir never notifies.
- **Reload notification:** after a child restart or harvest, `notify_backend_reload()` posts to `{BACKEND_URL}/api/v1/environments/{ENV_ID}/agent-api-reloaded` so the backend re-harvests and re-caches the spec (and emits `AGENT_API_STATUS_CHANGED`).
- **Optional isolated venv:** if `agent_api/requirements.txt` exists, `_ensure_venv()` creates `agent_api/.venv` via `uv venv --system-site-packages` and installs deps with `uv pip install -r requirements.txt`. Install timeout: `VENV_INSTALL_TIMEOUT=180s`. A requirements hash marker (`agent_api/.venv/.cinna_req_sha256`) skips reinstall when the file is unchanged. Zero-install (no requirements.txt) is the MVP fast path. `_ensure_venv()` holds `_venv_lock` (so a spawn and a harvest never run two `uv venv` on the same dir) and raises `VenvSetupError` on install failure instead of writing `_boot_error`; `_run_bounded(cmd, what)` returns `None` on success or the error message. `harvest_spec` and `_spawn` record that error themselves.
  - **Interpreter for harvest + child:** when there is no requirements venv, both the harvest subprocess and the uvicorn child run under **`sys.executable`** (env-core's own interpreter), NOT a bare `python`/`uvicorn` from `PATH`. On the agent base image env-core runs from `/app/.venv` (via `fastapi run`), so a bare `uvicorn` is not on `PATH` and the default `/usr/local/bin/python` lacks fastapi — a bare command crashes the child, env-core returns `502`, and the consumer sees `503`. Using `sys.executable` guarantees the child/harvest share env-core's deps.

### Env-Core Routes (`server/routes.py`)

| Method | Path | Handler | Notes |
|--------|------|---------|-------|
| `GET` | `/agent-api/_status` | `get_agent_api_status` | Returns `get_status()` dict; no child spawn |
| `GET` | `/agent-api/openapi.json` | `get_agent_api_spec` | Import-only harvest via supervisor; caches result |
| `ANY` | `/agent-api/proxy/{path:path}` | `proxy_agent_api` | `ensure_running()` lazily spawns child; 503 while booting. Forwards the **raw** query string (`request.url.query`) to the child so repeated keys (`?tag=a&tag=b`) and exact encoding survive |
| `POST` | `/environments/{env_id}/agent-api-reloaded` | `agent_api_reloaded` | Called by supervisor after reload; triggers `AgentApiService.refresh_spec_cache()` |

---

## `policy.yaml` Reference

```yaml
# All keys are optional. Defaults apply to anything omitted.
read_only: true              # Reject non-GET/HEAD (default: true)
allowed_methods:             # Explicit allowlist overrides read_only
  - GET
  - POST
auth: required               # "required" = token mandatory (default: required)
max_body_bytes: 10485760     # Body cap in bytes (default: 10MB)
rate_limit: "60/min"         # Per-token sliding window (default: 60/min)
expose_spec: true            # Allow /openapi.json passthrough (default: true)
allowed_paths:               # Optional path-prefix allowlist (default: ["*"])
  - "/orders"
  - "/products"
```

Unknown keys are silently ignored. An empty or missing file applies `DEFAULT_POLICY`. A parse error applies `FAIL_CLOSED_POLICY` (deny-all) — this is the fail-closed principle from the credentials whitelist.

---

## Frontend Components

> Issued-keys frontend: one per-person API access surface on the producer, and a recipient key page. `AgentApiExternalKeysCard` and `AgentApiAccessScopesCard` were deleted.

- `components/Credentials/AgentApiConnectionScopesCard.tsx` / `AgentApiConnectionScopesDialog.tsx` / `agentApiConnectionScopes.ts` — the "Connection scopes" card on the connection credential page (owner passes `onEdit` and opens the dialog, which calls `PUT .../connections/{credential}/scopes` and invalidates `["agentApiConnection", id]`, `["credentials"]` and the shared list; a recipient's `$credentialId.tsx` view reads `agent_api_connection_scopes` read-only). `AgentApiConnectionFields.tsx` / `AgentApiKeyDialog.tsx` add the create-time scope picker (`AgentApiScopeEditor`, limited to the producer's catalog).
- `AgentRestApiCard.tsx` — producer "Agent REST API" card: enable toggle, status badge from `["agentApiStatus", agentId]` (live-updated via `AGENT_API_STATUS_CHANGED`), a View Spec + Refresh button row (View Spec → `openAgentApiSpec(agentId)` opens a new tab; Refresh → polls `POST /_refresh` in a bounded loop applying the **terminal-state contract** below — shows **"Waking up agent…"** while `state === "not_running"`, then resolves terminally based on `envRunning` + `spec_available`/`last_error`; seeds `["agentApiStatus", agentId]` and invalidates `["agentApiSpec", agentId]`), the **Connections** list from `["agentApiConnections", agentId]`, and the `AgentApiExternalKeysCard` section. Each Connections row renders consumer agents as Bot badges (`getColorPreset(ui_color_preset)`), each paired with the owner's email (muted text) to disambiguate same-named agents, plus a Disconnect (`AlertDialog` → `deleteAgentApiConnection`) button. No token management UI for connections. On `state === "error"` or `last_error` it shows the compact `summarizeBootError(last_error)` line with a **Details** toggle and a **Retry** button; Retry shares the same refresh loop so a sticky error clears immediately.
- `components/Agents/AgentApiAccessCard.tsx` — the producer's per-person **API access** surface (embedded by `AgentRestApiCard.tsx`): kill switch (`agent_api_external_access_enabled`), identity switch, **Give API access**, people from `GET /agent-api/access`; with `ApiAccessPersonRow`, `ApiAccessKeyRow` (status, revoke), `AllApiAccessSheet` (full list), `ApiAccessPersonDialog`, `ApiAccessScopesDialog` (Edit scopes is hidden while per-user scopes are off) and shared helpers in `apiAccess.ts`.
- `components/Credentials/AgentApiCredentialDetail.tsx` — dispatches an `agent_api` credential page by `GET /credentials/{id}/agent-api-key`: `200` → key view, `400`/`404` → `AgentApiConnectionView`.
- `AgentApiConnectionView.tsx` — **connection**-only detail panel: fetches `["agentApiConnection", credentialId]` (`readAgentApiConnection`); two-column card (left = editable name/notes, right = producer `AgentBadge` + View Spec `openAgentApiSpec(producerAgentId)` next to the producer + compact connected-agents list with owner name·email).
- `components/Credentials/AgentApiKeyView.tsx` — the recipient's key page, composed of `AgentApiKeyTopCard` (value, Reveal/Copy/Rotate, grace line), `AgentApiKeyUsage` (base URL, spec, `curl`), `AgentApiKeyAccessCard` (issuer, scopes, linked agents), `AgentApiKeyStatusBadge` and `AgentApiKeyAdvancedFields` (slot).
- `components/Credentials/AgentApiKeyDialog.tsx` — the "Give API access" form (global picker self-issue or the producer surface); the single-person picker is `components/Common/UserSelectField.tsx`; copy in `agentApiKeyCopy.ts`, post-issue handoff in `agentApiKeyMintHandoff.ts`.
- `OpenApiSpecViewer.tsx` / `routes/agent-api-spec/$agentId.tsx` — rendered, read-only spec viewer opened by View Spec; the route fetches the spec directly (interleaved with the wake-poll loop) rather than via `useAgentApiSpec`. See [spec_viewer_tech.md](spec_viewer_tech.md).
- `ConnectAgentApiDialog.tsx` — wraps `AgentSelectorDialog`; selecting an API-enabled producer (excluding the current agent) calls `connectAgentApi` then invalidates `["credentials"]` + `["agentApiConnections", producerId]`. Reachable only from the agent's own Credentials tab; the global picker and the API access card use `AgentApiKeyDialog` in connection mode instead.
- `AgentEnvironmentsTab.tsx` — `agent_api_enabled` switch alongside `webapp_enabled`.
- `EnvironmentPanel.tsx` — "Agent API" tab in the workspace file tree for browsing `agent_api/` files.

### State semantics and terminal-state contract

The `state` field in the `/_status` and `/_refresh` response has **two independent layers**:

| `state` value | What it represents |
|---|---|
| `disabled` | `agent_api_enabled` is `false` on the Agent row |
| `not_running` | The **env** (container) is not yet running (starting, suspended, stopped at the env lifecycle level) |
| `running` | The **serving child app** (`uvicorn` subprocess on port 9100) is healthy |
| `stopped` | Env is running but the serving child is idle (reaped after 5 min without proxy traffic) |
| `empty` | Env is running, child is healthy, but no endpoints are exposed |
| `error` | Boot or harvest error on the serving child or the import-only harvest |

**Critical distinction:** `stopped` means the *serving child app* is idle, NOT that the environment is down. The spec is always served from the import-only harvest cache — the serving child is never needed for spec reads. A producer with `state === "stopped"` has a fully usable spec.

**Terminal-state criterion** used by both `AgentRestApiCard.tsx` and `routes/agent-api-spec/$agentId.tsx`:

```
envRunning = (state !== "not_running")     // env lifecycle: is the container up?
harvestFailed = (state === "error") || !!last_error
specReady = !!spec_available && !last_error
```

Decision order (applied once `envRunning` is true — env container is up):

1. **Failure** — `harvestFailed` → toast/show error; stop polling.
2. **Success** — `specReady` → toast/render spec; stop polling. This fires for `state === "running"`, `"stopped"`, `"empty with prior spec"`, etc. — any running-env state where the spec is available and no error is set.
3. **Empty** — env running, no spec, no error → toast "no endpoints yet"; stop polling.

Only `state === "not_running"` (env container genuinely not up yet) keeps the poll alive. `spec_available` and `last_error` are mutually exclusive on the live path — a successful harvest sets `spec_available` and clears `last_error`; a failed one sets `last_error` only.

The `AgentApiStatus` TypeScript interface in `frontend/src/hooks/useAgentApi.ts` mirrors these values: `state: "disabled" | "not_running" | "running" | "error" | "stopped" | "empty"`.

`frontend/src/hooks/useAgentApiKeys.ts` — React Query hooks for the producer access list, issue / revoke, and the recipient's holder info, rotate and reveal. `routes/agent-api-spec/$agentId.tsx` accepts `?credential=<id>` to open the spec as the key's holder (`GET /credentials/{id}/agent-api-key/spec`).

### React Query Keys

- `["agentApiStatus", agentId]` — live build/run status (producer card)
- `["agentApiConnections", agentId]` — producer's connection list
- `["agentApiConnection", credentialId]` — single connection detail (credential page)
- `["agentApiSpec", agentId]` — harvested spec (invalidated by Refresh; no longer backed by a `useAgentApiSpec` hook — the spec route fetches directly)
- `agentApiKeysQueryKey(agentId)` (`["agentApiKeys", agentId]`) — a producer's access list, from `useAgentApiKeys.ts`

---

## `AGENT_API_STATUS_CHANGED` Event

Emitted by `AgentApiService._fire_status_changed_event()` after a spec reload or boot error change. Sent to the producer agent's owner via the existing WebSocket event bus.

Event `meta` payload:
```json
{
  "agent_id": "<uuid>",
  "environment_id": "<uuid>",
  "state": "running | error",
  "last_error": "null or error message"
}
```

---

## Caller Identity & Producer Scopes

The business-logic overview is in [agent_api.md → Caller Identity & Producer Scopes](agent_api.md#caller-identity--producer-scopes). This section covers the implementation.

### L2 identity token — `AgentApiIdentityService`

`backend/app/services/agent_api/agent_api_identity_service.py`. Stateless (no table).

- `mint(owner_user_id, agent_id=None) -> str` — optional `agent_id` adds the claim `agent_id` (the calling install; `build_owner_identity_block(owner_user_id, agent_id=...)` passes it, and credential sync passes the agent being synced). The claim is attribution only.
- `verify_claims(token) -> IdentityClaims | None` (`IdentityClaims(user_id, agent_id)`; `verify` is now a thin wrapper returning `user_id`). A malformed `agent_id` is dropped, the token stays valid; the DB ownership check (`agent.owner_id == sub`) happens in the consumer of the claim (`ImprovementRequestService.create_from_agent_api`), not here.
- `mint(owner_user_id) -> str` — `security.create_access_token(subject=str(owner_user_id), expires_delta=timedelta(days=AGENT_API_IDENTITY_TOKEN_EXPIRE_DAYS), extra_claims={"aud": "agent_api_caller", "type": "agent_api_identity"})`. HS256 / `SECRET_KEY`. Claims: `{ sub, aud="agent_api_caller", type="agent_api_identity", exp, iat }`.
- `verify(token) -> uuid.UUID | None` — `jwt.decode` with `audience="agent_api_caller"`; rejects unless `type == "agent_api_identity"` and `sub` is a UUID. **Never raises** — any failure (missing/malformed/expired/wrong-audience/bad-signature/non-UUID-sub) returns `None` (= anonymous). The raw token is never logged.
- `build_owner_identity_block(owner_user_id) -> dict` — the synthetic credentials.json entry: `{ id:"owner_identity", name:"Owner Identity Token", type:"owner_identity_token", notes:..., credential_data:{ token:<minted JWT>, header:"X-Cinna-Caller-Identity", usage:... } }`. Self-describing (`header` + `usage`) so the building agent reads the entry and sends what it names.
- `resolve_caller_headers(session, identity_token) -> dict[str, str]` — verifies the token, loads the live `User`, returns the trusted attribution headers. Always sets `X-Cinna-Caller-User-Id`; adds `X-Cinna-Caller-Email` / `X-Cinna-Caller-Username` only when present (some HTTP stacks drop empty-valued headers). Returns `{}` (anonymous) for no/invalid token or a user that no longer exists. Scopes are **not** set here — that is the proxy's live grant lookup. Never raises.

**Header-name constants** (exported for the proxy + the SDK to share): `IDENTITY_HEADER = "X-Cinna-Caller-Identity"` (the L2 token's wire header), `CALLER_USER_ID_HEADER` / `CALLER_EMAIL_HEADER` / `CALLER_USERNAME_HEADER` / `CALLER_SCOPES_HEADER` (the injected attribution headers), and `CALLER_HEADER_PREFIX = "x-cinna-caller-"` (the lowercased strip prefix).

### Synthetic credentials.json entry + injection point

In `prepare_credentials_for_environment()` (`credentials_service.py`), after the `current_user` block: if the unfiltered credential list contains **≥1 `agent_api`** entry, the service resolves the agent's owner and appends `AgentApiIdentityService.build_owner_identity_block(owner.id)` to `filtered_credentials`. Guarded — a missing owner logs a warning and is skipped; any exception is swallowed so credential sync never breaks. Both write paths (initial env creation and `sync_credentials_to_agent_environments`) flow through here, so every `credentials.json` write is covered and re-mints the token (freshness, plan D7). The entry is **never redacted**: `generate_credentials_readme` emits an *Owner Identity (agent_api calls)* section that shows the token in full and explains the header to send (the synthetic `current_user` / `owner_identity_token` types are both exempt from the redaction loop).

### Proxy verify / strip / inject — `consumer_proxy`

In `agent_api_public.py`, after token validation (the auth gate, so no grant lookup runs for an unauthenticated request):

1. `caller_headers = AgentApiIdentityService.resolve_caller_headers(session, request.headers.get(IDENTITY_HEADER))` — attribution headers, or `{}` when anonymous.
2. If a user was attributed **and** `agent.agent_api_identity_enabled`: `caller_scopes = AgentApiGrantService.resolve_scopes_for_caller(session, agent_id, owner_user_id)` (owner id read back from the just-set `X-Cinna-Caller-User-Id` — single source of truth, no second token verify). When non-empty, `caller_headers["X-Cinna-Caller-Scopes"] = " ".join(caller_scopes)` (space-separated, OAuth-style).
3. `authorize_consumer_request(..., caller_scopes=caller_scopes)` — runs policy enforcement (incl. optional edge scope enforcement) **before** env resolution.
4. Forward-header construction applies the four security rules: drop `authorization`, drop the identity header (explicitly **and** via the prefix strip — redundant by design), drop **all** inbound `x-cinna-caller-*` headers, then `fwd_headers.update(caller_headers)` (authoritative) and `fwd_headers.update(hop_headers)`. Keys are lowercased before comparison.

Identity attribution is honored regardless of the flag (backward compatible); only scope injection (and edge enforcement) are gated by `agent_api_identity_enabled`.

### `AgentApiGrantService`

`backend/app/services/agent_api/agent_api_grant_service.py`. All CRUD is owner-gated via `_require_owner` → `AgentApiService.resolve_agent_only` (404, no leak).

- `list_grants` / `create_grant` / `update_grant` / `delete_grant` — owner-gated. `create_grant` 404s for a phantom user and 409s for a duplicate (the DB unique constraint backs it). `create`/`update`/`delete` each write a `SecurityEvent` (`AGENT_API_GRANT_CREATED/_UPDATED/_DELETED`, severity `medium`, details `{grant_id, granted_user_id, scopes}`) — best-effort, never raises.
- `get_scope_catalog` — reads the canonical `policy["scopes"]` (already-normalized at parse time) via `AgentApiService.get_effective_policy`; projects to `{name, description}` (the `requires` patterns are platform-internal and not surfaced). Graceful empty catalog.
- `effective_scopes(session, producer_agent_id, user_id) -> list[str]` — personal grant scopes, then the scopes of every group the user belongs to while `User.is_active` (ordered by `lower(group.name)`), de-duplicated with order kept. Raises on DB error. An explicit empty personal grant plus a scoped group yields the group's scopes (accepted). No materialised rows, no cleanup on membership change.
- `resolve_scopes_for_caller(session, producer_agent_id, owner_user_id) -> list[str]` — the LIVE per-call lookup the proxy uses; wraps `effective_scopes`. No grant ⇒ `[]`. Never raises (a lookup failure degrades to no scopes).
- `effective_scopes_for_call(session, producer, token, caller_user_id) -> list[str]` — the **single resolver** of "which scopes does this call hold": the grant scopes (only when the caller is identified AND `resolve_identity_enabled(producer, token)`), then the connection token's scopes not already present (`connection_scopes(token)`: `[]` unless `kind="connection"`). Used by `consumer_proxy` (feeds `X-Cinna-Caller-Scopes` and edge enforcement) and by `AgentApiConsumerConnectionService` (C2 `scopes`). The `_cinna` routes have no scope gate; a future one must call it. Never raises. `declared_scope_names(session, producer)` lists the cached policy catalog names; `sanitize_scopes` (formerly private) is shared with the token service.
- `list_group_grants` / `create_group_grant` / `update_group_grant` / `delete_group_grant` / `group_to_public` — owner-gated via `_require_owner` (404, no leak); audit `AGENT_API_GRANT_CREATED/_UPDATED/_DELETED` with `details.granted_group_id` instead of `granted_user_id`.

**Read sites of grants/scopes.** `resolve_scopes_for_caller` (proxy, via `agent_api_public.py`; feeds edge enforcement) and `AgentApiKeyService.get_holder_info` use `effective_scopes` (union). `AgentApiKeyService.list_access` appends `groups` (sorted by name). `BundlePermissionsService.build_overview` adds `group_grants` per manageable producer. Person-grant writers (`create_grant`, `upsert_grant`, update/delete, `to_public`, account-CLI `set_agent_api_scopes`) are unchanged and never touch group rows.
- `to_public` — projects a grant + resolved user for the API.
- `_sanitize_scopes` — scope names are transported space-separated, so each name is trimmed, names with inner whitespace or empties are dropped, and the list is de-duplicated preserving order. Applied at the create/update write boundary.

**Connection scopes in the proxy.** `consumer_proxy` calls `effective_scopes_for_call` for every call: with identity off a connection token contributes only its own scopes, an anonymous caller through a scoped connection holds them, and an external key never gets connection scopes. Models: `AgentApiConnectionScopesUpdate/Public`, `ConnectAgentApiRequest.scopes` and `ConnectAgentApiResponse.scopes`, `AgentApiConnectionInfo.connection_scopes/can_edit_scopes`, `AgentApiProducerConnection.connection_scopes`, `CredentialPublic` / `SharedCredentialPublic.agent_api_connection_scopes` (batched by `connection_scopes_by_credential`, `connection_scopes_value` in `agent_api_key_status.py`).

### Scope encoding on the wire

`X-Cinna-Caller-Scopes` is a single **space-separated** list (OAuth-style); scope names are opaque tokens with no internal whitespace (enforced by `_sanitize_scopes`). The SDK's `_parse_scopes` splits on whitespace.

### `policy.yaml` `scopes:` catalog + edge enforcement

`AgentApiService._parse_scopes_catalog` (called from `parse_policy`) normalizes three author forms into the canonical `[{name, description, requires:[{method, path}]}]` SSOT consumed by both the catalog reader and edge enforcement:

1. **Bare list** of names (`["orders.read", "orders.write"]`) → documentation-only scopes (`requires:[]`).
2. **`{name: description}` mapping** → documentation-only scopes.
3. **Rich `{name: {description, requires:[{method, path}]}}` mapping** → edge-enforceable scopes. `_parse_scope_requires` normalizes each requirement to `{method, path}` (method optional, upper-cased, defaults to `*`).

Parsing is graceful entry-by-entry — a malformed catalog degrades to empty/partial ("no edge enforcement"), never a closed policy. (A malformed *whole* `policy.yaml` still fails closed via `FAIL_CLOSED_POLICY`.) `DEFAULT_POLICY` / `FAIL_CLOSED_POLICY` carry `"scopes": []`.

**`_enforce_scopes(policy, method, path, caller_scopes, identity_enabled)`** — optional defense-in-depth, called from `enforce_policy`. Conservative opt-in: it returns immediately unless `identity_enabled` is `True`, and only fires for scopes that declare a non-empty `requires:`. For a matching `(method, path)` pattern it raises `AgentApiPolicyError(403)` unless `caller_scopes` carries the scope. Path matching is **segment-accurate** (`/orders` gates `/orders` and `/orders/123` but not `/orders-archive`). The producer remains the **primary** enforcer; identity OFF or a documentation-only catalog is never edge-denied.

`authorize_consumer_request` and `enforce_policy` gained `caller_scopes` and `identity_enabled` parameters threaded from the proxy.

### SDK `caller` accessor

`backend/app/env-templates/app_core_base/core/cinna_api/caller.py` (re-exported from `cinna_api`). `caller = Depends(_resolve_caller)` is a FastAPI dependency building a frozen `Caller` dataclass from the trusted headers:

| Field / method | Source |
|---|---|
| `user_id` | `X-Cinna-Caller-User-Id` (or `None`) |
| `email` | `X-Cinna-Caller-Email` |
| `username` | `X-Cinna-Caller-Username` |
| `scopes: list[str]` | `X-Cinna-Caller-Scopes` split on whitespace |
| `is_anonymous` | `user_id is None` |
| `has_scope(name)` | `name in scopes` |

The header params are declared `include_in_schema=False`, so they never leak into the harvested OpenAPI spec. **Requires an env rebuild** (new SDK code). The producer building guide `core/prompts/REST_API_BUILDING.md` documents the accessor and the `scopes:` syntax.

### React Query keys (caller identity)

- `["agentApiGrants", agentId]` — the producer's per-user grant list (Access & Scopes card)
- `["agentApiScopeCatalog", agentId]` — the `policy.yaml` scope catalog for the picker

## Capability requests (routes and tools)

Business overview: [agent_api.md → Capability requests](agent_api.md#capability-requests). Storage, limits, payload shape and the archive are in [Agent Improvement Requests — Technical Details](../../application/agent_improvement_requests/agent_improvement_requests_tech.md).

- **Caller routes** in `agent_api_public.py`: `_resolve_identified_caller` validates the token (same identity precedence as `consumer_proxy`: EXTERNAL key = bound subject, CONNECTION = `verify_claims` of `X-Cinna-Caller-Identity`; anonymous = 401) and never touches the producer env; `consumer_create_capability_request` reads the raw body (≤ `MAX_CAPABILITY_REQUEST_BODY_BYTES` = 64 KiB), validates `AgentApiCapabilityRequestCreate` (422 detail `{message, errors, expected}`, `expected` = `CAPABILITY_REQUEST_BODY_SHAPE` in the model module) and calls `ImprovementRequestService.create_from_agent_api`; `consumer_reserved_prefix` answers the rest of `_cinna/`.
- **Env tool routes** in `agent_api_request_tools.py`, all `POST`, env-token authenticated, HTTP 200 with a result or `{error: {code, message}}`; the backend enforces `agent_api_enabled`.
- **Env-core**: `core/server/tools/cinna_api_requests_protocol.py` (`CinnaApiRequestsClient`, `load_api_request_specs`) reads `/app/core/protocols/api-requests-tools.schema.json` (authored in `docs/local_agent_kit/protocols/`, listed in `PLATFORM_PROTOCOL_FILES` in `services/environments/platform_protocol_files.py`, part of kit contract 1.24.0). Toolset `api_requests` is served on the `cinna` server by both bindings (`cinna_tasks_claude.py`, `mcp_bridge/cinna_server.py`) in **building mode only** and only when `/app/workspace/agent_api/` exists; tool names are registered in `adapters/tool_name_registry.py` (`CINNA_API_REQUEST_TOOLS`) and the message-service allowlist.
- **SDK** (`cinna_api/credentials.py`): `agent_api_session(ref)` resolves `ref` as a slot first (`_find_slot`), then as a credential id (`_find_by_id`, non-synthetic entries); a miss raises `CredentialMissing(..., accepts_id=True)` whose message names the id form. On the object it returns, `file_capability_request(title, need, *, proposed_endpoint, example_request, example_response, spec_version_seen)` and `capability_requests()`; `CapabilityRequestRateLimited(ValueError)` with `retry_after`, exported from `cinna_api`. The session resolves its URL from the entry's `improvement_requests_url`, falling back to `<base_url>/_cinna/improvement-requests`.
- **Credential sync** (`CredentialsService`): `AGENT_API_CAPABILITY_REQUESTS_PATH`; `improvement_requests_url` is derived after the origin rewrite for usable `agent_api` entries only (never stored), and `_capability_requests_readme_lines` adds the capability-request paragraph to the generated credentials README.
- **Docs for the building agent**: a "capability requests" section in `core/prompts/REST_API_BUILDING.md`; kit guide `guides/04-credentials.md` and `CHANGELOG.md` (contract 1.24.0).
- **Account CLI routes**: `GET /cli/account/agents/{agent_id}/agent-api-connections` (+ `/{credential_id}/spec`, `POST`/`GET /{credential_id}/capability-requests`) in `cli.py`, served by `AgentApiConsumerConnectionService` (`services/agent_api/agent_api_consumer_connection_service.py`). The `_cinna` route and the CLI share one body parser (`parse_capability_request_body`, `reject_oversized_content_length` in `services/improvement/capability_request_body.py`), `CredentialsService.agent_api_env_urls` (one derivation of `base_url`/`spec_url`/`improvement_requests_url`, also used by env credential prep) and `agent_api_key_status.connection_status` (`active | revoked_by_issuer | producer_removed | api_disabled`, for connections that have no stored key status). Routes, codes and the D5 attribution difference: [Account CLI Workspace — Technical Details](../../application/cinna_cli_integration/account_cli_workspace_tech.md#agent-api-connections-of-a-consumer-agent).
- **Rollout**: `/app/core` is per environment, so environments must be rebuilt for the SDK helpers and tools; the backend routes need no rebuild.
- **Tests**: `agents_agent_api_capability_requests_test.py`, `agents_agent_api_request_tools_test.py` (API), `tests/unit/test_agent_api_identity_claims.py`, `test_api_requests_protocol.py`, `test_cinna_api_capability_requests_sdk.py`.

## Test Coverage

`backend/tests/api/agents/agent_api/agents_agent_api_test.py` — 31 scenario-based API tests. Tokens are minted via the connect helper (the raw token is read back from the created credential's data, exactly as a consumer obtains it); "revoke" = delete the credential. Covered:

- Toggle gates routes (404 when disabled); `_status` reports `disabled` regardless
- Connect mints a token + creates an `agent_api` credential (prefix + base_url + spec_url); raw token readable only from the credential's decrypted data
- Connection lifecycle: connect → token authenticates a consumer call → delete credential → token cascade-deleted → 401
- Connection-info endpoint reports producer + consumers + `read_only`; non-owner → 404
- Producer connections list: empty → linked (with consumer `ui_color_preset` + `owner_name` + `owner_email`) → unlinked; disconnect via `DELETE /connections/{token_id}` revokes the token (401) and drops the row; non-owner → 404
- Hash lookup validates; disconnected/wrong-agent/garbage token → 401
- Policy: `read_only` blocks non-GET/HEAD (405); body cap (413); rate limit (429); `expose_spec=false` (403)
- Policy: `read_only_override` on token only narrows, never widens
- Invalid/malformed `policy.yaml` fails closed (deny-all → 405 even for GET)
- Spec passthrough reflects stubbed live app spec
- Owner proxy passthrough GET + auto-activates suspended env
- Consumer proxy GET passthrough succeeds
- Cold start: consumer call to a **suspended** producer env auto-activates, waits up to the grace window, then forwards (200)
- Cold start: consumer call to a **stopped** producer env auto-activates too (parity with suspended)
- Cold start: activation failure (env → `error`) → consumer gets 503
- Cold start: env still not running after the grace window → consumer gets 503
- `agent_api` credential whitelist exposes correct fields; `token` is redacted in README
- `agent_api` credential syncs into consumer container
- Connect helper blocked when `agent_api_enabled=false` (400); requires producer ownership (404)
- Request-loop: hop-depth header blocks calls beyond `MAX_HOP_DEPTH=4`
- Deadline header propagated and decremented per hop
- Multiple connections: independent disconnect
- Owner routes (connect / connections / status / spec) reject unauthenticated

`backend/tests/api/agents/agent_api/agents_agent_api_grants_test.py` — 15 scenario-based tests for caller identity + producer scopes. Covered:

- Grant CRUD lifecycle (create → list → update scopes → delete)
- Create grant to a phantom user → 404
- Grant routes owner-gated, no existence leak (non-owner → 404)
- Scope sanitization on write (whitespace/empties/dupes dropped)
- Scope catalog surfaces scopes declared in `policy.yaml`
- Proxy injects authoritative `X-Cinna-Caller-*` headers and strips the consumer bearer + raw identity token
- Proxy strips inbound forged `X-Cinna-Caller-*` headers
- Missing identity token ⇒ anonymous (no caller headers)
- Invalid/expired identity token ⇒ anonymous
- Scopes injected only when `agent_api_identity_enabled` AND a grant exists
- Edge enforcement gates a scope-required endpoint (403 without the scope)
- Edge enforcement OFF when identity disabled
- Edge enforcement skips documentation-only scopes (no `requires:`)
- Edge enforcement path match is segment-accurate
- Identity token minted via the credential pipeline round-trips to the owner

**In-container coverage gap:** the riskiest code — `AgentApiSupervisor`, `cinna_api` discovery/spec-harvest, `policy.yaml` parsing inside env-core — runs inside the container and is not reachable by the API-only backend suite (the backend tests use `EnvironmentTestAdapter` stubs). This code is covered by manual/env-core verification. The API-only list above covers only the backend proxy edge.

---

*Last updated: 2026-11-12*
