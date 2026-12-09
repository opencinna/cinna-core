# Credentials Whitelist

## Purpose

The credentials system uses a **whitelist (allowlist) approach** to control what data is exposed to agent environments. Only explicitly listed fields are transferred — all others are denied by default. This prevents accidental exposure of sensitive data like OAuth refresh tokens and client secrets when new fields are added to the database.

## Three-Layer Security Model

Credentials pass through three security layers before reaching an agent:

```
Layer 1: Database Encryption
  All credentials encrypted at rest in Credential.encrypted_data field
                    │
                    ▼
Layer 2: Field Whitelisting (credentials.json)
  WHITELIST approach: only explicitly allowed fields pass through
  Default behavior: DENY (unknown fields excluded)
  Applied before syncing to agent container
                    │
                    ▼
Layer 3: Value Redaction (README.md)
  Shows FILTERED structure (same fields as credentials.json)
  Sensitive values replaced with ***REDACTED***
  Fields removed by whitelist don't appear at all
  Included in agent prompt for context
```

## Design Principles

1. **Explicit Allow** - Only fields listed in the whitelist are transferred to agents
2. **Fail-Safe Default** - Unknown credential types return empty dict (better to break than leak)
3. **Minimal Exposure** - Agent gets only what it needs to function
4. **No Refresh Tokens** - Backend handles OAuth token refresh transparently
5. **No Secrets** - Client secrets never leave the backend server

## What Gets Whitelisted

### OAuth Credentials (Gmail, Drive, Calendar)

Allowed fields: `access_token`, `token_type`, `expires_at`, `scope`, `granted_user_email`, `granted_user_name`

Excluded (backend-only): `refresh_token`, `client_secret`, `granted_at`

### OAuth Applications (`oauth2_app`)

Allowed fields: `access_token`, `token_type`, `expires_at`, `scope`, `granted_user_email`, `granted_user_name`, `api_base_url`, `agent_params`, `oauth_app_name`, `identity`

- **Copied at grant time** (per user, stored in the credential): tokens, `scope`, `identity`, `granted_user_email`, `granted_user_name`.
- **Resolved from the OAuth Application at materialization** (never stored in the credential): `api_base_url`, `agent_params`, `oauth_app_name`, so admin edits reach agents on the next sync.
- Excluded: `refresh_token`, client secret, `granted_at`, refresh bookkeeping.
- When the application is disabled the entry ships with no `access_token` and a top-level `unavailable_reason: "oauth_app_disabled"` (like an `agent_api` key that is not active).

See [OAuth Applications](oauth_applications.md).

### Non-OAuth Credentials

- **email_imap** - Allowed: `host`, `port`, `login`, `password`, `is_ssl`
- **email_smtp** - Allowed: `host`, `port`, `username`, `password`, `from_email`, `use_tls`, `use_ssl`
- **odoo** - Allowed: `url`, `database_name`, `login`, `api_token`
- **api_token** - Allowed: `http_header_name`, `http_header_value`, `http_query_name`, `http_query_value`, `auth_scheme`, `params`, `secret_param_keys` (all derived from the raw token, scheme inputs and params; see [API Token Credentials](api_token_credentials.md)), `service_uri` (non-secret audience/slot id; a `Credential` column injected into the synced data only when set)
- **google_service_account** - Allowed: `file_path`, `project_id`, `client_email`
- **ssh_key** - Allowed: `public_key`, `fingerprint`, `key_type`, `host_aliases`
- **file** - Allowed: `filename`, `mime_type`, `size`, `sha256`, `file_path`

For API tokens, raw fields like `api_token_type`, `api_token_template`, `basic_username`, `query_param_name`, `declared_fields` and `api_token` are NOT included — they are pre-processed into a header or query pair, `auth_scheme` and `params` before whitelisting. Secret `params` values are delivered to the agent (scripts need them) but masked in the README and in the in-container prompt guard. The non-secret `service_uri` slot id (stored as a `Credential` column, not inside `credential_data`) is injected into the processed data when present, so agent scripts can read it alongside the header pair.

For SSH keys, `private_key` and `passphrase` are NEVER whitelisted. They travel on a sibling transport — the `ssh_keys` array in the `/config/credentials` payload — and are written directly into `~/.ssh/` (0600) inside the container, so they never appear in `credentials.json` or any agent-readable workspace file. See [SSH Key Credentials](ssh_key_credentials.md) for the full security model and delivery path.

For secret files, `content_base64` is NEVER whitelisted. It travels only on the sibling `secret_files` list and is written to `credentials/files/<id>/<filename>` (0600); `credentials.json` carries metadata and `file_path` only. See [Secret File Credentials](file_credentials.md).

## Two fields sit outside the whitelist on purpose

Every real entry in `credentials.json` carries **`service_uri`** and **`is_placeholder`** at the **top level**, beside `id` / `name` / `type` / `notes` — outside `credential_data`, which is the only thing the whitelist and the README redaction ever act on. They are therefore never filtered and never masked, and that is deliberate:

- `service_uri` is the credential's **slot**: a non-secret id a script uses to find the credential it needs, whatever its type (`credentials.require_slot("erp-public-api")`). It is a `Credential` column, chosen by a person, and for a catalog skill it is public by construction — it is the spec name in an immutable revision every catalog viewer can read. Keeping it type-agnostic is the whole point: a per-type whitelist entry would mean a new credential type silently loses the ability to fill a skill's slot.
- `is_placeholder` says the credential is linked to the agent but **not filled in yet**, so a script can raise "this slot needs setting up" instead of failing on an empty token.

The pre-existing in-`credential_data` copy of `service_uri` for `api_token` stays, for scripts written against it.

The **synthetic** entries (`current_user`, `owner_identity_token`) are not credentials and carry neither key, rather than carrying invented ones — which is also why the container SDK's slot lookup skips them.

## Why Whitelist Over Blacklist

- **Blacklist risk**: A new field added to the database (e.g., `internal_user_id`) would be automatically exposed to agents unless someone remembers to add it to the exclusion list
- **Whitelist safety**: New fields are automatically excluded — a developer must explicitly add them to the allowed list, which gets caught in code review

## OAuth-Specific Security

### Why No Refresh Tokens in Agent Environment?

1. **Backend handles refresh** - Token refresh happens automatically before each stream; agent always gets a fresh access token
2. **Reduced attack surface** - If an agent container is compromised, the attacker only gets a short-lived access token (~1 hour); the long-lived refresh token remains secure in the backend database
3. **Simplified agent logic** - Agent doesn't need OAuth refresh logic; just uses the provided access token like any other credential

## Adding New Credential Types

When adding a new credential type, the whitelist must be explicitly updated:

1. Define the database model and add to `CredentialType` enum
2. Add whitelist entry to `AGENT_ENV_ALLOWED_FIELDS` — only include fields the agent needs
3. Add redaction rules to `SENSITIVE_FIELDS` for README generation, and mirror them in the in-container `credential_guard.py` map (a unit test checks the OAuth types)
4. Never include refresh tokens, client secrets, or backend-only API keys
5. Test that sensitive fields are excluded from agent environment output

## Security Audit Checklist

- All credential types have an `AGENT_ENV_ALLOWED_FIELDS` entry
- OAuth types do NOT include `refresh_token` or `client_secret`
- Non-OAuth types only include fields needed for agent function
- New credential types reviewed for security before merging
- Agent environment tests verify filtering works correctly

## Related Docs

- [Agent Credentials](agent_credentials.md) - Parent feature: credential lifecycle, sync rules, redaction
- [Agent Credentials Tech](agent_credentials_tech.md) - File locations, services, methods
- [OAuth Credentials](oauth_credentials.md) - OAuth flow, token refresh lifecycle, CSRF protection
- [SSH Key Credentials](ssh_key_credentials.md) - Full security model for the ssh_key type: private key delivery path, orphan reconciliation, known_hosts seeding
- [SSH Key Credentials Tech](ssh_key_credentials_tech.md) - Service layer methods, agent-env implementation, frontend components
