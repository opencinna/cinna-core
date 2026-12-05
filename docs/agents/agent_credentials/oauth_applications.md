---
feature: oauth_applications
domain: agents
one_liner: "Admin-registered generic OAuth 2.0 providers (for example a company Odoo) that users authorize as oauth2_app credentials and agents use through short-lived access tokens."
docs:
  tech: oauth_applications_tech.md
affects: [agent_credentials]
---
# OAuth Applications

## Purpose

Google is not the only OAuth provider users want their agents to reach. An administrator registers any standards-based OAuth 2.0 provider once (endpoints, client id and secret, scopes) as an **OAuth Application**. Users then create an `oauth2_app` credential, pick one of the enabled applications, authorize in the provider's own consent screen, and the platform stores, refreshes and syncs the tokens exactly as it does for Google credentials. See [OAuth Credentials](oauth_credentials.md) for the shared flow and refresh lifecycle.

## Roles

- **Administrator (superuser)** - manages the registry in the admin area (`/admin/oauth-apps`, sidebar entry in the admin menu). Registers, edits, disables and deletes applications.
- **User** - sees only enabled applications (name, description, API base URL, the Service URIs they serve) in the Add Credential picker's "Applications" group and on the credential detail page. Never sees endpoints, client id or secret.
- **Agent** - receives the access token and the application's non-secret parameters, never the refresh token or client secret.

## Administrator flow

1. Open the OAuth Applications admin page. The page shows the **redirect URI** to register at the provider (the same value as `GOOGLE_CREDENTIALS_REDIRECT_URI`, returned as `redirect_uri`; it is also present when no application exists yet, so the create wizard can show it first).
2. Add an application. Optionally paste the provider's issuer URL and use **Discover**: the backend tries RFC 8414 (`/.well-known/oauth-authorization-server`) and then `/.well-known/openid-configuration` and prefills authorization, token, userinfo and revocation endpoints and supported scopes. Nothing is saved by discovery.
3. Fill in name (unique), optional description, authorization and token endpoints (http or https), optional userinfo, revocation and `api_base_url`, client id, client secret, default scopes, token endpoint auth method, PKCE and `agent_params`.
4. Register the redirect URI and client at the provider.
5. Later edits: change any field; the client secret is write-only (omitted or `null` keeps it, an empty string clears it). Changing `name`, `api_base_url`, `agent_params` or `enabled` re-syncs every agent linked to a credential of the application, so running environments see the change on the next sync.

### Rules for the client registration

- `token_endpoint_auth_method` is `client_secret_basic` (default), `client_secret_post` or `none`. The two secret-based methods need a client secret; `none` is a public client, must use PKCE and must not hold a secret. A violation is a 422.
- `use_pkce` defaults to true (S256 code challenge).
- Scopes are a space-separated list; whitespace is normalised.
- `agent_params` is a non-secret JSON object (at most 4096 bytes serialized) handed to agents, for example the Odoo database name.
- Browser-facing and backend-facing hosts may differ. Local Odoo example: the authorization endpoint is `http://localhost:9055/...` (opened in the user's browser) while the token and userinfo endpoints are `http://host.docker.internal:9055/...` (called by the backend inside Docker). Endpoints are stored verbatim.
- There is no egress guard on these URLs: only superusers can set them.

### Issuer and Service URIs (`match_uris`)

Each application records the provider's `issuer` (optional; the create wizard posts the value it got from **Discover**, and the edit form can re-discover and save it) and a list of **Service URIs** (`match_uris`) it serves, for example `https://odoo.example.com`. They are how a credential slot that names a service (an `oauth2_app` slot in a plugin or skill) finds the right application.

- On create, an omitted or empty list defaults to `[issuer, api_base_url]` (empty and duplicate entries dropped). After that the list is admin-owned: editing `api_base_url` does not rewrite it. On edit, omitting the field keeps it and sending `[]` resets it to the defaults. Existing applications were backfilled with `[api_base_url]`.
- Limits: at most 20 entries, each at most 2048 characters and carrying a host; anything else is a 422.
- **Match rule.** Both sides are normalised to `host[:port]/path` (scheme, userinfo, query and fragment dropped, host lowercased, ports 80/443 dropped, trailing `/` stripped). A slot matches a URI when it equals it or sits under it (`odoo.example.com/api` is under `odoo.example.com`). Only enabled applications match; the longest matching URI wins, ties go by name.
- Users read the match through `GET /api/v1/oauth-apps/match?service_uri=...` (the ranked enabled applications, 422 `invalid_service_uri` when the value has no host).
- **Auto-binding.** When a plugin or skill install creates an `oauth2_app` placeholder credential, the application is preselected only if exactly one enabled application matches the slot; with none or several, the user picks.
- Creating, editing, enabling or deleting an application invalidates the addons directory cache, because the directory shows the matched application per slot ([Addons Directory](../../application/addons_directory/addons_directory.md)).

### Disable versus delete

- **Disable** (`enabled = false`) is the safe off switch. The application disappears from the picker. Existing credentials stay, but authorizing, manual refresh and the agent token endpoint answer 409 `oauth_app_disabled`; automatic refresh (sync, stream, sweep) fails with `app_disabled` without calling the provider and without touching the stored tokens. Re-enabling restores everything at once. A disabled application's entry in an agent's `credentials.json` has no `access_token` and carries `unavailable_reason: "oauth_app_disabled"`.
- **Delete** is refused with 409 `oauth_app_in_use` (including `credential_count`) while any credential, of any owner, uses the application. The foreign key is `ON DELETE RESTRICT`, so a concurrent create cannot slip past the check either.

## User flow

1. **Add Credential**, then pick an application in the "Applications" group (one pill per enabled application). A credential of type `oauth2_app` is created with that application.
2. On the credential detail page the user clicks Authorize, goes through the provider's login and consent, and returns connected. The page shows the application name, the identity the provider returned (from its userinfo endpoint) and the token status.
3. Until a grant exists (`expires_at` and `granted_at` both null) the credential is "no grant yet" and unavailable to agents.
4. Re-authorize at any time. The application of a credential can be changed only while it holds no access token; after the first grant a posted different application is ignored. To switch providers create a new credential.
5. If the application was disabled or deleted after the list loaded, the picker shows a toast and refreshes the list.

Credentials created from the command line (CLI drafts) start with no application (`oauth_app_id` NULL); the user picks one on the detail page before authorizing. Bundle and template placeholders are force-private for this type: they carry no application and start with an empty blob; the installer picks an application and authorizes ([Credential Sharing](credential_sharing.md)).

## What agents see

An `oauth2_app` entry in `credentials.json` carries exactly: `access_token`, `token_type`, `expires_at`, `scope`, `granted_user_email`, `granted_user_name`, `api_base_url`, `agent_params`, `oauth_app_name`, `identity`. Never `refresh_token`, client secret or refresh bookkeeping. Two groups:

- **Copied at grant time** (per user, stored in the credential): tokens, `scope`, `identity` (the full userinfo object; empty when the application has no userinfo endpoint), `granted_user_email` (`identity.email`, falling back to `identity.preferred_username`) and `granted_user_name` (`identity.name`).
- **Resolved from the application at materialization** (never stored in the credential): `api_base_url`, `agent_params`, `oauth_app_name`. Admin edits therefore reach agents on the next sync.

See [Credentials Whitelist](credentials_whitelist.md).

### Example: an agent listing partners in Odoo

Cloud agent environment (the credential is linked to the agent; `cred_id` is its id and `creds` the parsed `credentials.json`):

```python
import xmlrpc.client
from core.cinna_api import credentials

tok = credentials.access_token(cred_id, min_ttl=300)   # refreshes through the platform if needed
c = creds[cred_id]["credential_data"]                  # the whitelisted entry
uid, db = int(c["identity"]["sub"]), c["agent_params"]["db"]
xmlrpc.client.ServerProxy(f"{c['api_base_url']}/xmlrpc/2/object").execute_kw(
    db, uid, tok, "res.partner", "search_read", [[]], {"fields": ["name"], "limit": 5})
```

If the application is disabled the call raises `CredentialRefreshError` with code `oauth_app_disabled`; relay `str(exc)` to the user.

Local agent (Cinna Desktop and the local agent kit, no platform folder structure; see the kit guide [04-credentials](../../local_agent_kit/guides/04-credentials.md)):

```python
import xmlrpc.client
from cinna_credentials import require_credential

c = require_credential("<slot>")          # the whole entry: access_token, identity, agent_params, api_base_url
uid, db = int(c["identity"]["sub"]), c["agent_params"]["db"]
xmlrpc.client.ServerProxy(f"{c['api_base_url']}/xmlrpc/2/object").execute_kw(
    db, uid, c["access_token"], "res.partner", "search_read", [[]], {"fields": ["name"], "limit": 5})
```

OAuth types need the platform locally too (no `.env` fallback): Desktop brokers the token through Core.

## Integration points

- [OAuth Credentials](oauth_credentials.md) - authorize, callback, refresh, agent access-token endpoint are shared with Google; the provider is resolved per credential.
- [Credentials Whitelist](credentials_whitelist.md) and [Credential Security Hardening](credential_security_hardening.md) - the whitelist row and the in-container token redaction.
- [Agent Plugins](../agent_plugins/agent_plugins.md) and [Addons Directory](../../application/addons_directory/addons_directory.md) - an `oauth2_app` slot of a marketplace plugin is matched to an application by its Service URI.
- [Add Credential Widget](add_credential_widget.md) - the Applications group.
- [Credential Sharing](credential_sharing.md) and [Agent Bundles](../agent_bundles/agent_bundles.md) - force-private placeholders.
- [Desktop Credentials](../../application/desktop_credentials/desktop_credentials.md) - `oauth2_app` is a Core-brokered compatible type.

## Edge cases

- Userinfo configured but failing (non-200, not a JSON object, over 16 KiB): the callback fails with 400 "Failed to fetch user info from the provider"; the state is already consumed, the user retries.
- Provider token responses are capped at 64 KiB, discovery at 256 KiB; larger bodies abort the request.
- A callback whose state was created for a different application than the credential now holds is rejected as an invalid state.
- Revocation at the provider on delete or re-authorize is not performed (`revocation_endpoint` is stored only).

## Changelog

- Plugin credential slots: `issuer`, `match_uris`, the match rule and `/oauth-apps/match`; placeholder auto-binding. See [Plugin Marketplaces](../../application/plugin_marketplaces/plugin_marketplaces.md).
- Initial release: registry, discovery, `oauth2_app` credential type, PKCE, agent whitelist, desktop support, kit contract 1.34.0.
