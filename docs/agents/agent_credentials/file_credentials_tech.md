# Secret File Credentials - Technical Details

## File Locations

### Backend
- `backend/app/models/credentials/credential.py` - `CredentialType.FILE = "file"`; `FileCredentialData` (documentation-only shape of the blob, re-exported from `models/__init__.py`)
- `backend/app/alembic/versions/c3f1a9e2d7b4_add_file_credential_type.py` - adds the `FILE` enum label (downgrade is a no-op, enum labels cannot be dropped)
- `backend/app/services/credentials/credentials_service.py` - validation, total cap, whitelist, env payload, README
- `backend/app/services/credentials/credential_provisioner.py` - `_fits_file_total`
- `backend/app/services/bundles/publish_service.py` - `_TEMPLATE_FORCE_PRIVATE_TYPES` includes `file`
- `backend/app/services/agents/skill_manifest.py` and `backend/app/env-templates/app_core_base/core/server/skill_manifest.py` - `file` in `SKILL_CREDENTIAL_TYPES`
- `backend/app/services/credentials/desktop_credential_service.py`, `backend/app/models/credentials/desktop_credential.py` - Desktop delivery
- `backend/app/services/cli/account_cli_service.py` - CLI share-with-agent note
- `backend/app/api/routes/credentials.py`, `agents.py`, `installs.py`, `cli.py` - error mapping
- `frontend/nginx.conf` - 2 MB body location

### Agent environment
- `backend/app/env-templates/app_core_base/core/server/agent_env_service.py` - `update_credentials(secret_files=...)`, `update_secret_files`, `_write_secret_files`, `_sweep_secret_files`
- `backend/app/env-templates/app_core_base/core/server/models.py`, `routes.py` - `CredentialsUpdate.secret_files`
- `backend/app/env-templates/app_core_base/core/cinna_api/credentials.py` - `credential_file_path`, `credential_file_bytes`
- `backend/app/env-templates/app_core_base/core/server/security/credential_guard.py` - no `file` entry on purpose

### Kit
- `docs/local_agent_kit/templates/agent/scripts/cinna_credentials.py` (`HELPER_VERSION` 1.30.0), `tools/kit.py`, `schema/cinna-agent.schema.json`, `guides/04-credentials.md`

### Frontend
- `frontend/src/components/Credentials/CredentialForms/` - `FileCredentialView.tsx`, `SecretFileCard.tsx`, `SecretFilePicker.tsx`, `SecretFilenameField.tsx`, `ReplaceSecretFileDialog.tsx`, `RenameSecretFileDialog.tsx`, `useSecretFileWrite.ts`, `secretFileErrors.ts`
- `frontend/src/components/Credentials/credentialTypes.ts` (the "Secret file" tile), `CredentialTemplateSharing.tsx` (force-private), `frontend/src/routes/_layout/credential/$credentialId.tsx`, `frontend/src/routes/_layout/agent/creating.tsx`, `frontend/src/components/Environment/CredentialsTabContent.tsx`, `frontend/src/utils/credentialBundleReuse.ts`, `credentialLocalUse.ts`, `skillCredentials.ts`

### Tests
- `backend/tests/api/credentials/test_file_credential.py`, `test_file_credential_env_sync.py`, `test_file_credential_total_cap.py`, `backend/tests/api/agents/skill_credentials/agents_skill_credentials_file_total_test.py`, `backend/tests/unit/test_agent_env_secret_files.py`, `test_cinna_api_credential_files.py`, `backend/tests/utils/file_credential.py`

## Data Model

No new columns. The Fernet blob in `Credential.encrypted_data` is `{filename, content_base64, mime_type, size, sha256}`; `size` and `sha256` (hex) are computed by `prepare_file_credential_data` and stored inside the blob.

## Service Layer (`CredentialsService`)

- Constants: `FILE_CREDENTIAL_MAX_BYTES = 1_048_576`, `FILE_CREDENTIALS_AGENT_TOTAL_MAX_BYTES = 10_485_760`. An over-long base64 string is refused before decoding.
- `prepare_file_credential_data(raw, stored)` - the single validator, called from `create_credential` and `update_credential` (so `POST /credentials/`, `PUT /credentials/{id}` and `PUT /agents/{id}/setup-credentials/{cid}` are all covered). Raises `FileCredentialError(code)`; with `content_base64` it is a full replace, without it a metadata edit (allowed keys `filename`, `mime_type`, plus tolerated `size`/`sha256` whose posted values are ignored). Filenames use `_FILE_CREDENTIAL_NAME_RE.fullmatch`. An empty draft (`credential_data` null or `{}`) is allowed on create.
- `update_credential`: for a `file` credential it first locks the row (`_lock_file_credential_data`, `FOR UPDATE`, fresh read), and an empty or null payload on a credential with stored content is "untouched". A replace runs `_assert_file_replace_fits` (growing replace only; locks the linked agents ordered by id).
- `link_credential_to_agent`: for `file` it locks the credential row, then the agent row, reads the size under the lock and calls `check_file_credentials_total`; over the total it rolls back and raises.
- `check_file_credentials_total(session, credential, agent_ids, new_size, replace=False)` - read-only; returns `FileCredentialsTotalError | None`. Attach messages name the agent, replace messages only a count.
- `FileCredentialsTotalError` is a `ValueError` with `code = "file_credentials_total_too_large"`, `message` and `over_agent_ids`.
- `AGENT_ENV_ALLOWED_FIELDS["file"] = [filename, mime_type, size, sha256, file_path]`; `SENSITIVE_FIELDS["file"] = [content_base64]`; `REQUIRED_FIELDS["file"] = [filename, content_base64]`.
- `_process_file_credential_for_env` builds the `credentials.json` entry (`file_path = credentials/files/<id>/<filename>`). `prepare_credentials_for_environment` collects `secret_files = [{credential_id, filename, content_base64}]` before the whitelist; the return value is `{credentials_json, credentials_readme, service_account_files, ssh_keys, secret_files}`. A placeholder or empty draft ships no secret file but its entry is still listed.
- `CredentialProvisioner._fits_file_total` - used for the install paths (own, publisher, template); an over-total link falls through to the placeholder outcome.

## API

| Route | Auth | `file` behaviour |
|-------|------|------------------|
| `POST /api/v1/credentials/` | `CurrentUser` | validates; 422 `detail=<code>` |
| `PUT /api/v1/credentials/{id}` | `CurrentUser` | replace / metadata edit; 422 per-file, 400 total |
| `GET /api/v1/credentials/{id}/with-data` | `CurrentUser` | strips `content_base64` |
| `POST /api/v1/agents/{id}/credentials` | `CurrentUser` | 400 `{code, message}` over the total |
| `PUT /api/v1/agents/{agent_id}/setup-credentials/{credential_id}` | `CurrentUser` | 422 per-file, 400 total |
| `POST /api/v1/cli/account/credentials/{credential_id}/share-with-agent` | developer account | 400 `{code, message}` over the total |

Per-file errors are 422 with a bare-string `detail` (`file_too_large`, `invalid_filename`, `invalid_file_content`, `invalid_file_credential`); the total is 400 with an object `detail`.

## Env Side

- `POST /config/credentials` takes `CredentialsUpdate.secret_files` and passes it to `AgentEnvService.update_credentials`.
- Order: write secret files (`_write_secret_files`: lowercase-UUID id, safe basename, strict base64, atomic temp-file `os.replace`, dir `0700`, file `0600`; a symlink or non-directory `credentials/files` is refused), replace `credentials.json`, then `_sweep_secret_files` (removes `files/<x>` not in the kept ids and stale names inside each written `files/<id>/`). A failure in either half is logged and does not block the other credentials.
- Readers: `credentials.credential_file_path(name)` / `credential_file_bytes(name)`; the resolved path must stay under `credentials/files/`.

## Desktop and CLI

- `DesktopCredentialService.LOCALLY_COMPATIBLE_TYPES` includes `FILE`. `DesktopMaterializedCredential.secret_file: {filename, content_base64} | None`; `entry.credential_data` carries metadata and the cloud `file_path` (Desktop rewrites it). An empty-draft file credential is delivered with `entry.credential_data == {}` and `secret_file: null`. The per-agent total does not bound a materialize request (up to 50 credential ids).
- `AccountCLIService`: the share-with-agent note for `file` says to upload on the credential page.

## nginx

`frontend/nginx.conf` raises `client_max_body_size` to `2m` for create, update and the setup-credentials PUT (1 MiB decoded is about 1.40 MB of base64, above the 1 MB default). See [Nginx Setup](../../infrastructure/nginx_setup.md).

## Security

- Content only in the encrypted blob and in the `secret_files` / `secret_file` transports; never in `credentials.json`, API reads, the README or logs (logs carry ids and filenames only).
- `credential_guard` has no `file` entry because it reads only `credentials.json`; printed file content is not scrubbed.
