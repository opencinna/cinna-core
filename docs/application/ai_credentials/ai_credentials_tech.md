# AI Credentials Management - Technical Details

## File Locations

### Backend

**Models:**
- `backend/app/models/credentials/ai_credential.py` - `AICredential` (table), `AICredentialCreate`, `AICredentialUpdate`, `AICredentialPublic`, `AICredentialsPublic`, `AICredentialType` (enum), `AICredentialData`, `AICredentialTestRequest`, `AICredentialTestResult`, `AffectedEnvironmentPublic`, `SharedUserPublic`, `AffectedEnvironmentsPublic`
- `backend/app/models/credentials/ai_credential_share.py` - `AICredentialShare` (table), `AICredentialSharePublic`, `AICredentialShareCreate`
- `backend/app/models/users/user.py` - `ai_credentials_encrypted` field (sync target)

**Routes:**
- `backend/app/api/routes/ai_credentials.py` - CRUD + set-default + affected-environments + resolve-default + test-connection endpoints
- `backend/app/api/main.py` - Router registration

**Services:**
- `backend/app/services/credentials/ai_credentials_service.py` - `AICredentialsService` (singleton: `ai_credentials_service`)
- `backend/app/services/credentials/model_discovery_service.py` - `probe_models` (DB-free shared dispatch — one `registry.find_adapter` lookup; the per-provider listers live in the adapters), `discover_models_for_credential`, `test_connection`, `refresh_all_credentials`, `dispatch_model_deprecation_notifications`. Re-exports `ProbeResult` / `SKIP_REASONS` / `ERROR_INVALID_KEY` / `OAUTH_TOKEN_UNSUPPORTED` from `ai_providers.base`, which is where they are declared (an adapter importing them from here would close a cycle)
- `backend/app/services/credentials/model_discovery_scheduler.py` - APScheduler daily cron with Postgres advisory-lock single-leader guard
- `backend/app/services/environments/environment_service.py` - strict `_validate_sdk_credential_compatibility`; re-exports `SDK_CREDENTIAL_COMPATIBILITY` / `CREDENTIAL_TYPE_TO_BAG_KEY` / `apply_credential_to_bag` / `make_empty_credential_bag` from `sdk_constants` (`ai_credentials_service.resolve_default_credential_for_sdk` imports the first of those from *here*, not from where it is declared)
- `backend/app/services/environments/sdk_constants.py` - `SDK_TO_CREDENTIAL_TYPE`, `SDK_CREDENTIAL_COMPATIBILITY`, `sdk_expected_credential_type`, `is_credential_compatible_with_sdk` (the SDK-engine axis, which stays here), plus `CREDENTIAL_TYPE_TO_BAG_KEY` / `make_empty_credential_bag` / `apply_credential_to_bag` — all three now **derived from the provider adapters** rather than declaring the provider axis a second time
- `backend/app/services/bundles/install_service.py` - AI credential provision handling in installs/shares
- `backend/app/services/credentials/credential_share_service.py` - Clone/install AI credential setup
- `backend/app/services/environments/environment_lifecycle.py` - Credential type detection and `.env` generation

**Utilities:**
- `backend/app/services/ai_providers/` - provider adapter package: `base.py` (the `AIProviderAdapter` contract, `ProbeResult`, the probe reason codes, and the optional `KeyProvisioner` capability), `registry.py` (`get_adapter` / `find_adapter` / `all_adapters` and the `override_for_tests` seam), and one module per `AICredentialType`. **`OpenAIAdapter` is the one adapter that declares a `key_provisioner`**; every other is `None`. Full contract in [provider_adapters_tech](provider_adapters_tech.md)
- `backend/app/utils.py` - `detect_anthropic_credential_type()` - facade over `AnthropicAdapter.classify_key()`
- `backend/app/core/security.py` - `encrypt_field()`, `decrypt_field()` (Fernet encryption)
- `backend/app/services/credentials/ai_credentials_service.py` - `_sync_default_to_user_profile()` for profile sync

**Templates:**
- `backend/app/env-templates/python-env-advanced/docker-compose.template.yml` - Container env var pass-through

**Migrations:**
- `backend/app/alembic/versions/h8c9d0e1f2g3_add_ai_credentials_table.py` - Core table
- `backend/app/alembic/versions/i9d0e1f2g3h4_add_ai_credential_shares.py` - Shares table
- `backend/app/alembic/versions/j0e1f2g3h4i5_add_share_ai_credentials.py` - Agent share credential fields
- `backend/app/alembic/versions/k1f2g3h4i5j6_add_env_ai_credentials.py` - Environment credential fields
- `backend/app/alembic/versions/67bd39e7e42c_add_expiry_notification_date_to_ai_.py` - Expiry date field
- `backend/app/alembic/versions/581dd9e44be1_add_discovered_models_to_ai_credential.py` - Per-credential model discovery cache columns

### Frontend

**Components:**
- `frontend/src/components/UserSettings/AICredentials/AICredentialsCard.tsx` (+ `AICredentialRow.tsx`) - Main credentials list with expiry status dots, set-default, delete actions; houses `SDKModeEditDialog`
- `frontend/src/components/UserSettings/AICredentials/AddAICredentialWizard.tsx` / `EditAICredentialDialog.tsx` - Add wizard and edit dialog with type selector, auto-fill expiry
- `frontend/src/components/UserSettings/AnthropicCredentialsModal.tsx` - Setup guide modal for Anthropic API keys (plus why OAuth tokens are not recommended)
- `frontend/src/components/UserSettings/AffectedEnvironmentsDialog.tsx` - Post-update rebuild dialog
- `frontend/src/components/Environments/AddEnvironment.tsx` - Environment creation dialog with compact summary rows + `EnvModeEditDialog` modal for SDK/credential/model selection per mode
- `frontend/src/components/Environments/EnvironmentConfigForm.tsx` - Per-mode edit dialog (`EnvModeEditDialog`) for reconfiguring existing environments; also uses `ListModelsButton`
- `frontend/src/components/Common/ListModelsButton.tsx` - Shared reusable "List models" button + modal (see below)
- `frontend/src/components/Install/InstallAICredentialSection.tsx` - AI credential selection step in the install wizard
- `frontend/src/components/Common/RelativeTime.tsx` - Extended with badge/color-code support for expiry display

**Client (auto-generated):**
- `frontend/src/client/sdk.gen.ts` - `AiCredentialsService`
- `frontend/src/client/types.gen.ts` - `AICredentialPublic` (includes `is_oauth_token: bool`), `AICredentialCreate`, `AICredentialUpdate`, `AICredentialsPublic`, `AICredentialType`

## Database Schema

### Table: `ai_credential`

- `id` (UUID, PK)
- `owner_id` (UUID, FK → user.id, CASCADE)
- `name` (VARCHAR 255)
- `type` (VARCHAR 50) - "anthropic" | "minimax" | "openai" | "openai_compatible" | "google"
- `encrypted_data` (TEXT) - Fernet-encrypted JSON
- `is_default` (BOOLEAN)
- `expiry_notification_date` (DATETIME, nullable) - Informational expiry reminder
- `created_at`, `updated_at` (DATETIME)
- `discovered_models` (JSON, nullable) — list of model IDs the key can access; `null` until the discovery cron runs. Added by migration `581dd9e44be1`.
- `models_discovered_at` (timestamptz, nullable) — timestamp of last SUCCESSFUL discovery.
- `models_discovery_error` (TEXT, nullable) — coarse failure reason code (e.g. `"oauth_token_unsupported"`, `"invalid_key"`). `null` when healthy.

Indexes: `ix_ai_credential_owner_type` (owner_id, type), `ix_ai_credential_owner_default` (owner_id, is_default)

`discovered_models`, `models_discovered_at`, and `models_discovery_error` are exposed on
`AICredentialPublic` (non-secret). The UI uses `discovered_models` as `<datalist>` suggestions
for model-override inputs.

### User fields for AI Functions SDK routing (on `user` table)

- `default_ai_functions_sdk` (VARCHAR 50, default `'system'`) - `"system"` or `"personal:anthropic"` (validated against `VALID_AI_FUNCTIONS_SDK_OPTIONS`; any value without the `personal:` prefix causes `default_ai_functions_credential_id` to be cleared)
- `default_ai_functions_credential_id` (UUID, nullable) - optional pin to a specific `AICredential`; `null` means use the default for type

### Table: `ai_credential_shares`

- `id` (UUID, PK)
- `ai_credential_id` (UUID, FK → ai_credential.id, CASCADE)
- `shared_with_user_id` (UUID, FK → user.id, CASCADE)
- `shared_by_user_id` (UUID, FK → user.id)
- `shared_at` (DATETIME)

Indexes: `ix_ai_credential_shares_credential` (ai_credential_id), `ix_ai_credential_shares_recipient` (shared_with_user_id)

### Environment Credential Fields (on `agent_environment`)

- `use_default_ai_credentials` (BOOLEAN, default true)
- `conversation_ai_credential_id` (UUID, nullable)
- `building_ai_credential_id` (UUID, nullable)

### Agent Share Credential Fields (on `agent_share`)

- `provide_ai_credentials` (BOOLEAN, default false)
- `conversation_ai_credential_id` (UUID, nullable)
- `building_ai_credential_id` (UUID, nullable)

## API Endpoints

**File:** `backend/app/api/routes/ai_credentials.py`

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/v1/ai-credentials/` | List user's AI credentials |
| `POST` | `/api/v1/ai-credentials/` | Create new AI credential |
| `POST` | `/api/v1/ai-credentials/test-connection` | Test a key and (Edit case) force-refresh discovered models |
| `GET` | `/api/v1/ai-credentials/{credential_id}` | Get credential details |
| `PATCH` | `/api/v1/ai-credentials/{credential_id}` | Update credential |
| `DELETE` | `/api/v1/ai-credentials/{credential_id}` | Delete credential |
| `GET` | `/api/v1/ai-credentials/resolve-default/{sdk_engine}` | Resolve best default credential for SDK engine (prioritized) |
| `POST` | `/api/v1/ai-credentials/{credential_id}/set-default` | Set as default, sync to user profile |
| `GET` | `/api/v1/ai-credentials/{credential_id}/affected-environments` | Get environments using this credential |

### `POST /api/v1/ai-credentials/test-connection`

**Request — `AICredentialTestRequest`:**

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `type` | `AICredentialType` | Yes | Provider type |
| `api_key` | `string \| null` | No | Plaintext key (Add form, or re-typed Edit key) |
| `base_url` | `string \| null` | No | Used for `openai_compatible` and `google` |
| `credential_id` | `UUID \| null` | No | Present for the Edit case; owner-scoped |

**Key resolution (in order):** `request.api_key` → decrypt stored credential by `credential_id` → HTTP 422 if neither yields a key.

**Response — `AICredentialTestResult`:**

| Field | Type | Notes |
|-------|------|-------|
| `success` | `bool` | `true` on working key or benign skip |
| `models` | `list[str]` | Discovered model IDs (empty on skip or failure) |
| `model_count` | `int` | `len(models)` |
| `error` | `string \| null` | Populated ONLY when `success=False`; value: `"invalid_key"` |
| `skip_reason` | `string \| null` | Populated ONLY when `success=True` but listing not applicable; values: `"oauth_token_unsupported"` / `"no_list_endpoint"` / `"no_base_url"` |

`error` and `skip_reason` are mutually exclusive. `success=True` with both `null` means a clean listing.

**Error responses:** 422 if no key can be resolved; 404 if `credential_id` row is missing; 403 if `credential_id` belongs to another user.

## Services & Key Methods

### `AICredentialsService` (`backend/app/services/credentials/ai_credentials_service.py`)

**Core CRUD:**
- `list_credentials(session, user_id)` - List all credentials for user
- `get_credential(session, credential_id, user_id)` - Get with ownership check
- `create_credential(session, user_id, data)` - Create, encrypt, auto-detect Anthropic type for expiry
- `update_credential(session, credential_id, user_id, data)` - Update, re-encrypt if key changed
- `delete_credential(session, credential_id, user_id)` - Delete, clear profile if was default

**Default Management:**
- `set_default(session, credential_id, user_id)` - Unset previous default, set new, sync to profile
- `get_default_for_type(session, user_id, cred_type)` - Get default credential for type
- `resolve_default_credential_for_sdk(session, user_id, sdk_engine)` - Find best default credential for an SDK engine using prioritized resolution (Anthropic > Google > OpenAI > other compatible types by created_at ASC)

**Sharing:**
- `is_shareable(credential) -> bool` — the predicate: **`not credential.is_admin_managed`**. A child of a managed record is never shareable, in *either* provisioning mode. Two deliberate choices in that one line:
  - ***Never*, not "not if minted".** A minted child is revoked at the provider when its holder is deactivated or removed; a `shared`-mode child is deleted by the same reconcile pass when its holder is removed. Either way the `AICredentialShare` rows cascade with it and the sharees lose access with no event in their feed and no way to see why. The distinction the old guard drew — minted refused, shared allowed — described a difference in *how the row dies*, not in whether it does.
  - **The column, not the parent link.** `managed_credential_id` is `ON DELETE SET NULL` and an orphaned child is a documented tolerated state, so a guard that began `if managed_credential_id is None: return False` answered "shareable" for exactly the rows whose parent had been force-deleted — the ones most likely to be in a strange state. `is_admin_managed` survives the orphaning, so it is what the predicate asks. One component's tolerated orphan must not become another's silent assumption.
- `share_credential(session, credential_id, owner_id, recipient_id)` - Create share link. Raises **`AICredentialNotShareableError`** when `is_shareable` is False — an `HTTPException` subclass carrying `credential_id`, so any future route path still answers `400` without a mapping layer while its one caller can tell a *permanent policy refusal* apart from the transient failures it deliberately swallows. Detail: *"This key was provisioned for one person and is withdrawn with their account, so it cannot be shared."* Its own type matters: the only caller (`InstallService._link_publisher_ai_credential`) catches `HTTPException` broadly so a hiccup cannot abort an install, so a bare `400` here was logged as a transient warning and then reported to the publisher as `publisher_credential_unshared` — telling them to fix something policy will never let them fix. There is **no user-facing route into this method**; the only caller is bundle publisher wiring
- `can_access_credential(session, credential_id, user_id)` - Check ownership or share access
- `get_credential_for_use(session, credential_id, user_id)` - Return decrypted data if accessible
- `revoke_share(session, credential_id, recipient_id)` - Remove share link
- `list_shared_with_me(session, user_id)` - List credentials shared with user

**Affected Environments:**
- `get_affected_environments()` - Query environments linked to a credential with usage type

**Internal:**
- `_decrypt_credential(credential)` - Decrypt to `AICredentialData`
- `_sync_default_to_user_profile(session, user, credential)` - Auto-sync values to user fields
- `_clear_user_profile_for_type(session, user, cred_type)` - Clear profile on default deletion

### Model Discovery Service (`model_discovery_service.py`)

Polls each provider's native model-listing endpoint and caches the result on the `AICredential` row. All blocking HTTP I/O runs via `anyio.to_thread.run_sync`.

#### `probe_models(cred_type, api_key, base_url=None) -> ProbeResult`

DB-free async function. **The single dispatch path used by both the discovery cron and the Test Connection endpoint.** Returns a `ProbeResult(ok, models, reason)`.

**Per-type behavior:**

| Type | Endpoint | Notes |
|------|----------|-------|
| `anthropic` | `GET https://api.anthropic.com/v1/models` | Skips OAuth tokens (`sk-ant-oat*`) — `reason="oauth_token_unsupported"` |
| `openai` | `GET https://api.openai.com/v1/models` | |
| `google` | `google.genai.Client.models.list()` | Strips `models/` prefix from returned names |
| `openai_compatible` | `GET {base_url}/models` | Skips when no `base_url` — `reason="no_base_url"` |
| `minimax` | — | Always skips — `reason="no_list_endpoint"` |

HTTP 401/403 → `ok=False`, `reason="invalid_key"`. On success: deduplicates (preserving order), `ok=True`, `reason=None`.

#### `discover_models_for_credential(session, credential) -> list[str]`

Decrypts the credential, calls `probe_models`, maps the result onto the credential row, and returns the effective model list. Used by the cron; the caller commits.

#### `test_connection(session, user_id, request) -> AICredentialTestResult`

Service entry point for `POST /ai-credentials/test-connection`. Resolves the key from request or stored credential, calls `probe_models`, splits the `ProbeResult.reason` into `error` (failure) / `skip_reason` (benign skip) for the unambiguous response contract.

**Persistence (Edit case only, `credential_id` present):** writes `discovered_models` / `models_discovered_at` / `models_discovery_error` onto the stored row and commits — this is the manual force-refresh path. For the Add case (no row yet) nothing is persisted.

#### `refresh_all_credentials(session) -> int`

Cron batch entry point. Iterates all `AICredential` rows using `discover_models_for_credential`. Failure-isolated: one bad key never aborts the batch. On exception: records the exception class name as `models_discovery_error`. Returns count of successfully refreshed credentials.

### Model Discovery Scheduler (`model_discovery_scheduler.py`)

Daily APScheduler cron (`BackgroundScheduler`, `interval` trigger). A Postgres advisory lock
(`pg_try_advisory_lock`) enforces single-leader execution across gunicorn/uvicorn workers: the
first worker to acquire the lock runs the batch; others skip. The lock is taken through
`app.core.db.leader_session`, the one implementation of that pattern — it pins the lock to an
explicit `engine.connect()`, which matters here because `refresh_all_credentials` commits once
per credential. This scheduler previously took the lock on an engine-bound `Session` and leaked
it: the connection went back to the pool at the first commit, `pg_advisory_unlock` then ran on a
different connection and returned false, and every subsequent discovery run skipped forever.

After each discovery batch, the scheduler calls `dispatch_model_deprecation_notifications`
which evaluates model health for every environment and sends `model_deprecated` system
notifications on newly-flagged environments. See
[model_freshness_tech.md](../../agents/agent_environments/model_freshness_tech.md) for details.

Configured via `MODEL_DISCOVERY_ENABLED` (default `True`) and
`MODEL_DISCOVERY_INTERVAL_HOURS` (default `24`) in `backend/app/core/config.py`.

### Auto-Sync Mapping

| Credential Type | User Profile Fields |
|----------------|-------------------|
| `anthropic` | `anthropic_api_key` |
| `minimax` | `minimax_api_key` |
| `openai_compatible` | `openai_compatible_api_key`, `openai_compatible_base_url`, `openai_compatible_model` |

### Environment Service (`backend/app/services/environments/environment_service.py`)

- Re-exports `sdk_constants`' credential-bag helpers (`CREDENTIAL_TYPE_TO_BAG_KEY`, `make_empty_credential_bag`, `apply_credential_to_bag`) and `SDK_CREDENTIAL_COMPATIBILITY`, which several callers import from here rather than from the declaring module
- `_validate_sdk_credential_compatibility(sdk_id, credential)` - Strict full-SDK provider match (e.g. `opencode/anthropic` only accepts `anthropic`-typed credentials). Raises `EnvironmentCredentialError` (400) on mismatch. Re-exports its lookup via `sdk_constants.sdk_expected_credential_type`
- `create_environment()` - Resolves default or validates linked credentials per SDK type

### SDK Constants (`backend/app/services/environments/sdk_constants.py`)

- `SDK_TO_CREDENTIAL_TYPE` - Single source of truth: maps full SDK IDs (e.g. `opencode/anthropic`, `opencode/openai`) to their required `AICredentialType`
- `SDK_CREDENTIAL_COMPATIBILITY` - Engine-wide credential type lists. Used only for forward-compat fallback (unmapped SDK ids) and for `resolve_default_credential_for_sdk` priority ranking — NOT for strict validation
- `sdk_expected_credential_type(sdk_id)` - Helper returning the exact `AICredentialType` for a full SDK id, or `None` for unmapped ids
- `is_credential_compatible_with_sdk(sdk_id, cred_type)` - Strict boolean check used by the bundle-level validators

### Where the strict match is enforced

- `EnvironmentService.create_environment` (env create / update path)
- `BundleService.update_bundle` (`PATCH /bundles/{uuid}` for `publisher_ai_credential_*_id`)
- `InstallService._validate_ai_credentials_draft` (`PATCH /agents/{id}/publish-settings` pre-publish draft)
- `PublishService._validate_publisher_ai_credentials_sdk` (publish-time pre-flight)
- `EnvironmentLifecycleManager` (rebuild path — uses `SDK_TO_CREDENTIAL_TYPE` to route the right key into the right provider slot)
- `frontend/src/components/Agents/CredentialProvisioningSection.tsx` (publisher AI credential dropdown filter — strict full-SDK match via `sdkExpectedCredentialType`)

### Install / Credential Share Service (`backend/app/services/credentials/credential_share_service.py`)

- Handles AI credential provision during installs and shares. If `provide_ai_credentials=true`: creates `AICredentialShare` links and links the clone environment. If false: uses recipient's selected or default credentials.

## Frontend Components

### `AICredentials.tsx` - Main Settings UI

- Credentials list card with compact rows: name, default star icon, expiry status dot, type label, set-default/edit/delete buttons
- Set default via star icon; triggers `AffectedEnvironmentsDialog` after success
- Add button opens `AICredentialDialog`
- **Admin-managed rows** (`cred.is_admin_managed`) render a blue **"Managed" badge** (`ShieldCheck` icon) and suppress the Edit/Delete buttons; the set-default star is the trailing action (the default-status amber star moves to the right of the type label for these rows). Backend enforces the read-only guard regardless — the UI gating is defense-in-depth. See [Admin-Provisioned AI Credentials](admin_ai_credential_provisioning.md)
- SDK Preferences card with compact summary rows for Conversation and Building modes:
  - Each row shows: mode icon, engine name (bold), resolved credential name (muted), model override if set
  - Pencil button opens `SDKModeEditDialog` modal with SDK engine, credential, and model override fields
  - Resolved default indicator shown in modal when "Use Default" is selected (calls `resolve-default/{sdk_engine}` endpoint)
  - AI Functions section (below separator, app-level): provider dropdown + conditional credential picker

### `SDKModeEditDialog` (inline in `AICredentials.tsx`)

- Modal dialog for editing a single mode's SDK preferences (conversation or building)
- Three-step cascading form: SDK Engine → Credential (with resolved default indicator) → Model Override
- Saves only that mode's values; closes on success

### `AICredentialDialog.tsx` - Add/Edit Dialog

- Name input, type selector (disabled when editing), API key (password field)
- Supported types: `anthropic`, `minimax`, `openai`, `openai_compatible`, `google`
- OpenAI Compatible: additional base_url and model inputs
- Google: optional base_url
- "Set as default" checkbox
- Expiry notification date field with auto-fill for Anthropic OAuth tokens
- Anthropic info banner recommending an API key (the full `AnthropicCredentialsModal` guide is opened from the card's ⋯ menu); `AnthropicOAuthTokenWarning` under the key field when an OAuth token is entered or stored
- **Test Connection button** (footer, between Cancel and Create/Update): calls `POST /ai-credentials/test-connection`; shows an inline alert with the result above the footer. On success shows "Connection successful — N models available." On a benign skip (`oauth_token_unsupported`, `no_list_endpoint`, etc.) shows a type-specific informative note. On failure shows "Connection failed — the provider rejected this key." In the Edit case a successful test invalidates `["aiCredentialsList"]` so refreshed `discovered_models` appear in model-override datalists immediately.

### `ListModelsButton.tsx` - Shared Live Model Picker

**File:** `frontend/src/components/Common/ListModelsButton.tsx`

A self-contained button + modal component that fetches the provider's live model list for a
concrete saved credential and lets the user pick a model directly into a Model Override input.
It is used by two call sites:

1. `EnvModeEditDialog` in `frontend/src/components/Environments/EnvironmentConfigForm.tsx` — the per-mode edit dialog for existing agent environments.
2. `SDKModeEditDialog` (`frontend/src/components/UserSettings/AICredentials/SDKModeEditDialog.tsx`, hosted by `SdkPreferencesCard.tsx`) — the per-mode editor in Default SDK Preferences (Settings).

**Props:**

| Prop | Type | Description |
|------|------|-------------|
| `credentialId` | `string \| null` | Stored credential id to probe. |
| `credentialType` | `AICredentialType \| null` | Required by the test-connection request body. |
| `onSelect` | `(modelId: string) => void` | Called with the bare model id the user picked; the caller writes it into the Model Override field. |
| `disabled` | `boolean` (optional) | External disable (e.g. while the surrounding form is saving). |

**Behavior:**

- Button is disabled (with tooltip "Select a credential first") when `credentialId` or `credentialType` is null — this happens when the user has chosen "Use Default" instead of a concrete credential.
- On click: resets any prior probe result, opens the modal, and immediately fires `AiCredentialsService.testAiCredentialConnection` (`POST /ai-credentials/test-connection`) with `{ type, credential_id }` — the backend resolves the key from the stored credential.
- Picking a model row calls `onSelect(modelId)` with the bare model id (no `provider/` prefix) and closes the modal.

**State machine inside the modal:**

| State | Trigger | UI |
|-------|---------|----|
| Loading | `mutation.isPending` | Spinner |
| Network/mutation error | `mutation.isError` | Error message + Retry button |
| Hard failure | `result.success === false` | `describeError(result.error)` + Retry button |
| Listing unsupported | `result.success && result.skip_reason` | `describeSkipReason(reason)` informative notice; user told they can type manually |
| Empty list | `result.success && models.length === 0` | "No models returned" notice |
| Model list | `result.success && models.length > 0` | Search/filter input + scrollable list of clickable model rows |

The `filter` state is reset on every open to avoid stale search terms when the selected credential changes.

**Test-connection reuse note:** `ListModelsButton` calls the identical `POST /ai-credentials/test-connection` endpoint used by the **Test Connection** button in `AICredentialDialog`. The key difference is that `ListModelsButton` passes only `credential_id + type` (no plaintext `api_key`) and does NOT persist updated `discovered_models` back to the database — it reads the live list for display only. Persistence only happens in the Edit-dialog Test Connection path (where a `credential_id` is supplied and `test_connection` service writes the result to the row).

## State Management

**Query Keys:**
- `["aiCredentialsList"]` - List of named credentials
- `["aiCredentialsStatus"]` - User's credential status (has_* flags)
- `["resolveDefaultCredential", sdkEngine]` - Resolved default credential for a given SDK engine

**Mutations:**
- Create/Update/Delete invalidate both query keys
- Set default also invalidates `["aiCredentialsStatus"]`
- Test Connection (Edit, on success): invalidates `["aiCredentialsList"]` to surface refreshed `discovered_models`

## Bare Model Override → Provider Prefix Re-qualification (OpenCode)

**File:** `backend/app/services/environments/environment_lifecycle.py` — `_build_config` helper

OpenCode's top-level `model` field expects the format `provider/model` (e.g. `openai/gpt-5.4-mini`,
`anthropic/claude-haiku-4-5`). Catalog defaults are already stored with the prefix; however, the
UI stores user-entered model overrides as **bare model ids** (no prefix) — this is intentional so
the same model id string is portable across the UI's datalist, `discovered_models` cache,
`ListModelsButton` picker, and env-override field without the user needing to know or type the
provider prefix.

The backend reconciles this at config-generation time inside `_build_config`:

```python
config_model = model if "/" in model else f"{provider}/{model}"
```

For `openai_compatible` providers the prefix is always `custom/` rather than the credential's
provider string (since OpenCode registers them under a named custom provider). The model is the
endpoint's own id, kept whole: it is the `providers.custom.models` key, and the top-level model is
`custom/` plus that full id. OpenCode splits on the first `/`, so an OpenRouter model
`openai/gpt-5.6-luna` becomes `custom/openai/gpt-5.6-luna` and reaches the endpoint as
`openai/gpt-5.6-luna` (checked against OpenCode 2.2.5):

```python
config_model = f"custom/{model}"
```

**Why this matters:** without this re-qualification, a bare override such as `gpt-5.4-mini` was
passed verbatim to OpenCode, which parsed the bare id as the provider name and an empty model
string — resulting in a runtime error: `Model not found: gpt-5.4-mini/.`. The fix ensures all
bare ids are correctly qualified before being written into `opencode.json`.

Users always see and enter bare model ids in the UI (and the `ListModelsButton` picker inserts
them bare). The backend is the single point responsible for adding the prefix.

## Encryption

- Fernet encryption (PBKDF2-HMAC-SHA256) via `backend/app/core/security.py`
- Credential data stored as encrypted JSON: `{"api_key": "...", "base_url": "...", "model": "..."}`
- Decryption only when needed: set-default sync, environment generation, credential use

## Security

- All routes require authentication (`CurrentUser` dependency)
- Ownership validation on all CRUD operations
- CASCADE delete when user is deleted
- API keys never exposed in responses (`has_api_key: true` pattern)
- Shared credentials: read-only access for recipients
- Expiry date is informational only, not enforced

---

## The `AICredential` invariant

> **Every `AICredential` row that exists is usable.**

There is no placeholder row, no empty key, and no "preparing" state on a credential. It matters because every consumer of this table reads it without a filter and is *correct* to: `model_discovery_service.refresh_all_credentials` probes every row on a cron, `ExternalAccountConfigService` hands every row a user owns — decrypted — to the desktop client, and the environment credential bag fills fixed slots from it.

Per-user key minting therefore keeps its pre-key state **somewhere else**: on `managed_ai_credential_membership`, not here. Nothing in the credentials table changed shape for it, no new filter was added, and none can grow by accident. The owner-facing "a key is being made for you" list is its own endpoint (`GET /ai-credentials/provisioning`) for exactly that reason.

Two consequences worth knowing when reading this table:

- A child credential of a **minted** managed record holds a key created for its owner alone. It is revoked at the provider when the owner is removed from the record, deactivated or deleted. **No child of a managed record can be shared, in either mode** (`is_shareable`, above) — the `shared`-mode child is deleted by reconcile on member removal just as surely as the minted one is revoked.
- An **administration** secret (the power to create and destroy keys for a whole provider organisation) is deliberately **not** in this table. It lives in `provider_admin_credential`, and the isolation is structural: sharing, environment linking, bundle publisher wiring and the blast-radius counts are all foreign keys pinned to `ai_credential.id`. See [admin_ai_credential_provisioning_tech](admin_ai_credential_provisioning_tech.md#provider_admin_credential-table-new--migration-ed8d6a23f13c).

---

*Last updated: 2026-09-16 — Anthropic info banner and setup guide now recommend API keys over Claude Code OAuth tokens. Previously: 2026-09-06 — zero-touch onboarding phase 5: the provider adapter registry absorbed the per-provider probe/bag/SDK tables, `leader_session` fixed the discovery scheduler's leaked advisory lock, `share_credential` gained the admin-managed refusal (`is_shareable`, widened from minted-only to every managed child and now raising the typed `AICredentialNotShareableError`), and the `AICredential` invariant is stated here. Earlier: 2026-06-15 — ListModelsButton; bare model override → provider prefix re-qualification in environment_lifecycle.py*

## Group Sharing

Added with [User Groups](../user_groups/user_groups_tech.md) (migration `7896e6f51c03`).

- Table `ai_credential_group_share` (`backend/app/models/credentials/ai_credential_group_share.py`): credential x group, unique pair; schemas `AICredentialGroupShareCreate`, `AICredentialGroupSharePublic`, `AICredentialGroupSharesPublic`. `AICredentialSharePublic`-style rows (`SharedAICredentialsPublic`) carry `via_groups: list[UserGroupRef]`; owned rows carry a group share count.
- Endpoints (`backend/app/api/routes/ai_credentials.py`): `GET /api/v1/ai-credentials/shared-with-me` (declared above `/{credential_id}`), `POST` / `GET /api/v1/ai-credentials/{credential_id}/group-shares`, `DELETE /api/v1/ai-credentials/{credential_id}/group-shares/{group_id}`.
- `AICredentialsService`: `share_with_group` (400 when `is_shareable` is false), `list_group_shares`, `revoke_group_share` / `remove_group_share`, `list_shared_with_me`, `users_without_access`, `get_credential_for_use` widened to group members. On loss it NULLs `conversation_ai_credential_id` / `building_ai_credential_id` on the lost users' environments and restarts running ones via `_restart_environment_background` tasks (strong references kept in a module set).
