# Credentials Whitelist - Technical Details

## File Locations

### Whitelist Configuration
- `backend/app/services/credentials/credentials_service.py:42` - `AGENT_ENV_ALLOWED_FIELDS` dict mapping credential types to their allowed field names
- `backend/app/services/credentials/credentials_service.py:26` - `SENSITIVE_FIELDS` dict mapping credential types to fields that get redacted in README

### Filter Implementation
- `backend/app/services/credentials/credentials_service.py:258` - `filter_credential_data_for_agent_env()` - Core whitelist filter function
- `backend/app/services/credentials/credentials_service.py:736` - `prepare_credentials_for_environment()` - Orchestrates decryption + whitelisting + README generation

### Sync Path
- `backend/app/services/credentials/credentials_service.py:774` - Whitelist applied per-credential inside `prepare_credentials_for_environment()`
- `backend/app/services/credentials/credentials_service.py` - `sync_credentials_to_agent_environments()` - Sends filtered credentials to running containers

### Agent Environment (Inside Container)
- `backend/app/env-templates/app_core_base/core/server/agent_env_service.py` - `update_credentials()` writes filtered `credentials.json` and redacted `README.md` to workspace

## Key Methods

### `CredentialsService.filter_credential_data_for_agent_env()`

Located at `backend/app/services/credentials/credentials_service.py:258`

- Accepts `credential_type` (str) and `credential_data` (dict)
- Looks up allowed fields from `AGENT_ENV_ALLOWED_FIELDS` for the given type
- Returns new dict containing ONLY the whitelisted fields that exist in the input
- If credential type is not in the whitelist, logs a warning and returns empty dict (fail-safe)

### Top-level `service_uri` / `is_placeholder` (outside the filter)

`get_agent_credentials_with_data()` writes both keys **beside** `credential_data`, not inside it, so neither `filter_credential_data_for_agent_env()` nor `redact_credential_data()` can reach them — both act on `credential_data` alone. That is the mechanism behind the "two fields sit outside the whitelist" rule in the business doc: the pair is type-agnostic and non-secret by construction, and putting them in `AGENT_ENV_ALLOWED_FIELDS` would mean every new credential type had to re-earn the ability to answer a skill's slot lookup.

The README renderer copies the two keys through only when the entry has them, so the synthetic `current_user` / `owner_identity_token` blocks are rendered without invented values, and it documents the convention in a `## Slots (service_uri)` section. The backend cannot tell which container the README lands in, and a container whose core predates the slot helpers receives it too, so that section tells the agent how to check for `require_slot` and, if it is absent, to ask for an environment rebuild and read `credentials.json` by `service_uri` in the meantime.

The in-`credential_data` copy of `service_uri` for `api_token` is unchanged and stays whitelisted, for scripts written against it. The `api_token` allowlist is the `api_token_auth.derive` output keys plus `service_uri`; `redact_credential_data` also masks `params[k]` for `k` in `secret_param_keys`, and `SENSITIVE_FIELDS` adds `http_query_value`. See [API Token Credentials tech](api_token_credentials_tech.md).

### `oauth2_app` credentials

`AGENT_ENV_ALLOWED_FIELDS["oauth2_app"]` lists the ten keys of the business doc; `SENSITIVE_FIELDS["oauth2_app"]` is `access_token`, `refresh_token` (also in the env-side `credential_guard.py`). `CredentialsService._apply_oauth_app_fields(session, credentials)` runs after the whitelist and fills `api_base_url`, `agent_params`, `oauth_app_name` from the `OAuthApp` row (one query for all entries); for a disabled application it drops `access_token` and sets the entry's top-level `unavailable_reason` to `oauth_app_disabled`. Required field for completeness: `access_token`. See [OAuth Applications Tech](oauth_applications_tech.md).

### `file` credentials

`AGENT_ENV_ALLOWED_FIELDS["file"]` is `filename`, `mime_type`, `size`, `sha256`, `file_path`; `SENSITIVE_FIELDS["file"]` is `content_base64` (README render guard). `_process_file_credential_for_env` builds the `credentials.json` entry. The content is collected into `secret_files` before whitelisting. The env-side `credential_guard` has no `file` entry: it reads only `credentials.json`.

### `CredentialsService.prepare_credentials_for_environment()`

Located at `backend/app/services/credentials/credentials_service.py:736`

- Retrieves all credentials linked to an agent with decrypted data
- For each credential, applies `filter_credential_data_for_agent_env()` to produce `credentials.json` content
- Generates redacted `README.md` using the same filtered field set (README mirrors credentials.json structure)
- Returns both the JSON data and README content for sync to agent container

### `CredentialsService.redact_credential_data()`

Located at `backend/app/services/credentials/credentials_service.py`

- Uses `SENSITIVE_FIELDS` to identify which values to replace with `***REDACTED***`
- Only redacts non-empty values; empty/null fields shown as-is (indicates missing config)
- Operates on already-whitelisted data, so excluded fields never appear

## Data Flow

```
Database (encrypted_data) → decrypt_field() → full credential dict
    → filter_credential_data_for_agent_env() → whitelisted dict
        → credentials.json (sent to container)
        → redact_credential_data() → README.md (sent to container, included in prompt)
```

## Configuration

- Whitelist is defined as a class-level constant on `CredentialsService` — changes require code deployment
- Sensitive fields for redaction also defined as class-level constant
- Both are version-controlled, providing audit trail for security reviews
- No runtime configuration or environment variables — whitelist is compile-time only
