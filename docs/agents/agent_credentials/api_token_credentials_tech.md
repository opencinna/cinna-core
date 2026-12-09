# API Token Credentials - Technical Details

Business rules: [API Token Credentials](api_token_credentials.md).

## Backend

- `backend/app/services/credentials/api_token_auth.py` - pure helpers, no DB: `validate_api_token_data(data)` (write-time validation, returns a normalised copy; `{}` passes), `derive(data)`, `render(template, token, params)`, `effective_scheme(data)`, `prefill_from_slot(auth, fields)`, `missing_declared(data)`, `missing_fields(data)`. `SERVER_OWNED_KEYS = ("declared_fields",)`. `ApiTokenDataError(message)` is deliberately not a `ValueError` (routes map that to 400/404).
- Validation order: `api_token_type` (`invalid api_token_type '<t>'`), `params` shape/count/key/duplicate/length (`params must be a list of {key, value, secret}`, `too many params (max 20)`, `invalid param key`, `duplicate param key`, `param '<k>' value is too long (max 4096)`), declared secret keys forced `secret: true`, the scheme's required input (`basic_username is required ...`, `query_param_name is required ...`, `invalid query_param_name`), then unknown `{param.<key>}` in the template (custom) or username (basic). Known keys are `params` plus `declared_fields`.
- `derive` output keys: `http_header_name`, `http_header_value`, `http_query_name`, `http_query_value`, `auth_scheme`, `params` (`{key: value}`, secrets included), `secret_param_keys`. Bearer and custom header pairs are byte-identical to the pre-params derivation. `service_uri` is added by `credential_to_env_dict` only when set.
- `backend/app/services/credentials/credentials_service.py`: `_process_api_token_credential` wraps `derive`; `create_credential` strips `SERVER_OWNED_KEYS` from the posted data then validates; `update_credential` validates after the server-owned carry-forward (`SERVER_OWNED_FIELD_TYPES` now includes `api_token`; `apply_server_owned_fields` keeps stored `declared_fields`, drops a posted one even when none is stored); `check_credential_completeness` delegates to `missing_fields`. `AGENT_ENV_ALLOWED_FIELDS["api_token"]`: see [Credentials Whitelist tech](credentials_whitelist_tech.md). `redact_credential_data` also masks `params[k]` for `k` in `secret_param_keys`; `SENSITIVE_FIELDS["api_token"]` is `http_header_value`, `http_query_value`. The README generator documents `auth_scheme`, `params` and `api_token_auth()` / `credential_param()`.
- Routes: `POST /api/v1/credentials/` and `PUT /api/v1/credentials/{id}` (`backend/app/api/routes/credentials.py`), and `PUT /api/v1/agents/{agent_id}/setup-credentials/{credential_id}` (`backend/app/api/routes/installs.py`) map `ApiTokenDataError` to 422 `{"detail": message}`. Authorization is unchanged (owner).
- Model: `ApiTokenParam`, `ApiTokenData` in `backend/app/models/credentials/credential.py` are reference shapes only (not used for validation).

## Slots

- `backend/app/services/agents/skill_manifest.py`: `parse_credential_declarations(..., structured=False)`; only `.cinna-plugin/plugin.json` parsing (`plugin_components.py`) passes `structured=True`, validating an `api_token` item's `auth` (`_parse_slot_auth`: scheme in bearer/custom/basic/query, basic needs `username`, query needs `query_param`, texts at most 255) and `fields` (`_parse_slot_fields`: at most 20, unique keys, no default on a secret). The in-container copy `backend/app/env-templates/app_core_base/core/server/skill_manifest.py` mirrors it.
- `backend/app/services/plugins/plugin_credential_slots.py`: `credential_slots`, `merged_credential_slots` and `slots_to_specs` carry `auth`/`fields` only when declared (undeclared slots stay byte-identical, so no spurious `has_update`); a later duplicate fills a missing `auth` and adds new field keys.
- Models: `SlotAuth`, `SlotField` (`backend/app/models/skills/schemas.py`); `auth` and `fields` (null when undeclared) on `PluginCredentialSlot` and `SkillCredentialRequirementPublic`, served on `GET /api/v1/addons/directory` as `requires.credentials[].auth/fields` (`addon_directory_service.py`).
- Prefill: `ParsedCredentialSpec.slot_auth` / `slot_fields` (`bundles/credential_spec.py`) feed `CredentialProvisioner` placeholder creation, which stores `prefill_from_slot(...)` directly (not through `create_credential`, which would strip `declared_fields`). Only new placeholders are prefilled.
- Publish: `PublishService._template_payload_for` blanks the value of secret `params` entries in a template and drops `api_token_template` / `basic_username` / `query_param_name` unless they belong to `effective_scheme`; `skill_credential_requirements.py` lists `http_query_value` among secret fields.

## Env SDK and kit

- `backend/app/env-templates/app_core_base/core/cinna_api/credentials.py`: `CredentialError` (exported from `cinna_api`); on the `credentials` singleton `api_token_auth(slot) -> {"headers": {...}, "query": {...}}`, `api_token_headers(slot)` (raises `CredentialError` for a query credential), `credential_param(slot, key, required=True)`. A missing or placeholder slot raises `CredentialMissing`; wrong type or no token raises `CredentialError`.
- `credential_guard.py` (same env) also redacts secret `params` values and `http_query_value`.
- Kit: contract 1.39.0, `HELPER_VERSION` 1.39.0, module functions with the same names; `credentials/.env` names `<P>PARAM_<KEY>`, `<P>BASIC_USERNAME`, `<P>QUERY_PARAM_NAME`. `cinna-agent.json` uses `credentials[].declared_fields` and `auth` because `credentials[].fields` already lists payload field names. See [Local Agent Kit tech](../../application/local_agent_kit/local_agent_kit_tech.md).

## Frontend

`frontend/src/components/Credentials/CredentialFields/`: `ApiTokenFields.tsx` (main form; computes the Advanced auto-open from stored data on mount and opens on a 422 `saveError`), `ApiTokenDeclaredFields.tsx`, `ApiTokenAdvancedFields.tsx` (scheme select, scheme input), `ApiTokenExtraParams.tsx` (free-form rows), `apiTokenParams.ts` (`shouldOpenAdvanced`, `withoutBlankApiTokenParams`, `withDeclaredParamEntries` (used by the edit route's defaults and reset), readers), `useApiTokenParams.ts`. `CredentialForms/ApiTokenCredentialForm.tsx` passes `saveError`; `routes/_layout/credential/$credentialId.tsx` drops blank rows before saving. `CredentialTemplateSharing.tsx` lists the current scheme's input plus "Parameters".

## Tests

`backend/tests/unit/test_api_token_auth.py`, `backend/tests/api/credentials/test_api_token_credential_fields.py`, `backend/tests/api/credentials/test_api_token_fields_env_sync.py`.
