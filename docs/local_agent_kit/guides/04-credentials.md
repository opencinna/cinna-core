# 04 — Credentials

## Read this when

The workflow calls any external system that needs a token, login, key or OAuth
grant. Read it at the moment the need appears — not earlier, and not after a script
is already reading a file directly.

## The hard rules

1. **Never print, echo, log or paste a credential value.** Not into chat, a commit,
   a report, `STATUS.md`, an error message or a debug line.
2. **Never read `credentials/.env` or `credentials/credentials.json` in the
   conversation.** Only scripts read them, and only through the shim.
3. `credentials/` is **never** copied to the cloud, exported, or pushed anywhere.
4. If a credential the agent needs is missing, name the slot and stop. Never guess,
   never substitute a test value. An empty optional field (such as `api_token_type`
   on a bearer token) is not a missing credential.
5. **When Cinna Desktop has locked this agent's credentials:** This agent's
   credentials are locked. Ask the user to enter values in Cinna (Finish setup),
   never by editing files in credentials/. Read files with
   `credential_file_path(...)`, never by path.

If the user pastes a secret into the chat, tell them to put it in
`credentials/.env` instead, and do not repeat it back.

## The three moving parts

| Part | File | Contains |
|------|------|----------|
| **Declaration** | `cinna-agent.json` `credentials[]` | slot name, platform type, description, `env_prefix`, `fields`. No values. |
| **Values** | `credentials/.env` (git-ignored) | the actual secrets, locally only. |
| **Documentation** | `credentials/README.md` | redacted description of each slot and what it is for. |

Plus `credentials/.env.example`, which is committed and lists variable names with
empty values.

## 1. Declare the slot

```json
{
  "name": "billing-inbox",
  "type": "email_imap",
  "description": "Read-only IMAP access to the billing mailbox.",
  "env_prefix": "BILLING_INBOX_",
  "fields": ["host", "port", "login", "password", "is_ssl"]
}
```

`env_prefix` must be upper case and end with `_`. The local variable name for each
field is `<env_prefix><FIELD IN UPPER CASE>` — so `BILLING_INBOX_HOST`,
`BILLING_INBOX_PORT`, and so on.

`fields` lists what this slot needs, not everything the type can hold. Most HTTP
APIs take a plain bearer token, and that slot declares one field and one variable:

```json
{
  "name": "vendor-api",
  "type": "api_token",
  "description": "Read access to the vendor's REST API.",
  "env_prefix": "VENDOR_",
  "fields": ["api_token"]
}
```

`credentials/.env` then has a single line, `VENDOR_API_TOKEN=`. Add `api_token_type`
and `api_token_template` only when the API wants another header (see the
`api_token` row below).

### An API token with parameters or another auth scheme

Some APIs want more than a bearer token: HTTP Basic auth with an account email
as the username, the token as a query parameter, or an extra value such as a
region or a client secret. Since contract 1.39.0 an `api_token` slot says so with
two optional keys:

```json
{
  "name": "vendor-api",
  "type": "api_token",
  "description": "Read access to the vendor's REST API.",
  "env_prefix": "VENDOR_",
  "fields": ["api_token"],
  "auth": {"scheme": "basic", "username": "{param.email}"},
  "declared_fields": [
    {"key": "email", "label": "Account email", "required": true, "secret": false,
     "placeholder": "name@company.com"}
  ]
}
```

- `auth.scheme` is `bearer` (the default), `custom` (with `template`, e.g.
  `X-API-Key: {TOKEN}`), `basic` (with `username`, required) or `query` (with
  `query_param`, required, e.g. `api_key`). `template` and `username` may hold
  `{TOKEN}` and `{param.<key>}`; nothing else is syntax.
- `declared_fields` lists the extra parameters, in the order the user is asked
  for them. `key` is lower case (`^[a-z][a-z0-9_]{0,39}$`), `label` defaults to
  the key, `required` defaults to true, `secret` to false. A secret field never
  has a `default`. In a plugin's `.cinna-plugin/plugin.json` the same list is
  called `fields`; here `fields` already is the list of payload field names.
- `kit.py validate` warns on a malformed `auth` or `declared_fields` and on a
  `{param.<key>}` that is not a declared field.

The matching `.env` names are `<P>API_TOKEN_TYPE` (the scheme),
`<P>API_TOKEN_TEMPLATE`, `<P>BASIC_USERNAME`, `<P>QUERY_PARAM_NAME`, and
`<P>PARAM_<KEY in upper case>` for each parameter:

```
VENDOR_API_TOKEN=
VENDOR_API_TOKEN_TYPE=basic
VENDOR_BASIC_USERNAME={param.email}
VENDOR_PARAM_EMAIL=
```

A parameter is secret when its declared field says `"secret": true`; the value is
masked in forms and redacted from cloud output; scripts must not print it. On an
unconfigured slot `credential_param(slot, key, required=False)` returns `None` in
the kit but raises `CredentialMissing` in the cloud env SDK.

### A slot that arrived with a plugin or skill

When the agent's **own** scripts or dashboard components read a credential slot that
arrived with a plugin or an installed skill, declare that slot in the agent's own
`cinna-agent.json` `credentials[]` too, with the same `type` and the same
`service_uri` (the plugin or skill calls it `slot`):

```json
{
  "name": "company-account",
  "type": "oauth2_app",
  "service_uri": "https://do.example.com",
  "description": "The user's company account, read by this agent's own scripts."
}
```

The plugin's declaration covers only the plugin. The agent's code still needs the
credential after the plugin is removed, and when the agent is shared or moved to the
cloud. It names the same credential: do not create another one or ask for a second
sign-in.

What the cloud does with the entry:

- **Installing the agent as a bundle:** the install screen suggests the user's
  credential with the same `type` and `service_uri`.
- **`cinna agent import`** (guide 11) matches an existing credential by `name` and
  `type`, not by `service_uri`. Give the entry the existing credential's name when you
  know it. Otherwise the import attaches an empty draft: have the user attach the
  connected credential and delete the draft instead of signing in again.
- **Removing the plugin** keeps a connected credential linked to the agent. One that
  was never filled in is unlinked even though the manifest declares it.

## 2. Pick the platform type

Use one of the platform's credential types, so the slot maps 1:1 when the agent goes
cloud. These are the values `type` may take:

| Type | Fields | Notes |
|------|--------|-------|
| `email_imap` | `host`, `port`, `login`, `password`, `is_ssl` | Reading mail. |
| `email_smtp` | `host`, `port`, `username`, `password`, `from_email`, `use_tls`, `use_ssl` | Sending mail. |
| `odoo` | `url`, `database_name`, `login`, `api_token` | Odoo XML-RPC / JSON-RPC. |
| `api_token` | `api_token`; for a custom header also `api_token_type`, `api_token_template` | Generic HTTP API. A bearer token needs only `api_token`: no type means `Authorization: Bearer <token>`. For another header set `api_token_type` to `custom` and `api_token_template` to its shape with `{TOKEN}`, e.g. `X-API-Key: {TOKEN}`. For HTTP Basic auth or a query parameter, and for extra parameters, see "An API token with parameters or another auth scheme" in §1. Scripts receive `http_header_name` and `http_header_value` (or `http_query_name` and `http_query_value` for the `query` scheme) and `params`, see §4. |
| `google_service_account` | the service-account JSON fields (`project_id`, `private_key`, `client_email`, …) | Server-to-server Google access. |
| `ssh_key` | `public_key`, `private_key`, `fingerprint`, `key_type` | SSH / git access. |
| `gmail_oauth`, `gmail_oauth_readonly` | `access_token`, `token_type`, `expires_at`, `scope`, `granted_user_email`, `granted_user_name` | Cloud, and Cinna Desktop when the credential is created in Cinna Desktop (New in Attach credential) or on the platform and attached. |
| `gdrive_oauth`, `gdrive_oauth_readonly` | `access_token`, `token_type`, `expires_at`, `scope`, `granted_user_email`, `granted_user_name` | Cloud, and Cinna Desktop when the credential is created in Cinna Desktop (New in Attach credential) or on the platform and attached. |
| `gcalendar_oauth`, `gcalendar_oauth_readonly` | `access_token`, `token_type`, `expires_at`, `scope`, `granted_user_email`, `granted_user_name` | Cloud, and Cinna Desktop when the credential is created in Cinna Desktop (New in Attach credential) or on the platform and attached. |
| `gmeet_oauth`, `gmeet_oauth_readonly`, `gtasks_oauth` | `access_token`, `token_type`, `expires_at`, `scope`, `granted_user_email`, `granted_user_name` | Cloud, and Cinna Desktop when the credential is created in Cinna Desktop (New in Attach credential) or on the platform and attached. |
| `oauth2_app` | `access_token`, `token_type`, `expires_at`, `scope`, `granted_user_email`, `granted_user_name`, `api_base_url`, `agent_params`, `oauth_app_name`, `identity` (never `refresh_token`) | Cloud, and Cinna Desktop when the credential is created in Cinna Desktop (New in Attach credential) or on the platform and attached. |
| `agent_api` | `base_url`, `spec_url`, `token` | Another agent's REST API. Never typed in `.env`: see below. |
| `file` | `filename`, `mime_type`, `size`, `sha256` (never the content) | One secret file, such as a certificate or a keystore: "Secret file" in the web app, at most 1 MiB per file and 10 MiB per agent. The host delivers the file; read it with `credential_file_path` / `credential_file_bytes`, see §4. Never typed in `.env`. |

**OAuth types need the platform.** The platform holds the Google refresh token and
never hands it to the computer; only a short-lived access token arrives. Read it with
`access_token(...)` (§4), which refreshes it when it is close to expiry, in Cinna
Desktop and in the cloud alike, instead of reading the `access_token` field once and
holding it. Call it again right before a long batch. Until the user
finishes Google consent the slot is unavailable with `pending_authorization`; after
Google revokes the grant it is `reauthorization_required` until the user reconnects;
`token_unavailable` means Google did not issue a token just now, so try again later.
An `oauth2_app` credential works the same way, but the provider is not Google: it
can be any OAuth application an administrator registered on the platform (for
example a company Odoo). It has the same refusals, plus `oauth_app_disabled` when the
administrator switched the application off (the entry then has no `access_token`).
`api_base_url` and `agent_params` come from the application, `identity` is the
provider's userinfo for the user who granted access. There is no `.env` fallback for
`oauth2_app`: OAuth types need the platform. §4 has an Odoo example.

**Which OAuth application an `oauth2_app` slot uses.** Every OAuth application has a
unique **default Service URI**, a reverse-domain id such as `com.example.do` (shown
to administrators and on the credential). An enabled application whose default
Service URI equals the slot exactly is chosen first. Otherwise the slot selects the
enabled OAuth application whose `match_uris` cover the slot URI. Both sides are
compared as `host[:port]/path`: the scheme is ignored, the host is lowercased, default
ports (80, 443) and a trailing `/` are dropped. A match URI covers the slot when it
equals it or is a prefix of it ending at a `/` boundary (`do.example.com` covers
`do.example.com/api`, but not `do.example.com.evil` or `do.example.comx`), and the
longest match wins. An administrator sets `match_uris` on the application (by
default its issuer and API base URL). A provider URL such as
`https://do.example.com` still selects the application through `match_uris`, but
the credential that fills a slot is found by exact `service_uri` equality, and a
credential bound to an application carries that application's default Service URI.
A slot that still names a URL does not find those credentials. So declare the
application's default Service URI as the slot (`service_uri` in `cinna-agent.json`,
`slot` in a skill or plugin), for example `com.example.do`. With exactly one
matching application Cinna connects with it and asks nothing, with several the user picks among them, and with
none the user is told to ask an administrator. Cinna Desktop asks the platform
(`GET /api/v1/oauth-apps/match?service_uri=<slot>`) rather than applying the rule
itself.

There is no consent flow inside the agent folder and nothing to type in `.env`. If the
user has no platform account, use `google_service_account` instead, which works fully
locally.

An `agent_api` slot works locally only with an **issued key** (an API key a
producer's owner gave the user), attached in Cinna Desktop and matched by its
`service_uri` (by default `<producer-slug>-api`); call it with
`agent_api_session("<slot>")` from `scripts/cinna_credentials.py`, which sends the
key only to the producer.

**When the API cannot do what the user needs, ask for it.** Every `agent_api`
connection and issued key can file a *capability request* with the producer's
owner, who sees it in their Improvement Requests and can have their agent extend
the API:

1. Draft it: a short `title`, the `need` in plain words, and if you can, a
   `proposed_endpoint` plus an `example_request` / `example_response`.
   The body is exactly these keys, and any other key is refused with 422:
   `title` (3–200 chars), `need` (≤ 4000), and optional `proposed_endpoint`
   `{method, path, params: [{name, in, type, description}], response_fields:
   [{name, type, description}]}`, `example_request` and `example_response`
   (**strings**, e.g. JSON text, not objects), `spec_version_seen`. A 422's
   `detail` lists the `errors` and the `expected` shape.
2. **Show the user the draft and submit only after they confirm.** It goes to
   another person.
3. Submit with `spec_version_seen` set to the `info.version` of the spec you read.
   In the cloud: `api = credentials.agent_api_session("<slot or credential id>")`
   (from `core.cinna_api`; a connection made on the platform has no slot, so
   pass its id from `credentials/README.md`), then
   `api.file_capability_request(title, need, ...)`.
   Anywhere else: `POST <base_url>/_cinna/improvement-requests` with the same
   bearer (a cloud entry also carries the URL as `improvement_requests_url`).
   Limits: 10 a day per API, 30 a day overall; a 429 carries `Retry-After`.
   From the account workspace you can instead use the CLI, which files with the linked
   connection so the token stays on the platform: `cinna agent-api connections <agent>`
   shows each connection's `improvement_requests_url` and `sdk_lookup`, and
   `cinna agent-api request file|list` files or lists requests (these verbs need
   cinna-cli 0.7.0 or newer).
   A 403 "requires the '<scope>' scope" through a shared connection means the
   producer's owner must add that scope to the connection (they can choose scopes on
   it), or grant you; the `scopes` the connections listing reports are the effective
   set and `connection_scopes` is what the connection itself adds. A call through a
   scoped connection carries those scopes even when the caller is anonymous.
4. Later, `api.capability_requests()` (or `GET` the same URL) lists your requests
   with `status` and the owner's `resolution_note`. When one is `completed`,
   re-read the spec before writing code against the new capability.

## 3. Fill the values

```bash
cp credentials/.env.example credentials/.env
```

Then let the **user** fill in `credentials/.env`. Add the variable names to
`.env.example` yourself (names only, values empty) so the user knows what to enter.

Verify it cannot leak:

```bash
git check-ignore -v credentials/.env    # must print a matching ignore rule
git status --short credentials/         # must never list .env
```

The scaffold's `.gitignore` already covers it. If the check fails, fix the ignore
rules before continuing.

## 4. Use it from a script

Always through `scripts/cinna_credentials.py`. Never open the files yourself.

```python
from cinna_credentials import require_credential

cfg = require_credential("billing-inbox")      # by slot name
# or: require_credential("email_imap")         # by platform type

conn = imaplib.IMAP4_SSL(cfg["host"], cfg["port"]) if cfg["is_ssl"] else \
       imaplib.IMAP4(cfg["host"], cfg["port"])
conn.login(cfg["login"], cfg["password"])
```

An `api_token` slot reaches a script as a ready header: `http_header_name` and
`http_header_value` (plus `service_uri` in the cloud). The platform builds them from
the token and template, and the shim builds them the same way from `.env`, so send
the pair as it is and never assemble a header from the raw token:

```python
from cinna_credentials import api_token_headers

headers = api_token_headers("vendor-api")   # {"Authorization": "Bearer …"}
# or: cfg = require_credential("vendor-api")
#     headers = {cfg["http_header_name"]: cfg["http_header_value"]}
resp = requests.get(url, headers=headers, timeout=30)
```

`api_token_auth` works for every scheme, the `query` one included, which has no
header (`api_token_headers` refuses it with "uses query auth; use
api_token_auth()"). Extra parameters come from `credential_param`:

```python
from cinna_credentials import api_token_auth, credential_param

auth = api_token_auth("vendor-api")   # {"headers": {...} or {}, "query": {...} or {}}
region = credential_param("vendor-api", "region")                     # raises when missing
team = credential_param("vendor-api", "team", required=False)         # None when missing
resp = requests.get(url, headers=auth["headers"], params=auth["query"], timeout=30)
```

A missing required parameter raises `CredentialError` with "credential
'vendor-api' has no parameter 'region'. Add it under Advanced parameters." (from
`credentials/.env` it also names the variable). The delivered payload carries
`auth_scheme`, `params` (`{key: value}`, secrets included) and
`secret_param_keys`; never print a value whose key is in `secret_param_keys`. In a
cloud agent's own app code the same helpers are methods:
`credentials.api_token_auth(slot)`, `credentials.credential_param(slot, key)`
(`from cinna_api import credentials, CredentialError`).

An OAuth slot (the Google types and `oauth2_app`) is used through a fresh access
token. In the agent's own scripts:

```python
import xmlrpc.client
from cinna_credentials import access_token, require_credential

d = require_credential("odoo")            # the slot's fields: identity, agent_params, api_base_url
tok = access_token("odoo", min_ttl=300)   # slot name, service URI, credential id or name
uid, db, url = int(d["identity"]["sub"]), d["agent_params"]["db"], d["api_base_url"]
xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/object").execute_kw(
    db, uid, tok, "res.partner", "search_read", [[]], {"fields": ["name"], "limit": 5})
```

A skill script (cloud, and Cinna Desktop's skill runtime) uses the platform SDK
instead. Its `require_slot` returns the **whole entry**; the whitelisted fields live
under `credential_data`, and `access_token` takes the entry's `id`:

```python
from core.cinna_api import credentials

e = credentials.require_slot("https://do.example.com")   # id, type, service_uri, credential_data
d = e["credential_data"]
tok = credentials.access_token(e["id"], min_ttl=300)
```

(`cinna_credentials.require_slot` / `require_credential` return those fields
directly, with no `credential_data` level.) Both `access_token` calls have the same
signature, `access_token(credential_id, *, min_ttl=300) -> str`: `min_ttl` is
clamped to 0..1800 seconds; the delivered token is returned when it has more than
`min_ttl` left, with no network; otherwise a fresh one is asked for (Cinna Desktop
serves it at `$CINNA_SLOTS_REFRESH_URL`, the cloud SDK asks the platform). When
nothing can be asked or reached, the delivered token is returned while it has not
expired. A refusal raises `CredentialRefreshError` (in `cinna_credentials`, a
`CredentialError`) whose `code` is `credential_not_linked`, `not_refreshable`,
`pending_authorization`, `reauthorization_required`, `provider_error`,
`refresh_in_progress`, `oauth_not_configured`, `oauth_app_disabled`, `unauthorized`
or `unavailable`; relay `str(exc)` to the person as it is. Outside Cinna Desktop
(`CINNA_SLOTS_REFRESH_URL` unset) the local helper never refreshes, so a script
run by hand works only until the delivered token expires.

The host passes the local helper `CINNA_SLOTS_FILE`, `CINNA_SLOTS_BROKER_URL`,
`CINNA_SLOTS_BEARER`, `CINNA_SLOTS_REFRESH_URL` and `CINNA_SLOTS_SCRATCH`; the
older `CINNA_CREDENTIALS_PATH`, `CINNA_CREDENTIALS_URL`, `CINNA_CREDENTIALS_TOKEN`,
`CINNA_CREDENTIALS_TOKEN_URL` and `CINNA_CREDENTIALS_SCRATCH` (same order) are
still read when the new one is unset or empty. The names changed because an engine
may scrub secret-looking environment names from the processes it starts.

A `file` slot is read as a file, never as fields, and never by opening a path
yourself:

```json
{"name": "client-cert", "type": "file", "filename": "client.pem",
 "description": "mTLS client certificate for the vendor API."}
```

```python
from cinna_credentials import credential_file_bytes, credential_file_path

pem = credential_file_bytes("client-cert")             # bytes, no file written
ctx.load_cert_chain(credential_file_path("client-cert"))  # for a library that wants a path
```

`name` is tried against `file` credentials only, in this order, and the first
step that matches anything decides:

1. **A declared slot** (a `credentials[]` entry named `name`): the credential whose
   `service_uri` equals the slot's `service_uri`; with no `service_uri`, the one
   whose display name equals the slot name, then the one whose `service_uri`
   equals the slot name.
2. **No declared slot**: the credential whose display name equals `name`, then
   the one whose `service_uri` equals `name`, then (the literal name `file`)
   every `file` credential.
3. The slot's optional `filename`, matched against the stored file's name.
4. A credential id.
5. The file's original name.

A step that matches only unusable credentials (not filled, or not delivered)
raises `CredentialError` with the reason and does not fall through to the next
step. Two usable matches at one step raise `CredentialError` naming their ids
rather than guess; ask for it by credential id. A file that is not attached,
not filled, or missing on disk raises `CredentialError` too. The
platform keeps each file to 1 MiB and an agent's files to 10 MiB together. Your
own files in `credentials/` are never read this way: attach the file as a
credential in Cinna instead. Prefer `credential_file_bytes` when the library takes
bytes; the path form may write a file (see below).

`get_credential()` returns `None` when the slot is unconfigured;
`require_credential()` raises with a message that names the slot and where to fix it
— and never contains a value.

**When Cinna Desktop locks the agent's credentials.** The folder then keeps no
credential files; the shim asks the app for them when a script needs them, so
the same call sites work unchanged. Two things differ for a script author:

- A locked or declined read raises `CredentialLocked`, a subclass of
  `CredentialError`, so `except CredentialError` already catches it. It, and any
  other broker error, raises even from `get_credential(..., required=False)` and
  `has_credential`: a default is never a stand-in for a declined credential. Let
  it reach the person (it says what to do) instead of falling back to a guess.
- A library that wants a service-account key file gets a path from
  `service_account_file_path("gcp")`. Prefer passing the key as a dict
  (`get_credential("gcp")` or `require_credential("gcp")`, then your library's
  from-info call): the path form writes a `0600` file for the lifetime of the
  process, and fails when the app offers no scratch folder. When the app has
  locked again and removed that folder, the call raises `CredentialLocked`
  rather than make it again.
- `credential_file_path("client-cert")` works the same way: it writes the file
  (`0600`) under the app's scratch folder for the lifetime of the process and
  fails without one, while `credential_file_bytes` writes nothing.

**Why the shim exists.** In the cloud the platform injects
`credentials/credentials.json` and there is no `.env`. The shim prefers that file
when it exists and falls back to `.env` locally, so the same call site works in both
runtimes. That is the whole portability story: change nothing at import time.

Value types are normalised for you: `true`/`false`/`yes`/`no` become booleans,
`port` becomes an int, everything else stays a string. A real environment variable
of the same name overrides the file, so a one-off run needs no edit.

## 5. Document the slot

Add a subsection to `credentials/README.md`: what the credential is for, which
scopes or permissions it needs, and a table of field → variable name. **Redacted
only** — never a value, not even a partial one.

## Cloud mapping

At import time each declared slot becomes a platform credential *draft*: the CLI
creates it by name and type and prints a setup URL. The user opens that URL and
enters the secret in the browser. **Secrets never travel through the CLI, the
manifest or the workspace copy.** See `11-go-cloud.md`.

If the user already has a credential of that name, it is shared with the agent
instead of being recreated.

## Done when

- Every external system the agent touches has a slot in `cinna-agent.json` with a
  real platform `type`, an `env_prefix` and a `fields` list of what the slot needs —
  `["api_token"]` alone for a bearer token.
- `credentials/.env.example` lists every variable the slot needs, with empty values,
  and no variable for an optional field the slot does not use.
- `credentials/README.md` describes every slot, redacted.
- `git check-ignore credentials/.env` matches, and `git status` never shows it.
- Every script gets its secrets via `cinna_credentials.py`; `grep -rn "\.env" scripts/`
  finds nothing but that module.
- An OAuth slot is read with `access_token(...)` right before each batch, never from
  its `access_token` field.
- No credential value appears anywhere in the conversation, the repo or `STATUS.md`.
