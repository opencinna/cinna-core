# Kit changelog

Conventions that changed between kit versions. Read this after every
`kit.py refresh` that reports a new version. Newest entry first.

Your current kit is version `{{KIT_VERSION}}`.

Entries are headed by the **contract version** they belong to — the number in
`CONTRACT_VERSION`, in `kit.json`'s `contract_version`, and in every manifest
this kit scaffolds. The kit version above is a different number answering a
different question: it moves with every guide, template and tool change, and it
gates nothing.

The contract version is a semantic version. **Major** bumps are breaking — a
folder role moved, or a manifest field changed meaning; a tool whose major is
older than the folder's must refuse to operate it and ask to be updated.
**Minor** bumps are additive and safe to ignore. See "Compatibility" below.

## 1.44.0 — messages from cloud agents and the CLI (drafts)

Additive. Every 1.x folder stays valid, and nothing in it changes. The tool's
name, description and `inputSchema` are the same, so the tool Cinna Desktop
registers still matches.

### Changed

- **`protocols/messages.schema.json`**: cloud agents now have `messages_send`
  too, and the Cinna CLI prepares messages the same way. They don't wait for the
  user: the call prepares a draft for the user to approve and returns at once.
  - `result.status` gains `pending`: prepared for the user to approve, nothing
    sent yet, don't call again. `result.draft_id` (optional) names the draft.
  - New top-level `x-hosts` says which host blocks and which results it returns:
    `desktop` blocks and returns `sent`, `declined` or `failed`; `cloud` and
    `cli` don't block and return `pending` or `failed`.
  - The `reply_to` note says where the id is: the `Message id:` line of the
    opened `message.md`.
- In the cloud, the outcome reaches the agent later as a `[Cinna]` message in
  the same chat: sent (and whether the user edited it), declined, or expired
  after 7 days.

### Hosts

- Cinna Desktop keeps returning only `sent`, `declined` and `failed`. Its parity
  check must accept `pending` in the result enum, the optional `draft_id`, and
  the `x-hosts` key.

## 1.43.0 — message files from storage

Additive, Cinna Desktop only. Every 1.x folder stays valid, and nothing in it
changes.

### Changed

- **`protocols/messages.schema.json`**: the `files` description now says that
  files under `app-data/storage/` can be attached; the rest of `app-data/` is
  still refused, as are secrets inside storage (`credentials/`, `.git/`,
  `.claude/`, `.env*`, `.pem`/`.key`, `node_modules/`). The match
  is case-insensitive. The tool's input shape is the same.

### Hosts

- Cinna Desktop lets those paths through its own file check, as the server does.

## 1.42.0 — messages to another person

Additive, Cinna Desktop only. Every 1.x folder stays valid, and nothing in it
changes.

### Added

- **`protocols/messages.schema.json`** (`kit.json` → `protocols.messages`): one
  tool, `messages_send {to, title, summary, body, files?}`, on the `cinna`
  server. It sends a message with files to another person on the same Cinna, and
  only when the user explicitly asks. Every call waits for the user's approval,
  and there is no tool to list or read messages. Cloud agents don't have it.

### Hosts

- Cinna Desktop registers `messages_send` where the signed-in Cinna advertises
  `messages: 1` in `/.well-known/cinna-desktop`.
- `reply_to` is not in the tool's `inputSchema`. Add it from
  `x-conditional-properties` only in a chat where a message was opened.

## 1.41.0 — GitHub access for cloud agents

Additive. Every 1.x folder stays valid, and nothing in it changes: guide 15 only.

In the cloud, Cinna now signs `gh` and `git` in to the repositories an agent's
plugins need, as Cinna Desktop does, and writes `CINNA_REPOS_FILE`.

### Changed

- **Guide 15**, "In the cloud": the same commands work, while the agent's owner is
  running it.

## 1.40.0 — repositories and MCP servers a plugin needs

Additive. Every 1.x folder stays valid; no folder role changes. Older tools
accept the new keys, because the schemas allow unknown keys.

A marketplace plugin can declare the repositories it works with, by role, and
the MCP servers it needs, so the user sets them up before the first turn.

### Added

- **`schema/cinna-plugin.schema.json`**: `repositories` (`[{role, url, owner?,
  access?, description?}]`, where a `url` of `null` means the user chooses) and
  `mcp` (`[{server, description?}]`), at most 10 entries each. A bad entry is
  dropped on its own with a warning; the rest of the file still counts. Guide 08.
- **`cinna-agent.json` `marketplace_plugins[].repositories`**: an object of
  `role -> https URL` holding the repositories the user chose. Hosts write it;
  nobody writes it by hand. `kit.py validate` reports anything but an object of
  strings as an error. New conformance cases:
  `marketplace-plugins-repositories-valid` and
  `marketplace-plugins-repositories-malformed`.
- **`templates/agent/scripts/cinna_repos.py`** (`HELPER_VERSION` 1.40.0):
  `require_repo(role, plugin=None)`, `list_repos()` and
  `uv run scripts/cinna_repos.py require <role>`. `kit.py validate` never asks
  for it to be catalogued in `scripts/README.md`, since a host may create it.
- **Guide 15**, "Repositories a plugin needs".

### Compatibility

- An older reader ignores both manifest arrays and the pin's `repositories`.
- Where `CINNA_REPOS_FILE` is not set, the helper raises `RepoError` with the
  code `not_in_cinna` (exit code 3) and the plugin's own instructions apply.

### Hosts

- Before each turn, write the JSON file `CINNA_REPOS_FILE` names:
  `{"schema": 1, "repositories": [{"plugin", "role", "url", "owner", "name",
  "access", "path", "cloned", "status"}]}`, every key always present. `status`
  is `ready`, `needs_choice`, `needs_sign_in`, `needs_reconnect`,
  `needs_access`, `unsupported_host` or `unknown`.
- `kit.py refresh` never touches an agent's `scripts/`. Create
  `scripts/cinna_repos.py` from the template in an agent that lacks it.

## 1.39.1 — OAuth application default Service URI as the slot

Wording only. No manifest, schema rule, helper or folder role changes.

- Every OAuth application has a unique default Service URI, a reverse-domain
  id such as `com.example.do`. An `oauth2_app` slot equal to it selects that
  application before the `match_uris` rule runs.
- A credential bound to an OAuth application now carries the application's
  default Service URI, and credentials fill a slot by exact service URI. A
  URL slot still selects the application, but no longer finds those
  credentials: declare the application's default Service URI as the slot.
  Guides 04 and 08 and the `slot` description in
  `schema/cinna-plugin.schema.json` say so.

## 1.39.0 — API token parameters and auth schemes

Additive. Every 1.x folder stays valid; no folder role changes. Older tools
accept the new keys, because the schema allows unknown keys, and an older
helper still sends bearer, custom and basic tokens through the header pair.

An `api_token` credential can carry extra parameters (an account email, a
region, a client secret) and be sent as HTTP Basic auth or as a query
parameter, besides the bearer and custom header schemes.

### Added

- **`cinna-agent.json` `credentials[].auth`** (`{scheme, template?, username?,
  query_param?}`, scheme `bearer`, `custom`, `basic` or `query`) and
  **`credentials[].declared_fields`** (`[{key, label?, description?, required,
  secret, default?, placeholder?}]`), for an `api_token` slot only. The field
  list is `declared_fields` here because `credentials[].fields` already is the
  list of payload field names; a plugin's `.cinna-plugin/plugin.json` calls it
  `fields`. `template` and `username` may hold `{TOKEN}` and `{param.<key>}`
  with `<key>` a declared field. `kit.py validate` warns (never errors) on a
  malformed `auth` or `declared_fields`, an unknown `{param.<key>}`, a missing
  `username` (basic) or `query_param` (query), and a `default` on a secret
  field. New conformance cases: `credentials-api-token-basic-declared`
  (silent) and `credentials-api-token-auth-invalid` (warns).
- **`schema/cinna-plugin.schema.json`** — `credentials[].auth` and
  `credentials[].fields`, the same shapes. A SKILL.md `credentials:` block stays
  `slot`, `type`, `description`.
- **`templates/agent/scripts/cinna_credentials.py`** (`HELPER_VERSION` 1.35.1 →
  1.39.0) — `api_token_auth(name) -> {"headers": {...} | {}, "query": {...} |
  {}}` for any scheme, and `credential_param(name, key, required=True) -> str |
  None`. A required missing parameter raises `CredentialError("credential
  '<name>' has no parameter '<key>'. Add it under Advanced parameters.")`, and
  from `credentials/.env` adds `In credentials/.env set <P>PARAM_<KEY>.` The
  cloud SDK has the same names as methods: `credentials.api_token_auth(slot)`,
  `credentials.credential_param(slot, key)`, raising `cinna_api.CredentialError`.
- **Delivered `api_token` payload** (cloud `credentials.json`, Cinna Desktop,
  the helper): besides `http_header_name` / `http_header_value`, it carries
  `http_query_name`, `http_query_value` (the `query` scheme, which has no
  header pair), `auth_scheme`, `params` (`{key: value}`, secrets included) and
  `secret_param_keys`. `service_uri` is there only when the credential has one.
- **`credentials/.env`** names: `<P>BASIC_USERNAME`, `<P>QUERY_PARAM_NAME` and
  `<P>PARAM_<KEY in upper case>` for each parameter. A parameter is secret when
  the slot's `declared_fields` say so.

### Changed

- **`api_token_headers(name)`** raises `CredentialError("credential '<name>'
  uses query auth; use api_token_auth()")` for a `query` credential instead of
  reporting a missing token. It still never returns an empty dict.
- **Guide 04** documents the schemes, parameters, `.env` names and helpers;
  `templates/agent/credentials/README.md` and `.env.example` list the new names.

### Compatibility

- An older helper given a new payload sends bearer, custom and basic tokens as
  before and ignores `params`; for a `query` credential it reports no header,
  which is safe. Scripts that read parameters should require `HELPER_VERSION`
  1.39.0 or newer.
- A new helper given an older platform's payload (no `auth_scheme`, no
  `params`) uses the header pair; `credential_param` raises the "Add it under
  Advanced parameters" message.
- A host that ignores `auth` and `declared_fields` runs the slot as a plain
  token slot. Stored credentials need no migration.

## 1.38.0 — Choose what syncs: the `sync` section

Additive. Every 1.x folder stays valid. Older tools accept the section, because
the schema allows unknown keys.

- `cinna-agent.json` gains an optional `sync` object with `auto` and
  `on_request`, arrays of workspace-relative paths. It adjusts what a cloud
  agent's workspace syncs live and what is only fetched on request. A missing or
  invalid section means the defaults. A local agent ignores it until it is
  published.
- Some paths are never synced and cannot be listed: root `credentials/`, and
  `node_modules`, `.venv`, `__pycache__`, `.cinna`, `.mypy_cache`,
  `.pytest_cache`, `.DS_Store` and version control folders (`.git`, `.svn`,
  `.hg`, `.bzr`, `_darcs`) anywhere, also in another letter case where that
  lower-cases to the same name.
- `kit.py validate` warns (never errors) on a wrong type (`null` for a list too),
  a blank or absolute path, a drive letter, an empty, `.` or `..` part, a glob or
  control character, a backslash, a leading `!`, a "never" path, or one path in
  both lists. A bad entry makes the whole `sync` section count as invalid, so the
  defaults apply.
- `kit.py validate` no longer asks a synced cloud agent's folder to be named
  after its slug: a folder called `workspace` beside `.cinna/config.json` passes.
- Guide 11 explains what syncs and the commands `cinna sync ls`, `get`, `put`
  and `scope`. They need a cinna-cli newer than 0.8.1; if `cinna sync ls` is
  missing, use `cinna exec`.

## 1.37.1 — Declare a plugin's slot when the agent's own code reads it

Wording only. No manifest, schema, helper or folder role changes.

- Guide 04 §1: when the agent's own scripts or dashboard components read a
  credential slot that arrived with a plugin or an installed skill, the agent
  declares it in `cinna-agent.json` `credentials[]` too, with the same `type`
  and `service_uri`. The `cinna-dashboards` skill and guides 08 and 14 say so.

## 1.37.0 — Capability discovery: knowledge and agents

Additive. Every 1.x folder stays valid; no manifest key or folder role changes.
Hosts that pass explicit `kinds` see no change.

- `capabilities.schema.json`: new kinds `knowledge` (an article, ref
  `knowledge:<id>`) and `agent` (refs `agent:<id>`, `agent-connector:<id>`,
  `catalog-agent:<bundle_id>`), with their source types. When `kinds` is
  omitted, agents are included, and knowledge only when `q` has 3+ characters.
- New actions `open`, `use_in_chat`, `delegate` and `install_agent`.
- Rows gain `agent` (`sub_kind` plus the id it points at) and `web_url`;
  `adds[]` gains `transport` for `mcp_server` adds.
- A search result may carry `warnings` (`knowledge_unavailable`).
- `capabilities_propose` takes an optional `brief` (up to 1000 characters):
  the request your owner's agent receives when you propose it for delegation.
- Trusted sources gain the scope `local_agent`.
- Own-agent rows carry `source.trust: "own"` (never auto-installed or remembered).
- `capabilities.schema.json`: a `ref` is at most 160 characters (was 300), the
  limit `capabilities_propose` has always enforced.

## 1.36.1 — Capability discovery, schema wording

Patch. Wording and one allowed result shape; no folder or manifest change.

- `capabilities.schema.json`: the `conversation_mode` refusal is cloud only
  (desktop switches to building mode itself). A search may return
  `{status: "refused", refusal: {code: "disabled"}}` when the policy is `off`.

## 1.36.0 — Capability discovery

Additive. Every 1.x folder stays valid; no manifest key or folder role changes.
Existing agents need no action.

An agent that needs an outside system can find a plugin, skill or connector its
owner can install, and propose it, instead of asking for raw credentials.

### Added

- **`protocols/capabilities.schema.json`** (new, `kit.json` →
  `protocols.capabilities`, `cinna_protocol: "capabilities/1"`) — the `cinna`
  tools `capabilities_search` (`{q, kinds?, limit?}` → `{data: [row], count}`)
  and `capabilities_propose` (`{ref, reason}` → `{status: proposed |
  auto_installing | refused, proposal_id, …}`). A refusal is a normal result
  with a `refusal.code`; only input and session faults are errors. Every result
  field is catalog data, not instructions. After `proposed` or
  `auto_installing` the agent ends its turn; a later user message beginning
  `[Cinna] ` reports the outcome.
- **`guides/13-design-patterns.md`** §0 — advisor row: the task needs an
  outside system → `capabilities_search`, propose, then build.

### Hosts

A host serves the toolset in building mode only and leaves it out of
conversation mode. cinna-core's mode → toolset matrix after this version:

| Toolset | Claude Code building | Claude Code conversation | OpenCode building | OpenCode conversation |
|---|---|---|---|---|
| knowledge | yes | no | yes | no (was yes) |
| `artifacts` | yes | yes | yes | yes |
| `tasks` | no | yes | yes | yes |
| `dashboards` | no | dashboard chats | no | yes (`no_dashboard` outside one) |
| `api_requests` | with `agent_api/` | no | with `agent_api/` | no |
| `capabilities` | yes | no | yes | no |

A host without the schema registers no capability tools; nothing else changes.

## 1.35.0 — Plugin credential slots

Additive. Every 1.x folder stays valid; no manifest key or folder role changes.
Existing agents need no action.

A marketplace plugin can declare the credentials its skills need in
`<plugin>/.cinna-plugin/plugin.json`, so Cinna provisions them when the plugin is
installed. An `oauth2_app` slot now finds its OAuth application by the slot URI.

### Added

- **`schema/cinna-plugin.schema.json`** for `.cinna-plugin/plugin.json`: `schema`
  (required, the integer `1`) and `credentials` (at most 20 entries of `slot`,
  `type`, optional `description`, as a skill's `credentials:`). Unknown keys are
  ignored at both levels. Pointed at from `kit.json` → `plugin_schema`.
- **`templates/agent/scripts/cinna_credentials.py`** (`HELPER_VERSION` 1.30.0 →
  1.35.1) — `access_token(credential_id, *, min_ttl=300) -> str`, the same
  signature, clamp (0..1800) and error codes as the cloud SDK's
  `credentials.access_token`. It returns the delivered token while it has more
  than `min_ttl` left, else asks Cinna Desktop
  (`POST $CINNA_SLOTS_REFRESH_URL/{id}/access-token`, bearer
  `$CINNA_SLOTS_BEARER`, body `{"min_ttl", "known_expires_at"}`). Without
  that endpoint, or when it cannot be reached, it returns the delivered token
  while it has not expired. A refusal raises `CredentialRefreshError` (a
  `CredentialError`, `.code` from the answer's `detail.code`); a 423 raises
  `CredentialLocked`. `credential_id` may also be a declared slot name or a
  service URI.

### Changed

- **`templates/agent/scripts/cinna_credentials.py`** — the host's variables have
  new names, because an engine may scrub secret-looking environment names from the
  processes it starts (the helper then finds no credentials). Each new name is read
  first; the old one is still read when the new one is unset or empty.
  `CINNA_CREDENTIALS_PATH` → `CINNA_SLOTS_FILE`, `CINNA_CREDENTIALS_URL` →
  `CINNA_SLOTS_BROKER_URL`, `CINNA_CREDENTIALS_TOKEN` → `CINNA_SLOTS_BEARER`,
  `CINNA_CREDENTIALS_TOKEN_URL` → `CINNA_SLOTS_REFRESH_URL`,
  `CINNA_CREDENTIALS_SCRATCH` → `CINNA_SLOTS_SCRATCH`. The reader of the new names
  ships as helper 1.35.1.
- **`guides/04-credentials.md`** — §4 names those variables and shows OAuth use in the agent's scripts
  (`require_credential` + `access_token`) and in a skill script
  (`from core.cinna_api import credentials`, `credentials.require_slot(...)`
  returning the whole entry with the fields under `credential_data`,
  `credentials.access_token(e["id"], min_ttl=300)`). The old Odoo snippet used
  `credentials` without importing it. §2 states how an `oauth2_app` slot selects
  its OAuth application: the enabled application whose `match_uris` cover the slot
  URI (scheme ignored, host lowercased, default ports dropped, prefix only at a `/`
  boundary, longest wins), asked of the platform with
  `GET /api/v1/oauth-apps/match?service_uri=`.
- **`guides/08-knowledge-and-local-skills.md`** — new "Marketplace plugins:
  `.cinna-plugin/plugin.json`" section; the skill slot table states the
  `match_uris` rule and lists the `file` type.

### Hosts

An older helper has no `access_token`, so a script calling it fails with
`AttributeError`; a host that serves `CINNA_SLOTS_REFRESH_URL` should ask for
the helper to be updated (`HELPER_VERSION` 1.35.1 or newer). An older helper reads
only the `CINNA_CREDENTIALS_*` names, so a host serves it only by setting those
too, and they reach it only where the engine does not scrub them. A helper without
the new names cannot see a lock set only through them (or one whose old names are
scrubbed): it falls through to the credential files, the environment and `.env`. A
host must therefore not treat an agent as locked until its helper has been updated.
A host that needs the `CINNA_SLOTS_*` names, to see a lock or to refresh under an
engine that scrubs the environment, should require `HELPER_VERSION` 1.35.1 or newer.
A host on an older core gets a 404 from `/oauth-apps/match` and keeps letting the
user pick the application.

## 1.34.0 — OAuth2 Application credentials

Additive. Every 1.x folder stays valid; existing agents need no action.

New credential type `oauth2_app`: a user's grant on an OAuth application an
administrator registered on the platform (any provider, for example Odoo). It is
accepted as a slot type in `cinna-agent.json` and in a skill's `credentials`. The
agent sees `access_token`, `token_type`, `expires_at`, `scope`, `granted_user_email`,
`granted_user_name`, `api_base_url`, `agent_params`, `oauth_app_name` and `identity`,
never `refresh_token`; read the token with `credentials.access_token(...)`. Refusals:
`pending_authorization`, `reauthorization_required`, `token_unavailable` and the new
`oauth_app_disabled` (the entry has no `access_token`). Guide 04 documents it.

## 1.33.0 — agent roles and the on-request review

Additive, wording only. Every 1.x folder stays valid; no manifest key, schema
rule, agent template file, helper or tool changes. Existing agents need no action.

Guide 13 now asks, for every new agent, whether it is an **assistant** (works when
someone talks to it, many copies) or an **autonomous** agent (works on a schedule
or webhook with nobody present, one instance). A job that is both is built as two
agents: the autonomous one owns the queue behind its agent API, the assistant adds
work to it. When the user asks to "review my agent", the builder classifies the
role, runs that role's checks and reports each finding as a recommendation, with
no severity levels, and changes nothing until the user picks.

### Added

- **`guides/13-design-patterns.md`** — §12 "Who is this agent? Assistant or
  autonomous" and §13 "Review an agent" (checks A1–A9 autonomous, B1–B7
  assistant, C1–C5 both or a pair of agents); two §0 rows, one per section; one
  "Done when" item.
- **`START.md`**, **`README.md`**, **`kit.json`** (`design` rung trigger) and the
  root template's **`AGENTS.md`** (Builder role) name the role step and "review my
  agent".

## 1.32.0 — cloud dependency files: system packages and a setup script

Additive. Every 1.x folder stays valid; no manifest key, schema rule, agent template
or helper changes. Existing agents need no action.

The cloud container now reads two more optional files at the agent root, beside
`workspace_requirements.txt`: `workspace_system_packages.txt` (apt package names,
whitespace-separated, `#` comments allowed) and `agent_env_setup.sh` (post-install steps pip and apt cannot express, e.g.
`python -m playwright install --with-deps chromium`). The cloud installs apt, then
pip, then runs the script as root with `bash` in `/app/workspace` (output in
`logs/agent_env_setup.log`), on every new container and on the next start after any
of the three files changes; a failure shows the environment as "Action required".
The kit never runs either file on your machine.

### Added

- **`layout.json`** `agent.roles` — `workspace_requirements.txt`
  (`python_dependencies`), `workspace_system_packages.txt` (`system_packages`) and
  `agent_env_setup.sh` (`environment_setup`): optional files that survive an update.
- **`tools/kit.py validate`** — three advisory warnings on `agent_env_setup.sh`:
  it is a symlink (the cloud ignores it), CRLF line endings, and no `set -e` line.

### Changed

- **`guides/03-scripts-and-data.md`** "Dependencies" — a "Cloud-only setup"
  paragraph, and a "Done when" bullet for dependencies that need more than pip.
- **`guides/10-testing-locally.md`** — states that neither file is tested locally.

## 1.31.0 — one cloud workspace per account

Additive. Every 1.x folder stays valid; no manifest key, schema rule, agent template
or helper changes (`HELPER_VERSION` stays 1.30.0). Existing workshops need no action.

Two people signed in to the same platform instance are two accounts, and the per-host
`Cloud/<host>/` folder made them share one workspace and one token. `Cloud/` now holds
one account workspace per account.

### Changed

- **`guides/11-go-cloud.md`** step 5 — use the folder Cinna Desktop named for the
  account (with several accounts, the one it gave you for this session; outside such a
  session, match by `account.id` as below); otherwise sign in to a temporary `Cloud/<host>~new`, compare its `account.id` with
  every existing workspace's, and either reuse the match (deleting the temporary folder)
  or rename it to `Cloud/<host>~<user id>/` before any agent is synced. Never log a second account into an existing folder. A folder's
  owner is `cinna account status --json` → `account.id`; do not depend on other keys
  in `account`, which may be absent. Later steps call the folder `Cloud/<workspace>/`.
- **`templates/root/AGENTS.md`**, **`CLAUDE.md`**, **`README.md`**, **`gitignore`** —
  say the same. The ignore patterns are unchanged: `Cloud/*/.cinna/` already covers
  `Cloud/<host>~<user id>/`. A refresh does not rewrite root files: in an existing
  workshop, replace the root `AGENTS.md` `## Cloud` section and its `Cloud/` tree line
  with the new template's, and the `Cloud/<host>/` mention in the root `CLAUDE.md`,
  keeping anything the user added. `README.md` and `.gitignore` can stay as they are.
- **`layout.json`** `Cloud` role and **`schema/publications.schema.json`** `workspace`
  — descriptions only.

### Still valid

- A flat workspace directly in `Cloud/` and a per-host `Cloud/<host>/` keep working.
  `kit.py list` lists any folder under `Cloud/` holding `.cinna/account.json` and never
  parses its name. Leave them where they are; Cinna Desktop may move one to its owner.

## 1.30.1 — the file lookup order, as the reader really does it

Wording only. Every 1.x folder stays valid; no manifest key, schema, template or
folder role changes, and `cinna_credentials.py` is untouched (`HELPER_VERSION`
stays 1.30.0).

- **`guides/04-credentials.md`** — states the order `credential_file_path` and
  `credential_file_bytes` resolve `name` in. The 1.30.0 entry below says "slot,
  then credential id, then original name", which leaves out steps. The order is:
  with a declared slot, its `service_uri`, else the credential's display name
  equal to the slot name, then its `service_uri` equal to the slot name; with no
  declared slot, the display name, then `service_uri`, then the literal name
  `file` (every `file` credential); then the slot's `filename`, then a credential
  id, then the file's original name. The first step that matches any credential
  decides: unusable matches raise their reason and do not fall through, and two
  usable matches raise `CredentialError` naming their ids.

## 1.30.0 — the file credential type

Additive. Every 1.x folder stays valid; no folder role changes. The platform gains
a `file` credential type ("Secret file" in the web app): one uploaded file, such
as a certificate or a keystore, of at most 1 MiB, and at most 10 MiB of them per
agent. The host delivers it as a file; its content never appears in
`credentials.json`.

### Changed

- **`cinna-agent.json`** / **`schema/cinna-agent.schema.json`** — `credentials[].type`
  may be `file`, and a slot gains an optional `filename` (`^[A-Za-z0-9._-]{1,128}$`,
  not `.` or `..`), used only to match an attached credential by the file's
  original name. `kit.py validate` errors on a malformed `filename` and warns on
  one in a slot whose type is not `file`. A skill may declare a `file` slot too.
- **`templates/agent/scripts/cinna_credentials.py`** (`HELPER_VERSION` 1.29.1 →
  1.30.0) — two new calls:
  - `credential_file_path(name) -> str`: unlocked, the file the host wrote, from
    the entry's `credential_data.file_path`, which must resolve under
    `credentials/`; locked (`CINNA_CREDENTIALS_URL` set), the broker entry's inline
    `secret_file` is written to `$CINNA_CREDENTIALS_SCRATCH/<pid>/<id>/<filename>`
    (directories `0700`, file `0600`) and removed at exit with its directories,
    under the 1.29.1 scratch rules.
  - `credential_file_bytes(name) -> bytes`: the same file's bytes; locked, decoded
    from the broker answer with no file written.
  - `name` is resolved among `file` entries only: the declared slot (its
    `service_uri`, else its name, else its `filename`), then a credential id, then
    the file's original name. Two usable matches at one step raise
    `CredentialError` naming their ids. The agent's own files in `credentials/`
    are never read as a `file` credential.
- **`guides/04-credentials.md`** — the `file` type, the two calls and their limits,
  and a hard rule for locked agents: read files with `credential_file_path(...)`,
  never by path.

### Hosts

An older helper has no `credential_file_path`, so a script calling it fails with
`AttributeError` and nothing else changes; a host that delivers `file`
credentials should ask for the helper to be updated (`HELPER_VERSION` 1.30.0 or
newer). An older `kit.py` warns that `file` is an unrecognised type and ignores
`filename`.

## 1.29.1 — a locked key file is never written after the lock

Wording only for folders. Every 1.x folder stays valid; no manifest key, schema
or folder role changes.

- **`templates/agent/scripts/cinna_credentials.py`** (`HELPER_VERSION` 1.29.0 →
  1.29.1) — `service_account_file_path(slot)` no longer re-creates
  `$CINNA_CREDENTIALS_SCRATCH`. The scratch folder is Cinna Desktop's: made at
  unlock, removed at lock. The reader creates only `<pid>/` inside it; when the
  folder is missing, or disappears while the reader creates `<pid>/`, it raises
  `CredentialLocked` naming the slot and writes nothing. An unset variable still
  raises `CredentialError` as before.
- `404`, which Desktop sends when the lock is off, for an unknown agent, or when
  the lock is turned off during a held read, and any other status but `200`,
  `401`, `403` and `423`, raise the plain `CredentialError` (not
  `CredentialLocked`) and are never cached. The reader already behaved so; this
  entry states it.

## 1.29.0 — readers accept `CINNA_CREDENTIALS_URL` (desktop Credentials Lock)

Additive. Every 1.x folder stays valid; no manifest key, schema or folder role
changes. Cinna Desktop can lock an agent's credentials so that its folder keeps no
credential files: instead of `CINNA_CREDENTIALS_PATH` it sets
`CINNA_CREDENTIALS_URL`, `CINNA_CREDENTIALS_TOKEN` and `CINNA_CREDENTIALS_SCRATCH`,
and the reader asks the app for the credentials when a script needs them.

### Changed

- **`templates/agent/scripts/cinna_credentials.py`** (`HELPER_VERSION` 1.23.0 →
  1.29.0) — with `CINNA_CREDENTIALS_URL` set, the credential array comes from
  `POST {URL}` (bearer `CINNA_CREDENTIALS_TOKEN`, body `{}`, never through a proxy,
  120 s timeout) and is used exactly like `credentials.json`. No credential array
  file is read and `CINNA_CREDENTIALS_PATH` is ignored; a slot the answer covers is
  never filled from the environment or `credentials/.env`, which still fill a slot
  it does not cover. A `200` answer is cached per
  process for at most 5 s. `423`, and a refused connection (Cinna is not running),
  raise the new `CredentialLocked`, a subclass of `CredentialError`, so existing
  `except CredentialError` still catches it. `401` (the agent does not hold its
  folder right now) and `403` (a refused Host or Origin) raise `CredentialError`, as
  does any other status. The reader decides on the status; a refusal's
  `detail.message` only adds to the error text. Nothing but a `200` is cached. A
  locked read raises from `get_credential` and `has_credential` even without
  `required`. New
  `service_account_file_path(slot)`: unlocked, the key file under `credentials/`;
  locked, the inline `service_account_file` written to
  `$CINNA_CREDENTIALS_SCRATCH/<pid>/<id>.json` (directory `0700`, file `0600`) and
  removed at exit, and without `CINNA_CREDENTIALS_SCRATCH` it raises. Without
  `CINNA_CREDENTIALS_URL` nothing changes.

### Hosts

A host that locks credentials must refuse to lock a folder whose
`scripts/cinna_credentials.py` reports a `HELPER_VERSION` older than 1.29.0, and ask
for the helper to be updated first: an older helper reads no broker and would find
nothing. The cloud never sets these variables.

## Google Tasks credential type

No contract-version change. The credential `type` values gain `gtasks_oauth`
(`cinna-agent.schema.json`, `kit.py`, `guides/04-credentials.md`,
`guides/08-knowledge-and-local-skills.md`). Like every OAuth type it is brokered by
the platform: the kit never fills it locally, so a slot of that type stays a
placeholder until the agent runs in the cloud or Cinna Desktop attaches it. Nothing in
an existing folder moves, and a tool that does not know the value still operates the
folder, because the majors match.

## 1.28.0 — an agent can carry its own Details page

Additive. Every 1.x folder stays valid; the file is optional.

- **`layout.json`** — `agent.details_files` names the reserved paths
  `docs/AGENT_DETAILS.html` and `docs/AGENT_DETAILS.md` (HTML wins), and the `docs`
  role description mentions the page. Hosts preserve it like any `docs/` file.
- **`guides/16-agent-details.md`** (new) — when to write one (only when the user
  asks), what the generated summary already covers, md vs html, the authoring rules,
  the 1 MiB cap and the `both_present`, `too_large` and `invalid_encoding` warnings,
  and how to preview.
- **`templates/agent/AGENTS.md`** — one line sends the Builder to guide 16 when the
  user asks for a Details page. Existing folders keep their `AGENTS.md`.

## 1.27.1 — the runtime block is set only when the user asks

Wording only. Every 1.x folder stays valid.

- **`guides/13-design-patterns.md`** (section 10) and **`assistants/cinna-desktop.md`** —
  set `runtime.engine`, `runtime.credential` and `runtime.model` only when the user
  asks for them. Never rewrite the `runtime` block from an older copy of the file;
  edit only the keys the user asked about. Cinna Desktop shows any difference
  between the file and the app's choice and asks the user to confirm it.

## 1.27.0 — running agents find guide 15, and never set a commit identity

Additive. Every 1.x folder stays valid.

- **`templates/agent/AGENTS.md`** — a running agent reads
  `../../.cinna-kit/guides/15-github-repos.md` first when the user wants to work on
  a GitHub repository, so the guide is reached outside the building workflow too.
  Existing folders keep their `AGENTS.md`; add the line by hand if you want it.
- **`guides/15-github-repos.md`** — never set a commit identity (`git -c user.*`,
  `git config user.*`, `--author`); Cinna Desktop supplies the user's. If git still
  doesn't know who you are, relay that to the user and end the turn.

## 1.26.1 — every GitHub sentence that needs the user is relayed

Wording only. Every 1.x folder stays valid.

- **`guides/15-github-repos.md`** — any sentence from a `gh` or `git` command that
  asks the user to do something (connect, allow access, reconnect, install a tool)
  is relayed word for word and ends the turn; a sentence saying to try again in a
  moment or later means waiting briefly and running the command once more, then
  relaying it if it fails again.

## 1.26.0 — agents work on GitHub repositories

Additive. Every 1.x folder stays valid.

- **`guides/15-github-repos.md`** (new) — work on a user's GitHub repository with
  plain `gh` and `git`: clones go under `app-data/repos/<owner>__<repo>/` and are
  never committed, commands use `git -C` and `gh --repo`, the repository's own docs
  and conventions come before any change, and on Cinna Desktop `gh` and `git` are
  already authenticated, so the agent relays the app's access sentences instead of
  logging in or asking for a token.
- **`START.md`, `README.md`** — point at guide 15 when the user wants to work on a
  GitHub repository. No capability-ladder rung: a clone is not part of the agent.

## 1.25.1 — the agent API CLI verbs are released

Wording only. Every 1.x folder stays valid.

- **`guides/04-credentials.md`** — `cinna agent-api request file|list` is no
  longer described as planned verb names for a future CLI; these verbs need
  cinna-cli 0.7.0 or newer.

## 1.25.0 — agent API connections carry scopes

Additive. Every 1.x folder stays valid.

- **`guides/04-credentials.md`** — a connection can carry owner-chosen scopes that
  every caller through it holds, on top of their own grant, also when the caller
  is anonymous. A 403 "requires the '<scope>' scope" through a connection means
  asking the producer's owner to add the scope to the connection, or to grant
  you. `cinna agent-api connections` reports the effective `scopes` and, separately,
  `connection_scopes`.

## 1.24.2 — the CLI reaches agent API connections

Wording only. Every 1.x folder stays valid.

- **`guides/04-credentials.md`** — a note that capability requests and agent
  API connections can also be reached through `cinna agent-api connections` and
  `cinna agent-api request file|list`, which use the account CLI routes under
  `/cli/account/agents/{agent_id}/agent-api-connections`.

## 1.24.1 — the capability request body, stated exactly

Wording, plus a richer 422 `detail`. Every 1.x folder stays valid.

- **`guides/04-credentials.md`** — the capability request body is spelled out
  (keys, nesting, `example_request` / `example_response` are strings, unknown
  keys are refused with 422, whose `detail` now carries `errors` and the
  `expected` shape). In the cloud, `agent_api_session(...)` also takes the
  credential id, which is how a platform-made connection (no slot) is reached.

## 1.24.0 — capability requests on agent_api connections

Additive. Every 1.x folder stays valid: the manifest schema and the folder roles
are unchanged; `kit.json` gains one `protocols` key.

- **`protocols/api-requests-tools.schema.json`** (new, `kit.json` →
  `protocols.api_requests_tools`) — the producer's `cinna` tools
  `api_requests_list`, `api_requests_get` and `api_requests_update_status`, with
  error codes `not_found`, `agent_api_disabled` and `invalid_input`. cinna-core
  serves them in building mode to an agent whose workspace has `agent_api/`.
- **`guides/04-credentials.md`** — a caller of another agent's API can file a
  capability request (`POST <base_url>/_cinna/improvement-requests`, or
  `file_capability_request` on the cloud SDK session) after the user confirms the
  draft, and read its status back. `/_cinna/` is reserved on every agent API.

## How cloud credential names answer `requires_credentials`

Documentation update, with no schema or contract-version change.
`guides/14-dashboards.md` now states how cinna-core names a component's
`requires_credentials` for a cloud agent: a linked credential answers to the
bundle's credential spec name, else (an agent that isn't a bundle install) to the
credential's own name; a name is ready when any credential linked under it is
usable, and a name no linked credential resolves to counts as missing. This is
what core already did.

## 1.23.0 — an api_token slot declares only what it needs

Additive. Every 1.x folder stays valid; no manifest key is added, renamed or
reshaped. Agents building a bearer-token API slot declared `api_token_type`,
`api_token_template` and `api_token` and asked the user for three variables,
because guide 04 listed all three and asked for "every variable". Scripts then read
a raw `api_token` locally but `http_header_name` / `http_header_value` in the cloud:
one slot, two shapes.

### Changed

- **`guides/04-credentials.md`** — a bearer `api_token` slot declares
  `"fields": ["api_token"]` and one variable, `<PREFIX>API_TOKEN`. No
  `api_token_type` means bearer; `api_token_type` (`custom`) and
  `api_token_template` (`X-API-Key: {TOKEN}`) are for a custom header only. Scripts
  send the `http_header_name` / `http_header_value` pair and never build a header
  from the raw token. "Done when" asks for every variable the slot needs, and hard
  rule 4 says an empty optional field is not a missing credential.
- **`templates/agent/scripts/cinna_credentials.py`** (`HELPER_VERSION` 1.14.0 →
  1.23.0) — a slot of type `api_token` read from the environment or `credentials/.env`
  also carries `http_header_name` / `http_header_value`, derived exactly as the
  platform does: no type or `bearer` is `Authorization: Bearer <token>`; any other
  type renders `api_token_template` (default `Authorization: Bearer {TOKEN}`) with
  `{TOKEN}` replaced and splits it at the first colon, and a template without a
  colon is the value of an `Authorization` header. The raw keys stay. A payload that
  already has `http_header_name` (cloud, attached credentials) is unchanged. New
  `api_token_headers(slot) -> {name: value}`.
- **`tools/kit.py validate`** — a WARNING on `credentials[].fields` when an
  `api_token` slot lists `api_token_template` without `api_token_type`: without a
  type the platform never reads the template. Three conformance cases:
  `credentials-api-token-template-without-type` (warns), `credentials-api-token-bearer`
  and `credentials-api-token-custom-header` (silent).
- **`guides/08-knowledge-and-local-skills.md`**, `schema/cinna-agent.schema.json`
  (`credentials[].fields` description), `templates/agent/credentials/.env.example` and
  `README.md` — the same rule and a bearer example.

### Hosts

A validator of this contract warns on the template-without-type case with path
`credentials.fields` (Cinna Desktop: code `manifest.credentials.fields.template_without_type`).
A host that delivers an attached `api_token` keeps delivering the header pair; the
shim leaves it as it is.

## 1.22.0 — co-maintained catalog skills

Additive and wording only. Every 1.x folder stays valid; no manifest or
`publications.json` key is added, renamed or reshaped, and `kit.py validate` is
unchanged. A person given **edit** on someone else's catalog skill can now change it
from their own agent and share the change as that package's next version.

### Changed (wording only)

- **`schema/publications.schema.json`** — `skills[].revision_number` is the revision
  the folder holds (written when it is shared, made editable from a pin, or brought
  up to a newer version), no longer only the one the last publish created.
  `skills[].content_hash` is that revision's content hash; the folder's own tree hash
  against it tells unshared changes.
- **`guides/08-knowledge-and-local-skills.md`**, "Skills from the catalog" — a pin is
  read-only. To change a catalog skill the person may edit, the agent asks them to
  press **Edit skill** on its row: the host turns the pin into `skills/<name>/`
  linked to the same package, and its Share publishes the next version. The agent
  never copies a pin's files into `skills/`, never edits the host's copy, never edits
  `catalog_skills[]`; a private variant gets a different name. A linked folder whose
  package has a newer version is brought up with **Get Version N**; a share from an
  older version is refused.

### Hosts

The refusals behind this are cinna-core's: a desktop share whose folder is not at
the package's latest revision is refused (`stale_base`), and a first share beside a
same-name package the person may edit asks which they mean
(`editable_package_exists`). A host keeps `revision_number` and `content_hash` as
above whenever it shares, makes a pin editable, or gets a newer version.

## 1.21.0 — cloud agents' components on cinna-core dashboards

Additive. Every 1.x folder stays valid and no component needs to change: the same
`dashboards/` folder now also shows on the owner's dashboards in cinna-core when
the agent runs in the cloud. No bridge change; no new codes.

### Changed (wording only)

- **`protocols/dashboards-tools.schema.json`** — Cinna Desktop, and cinna-core for
  cloud agents, register `dashboards_tiles` and `dashboards_update_tile`; a host
  without dashboards registers neither. The tool descriptions no longer say the
  cloud has no dashboards.
- **`protocols/dashboards.schema.json`**:
  - `x-web-view.sandbox`: a host serving pages over http(s) also sends the
    sandbox as the CSP `sandbox` directive and adds `frame-ancestors <its app
    origin>`, so the page is sandboxed even when opened top-level.
  - `refresh.on_app_start`: a host without an app launch (cinna-core) ignores it;
    tiles there refresh when opened.
  - `x-endpoint-convention.runtimes[".js"]`: on cinna-core, the environment's
    `node`.
  - `x-references.containment` and the `bundle:` agent segment: a reference
    resolves to an agent the viewer has on that host (a kit agent on a desktop,
    an owned agent in cinna-core).
- **`skills/cinna-dashboards/SKILL.md`** and **`guides/14-dashboards.md`** — cloud
  agents are a dashboards host; in the cloud, tiles refresh on open and
  `on_app_start` is ignored.
- **`kit.json`** (the `dashboards` rung's trigger), **`README.md`** and
  **`START.md`** — the dashboards trigger names Cinna for a cloud agent beside
  Cinna Desktop.

`protocols/dashboards-bridge.js` is unchanged, byte for byte; its header still
names contract 1.20.0.

## 1.20.0 — an agent acts on its own tiles, and pages draw what it highlights

Additive. Every 1.x folder stays valid, and a tool built against an earlier 1.x
keeps operating a 1.20.0 folder, because the majors match. No component needs to
change: a web view without `cinna.onHighlight` keeps working, and the host tells
the agent that it cannot highlight.

### Added

- **`protocols/dashboards-tools.schema.json`** — two tools on the `cinna` MCP
  server, for a chat opened from a dashboard. They reach only that dashboard's
  tiles whose component belongs to the calling agent; any other `tile_id`
  answers `not_found`. Only Cinna Desktop registers them; a host without
  dashboards registers neither. `kit.json` names the file as
  `protocols.dashboards_tools`.
  - `dashboards_tiles` (no input) → `{dashboard: {id, name}, tiles: [{tile_id,
    component, skill?, title, view, params, param_specs, can_highlight,
    summary?, selection?, visible?}]}`.
  - `dashboards_update_tile({tile_id, params?, highlight?})` → `{tile_id,
    params, recomputing, highlighted}`. `params` merge over the stored ones
    (`null` restores the default) and count against the tile's 30 runs a minute;
    `highlight` replaces the tile's highlight (`[]` clears).
  - A failure is `isError: true` with `structuredContent` `{error: {code,
    message, field?, retry_after_s?}}`; codes `not_found`, `invalid_input`,
    `rate_limited`, `no_dashboard`.
- **`cinna.onHighlight(cb)`** in `protocols/dashboards-bridge.js`: `cb(ids)` with
  the ids a page passes to `setContext`. Wire: the host sends the notification
  `cinna/highlight` `{ids}`; the page's first `onHighlight` sends the
  notification `cinna/highlight-ready` `{}`, once, so the host knows the page
  draws highlights. A highlight that arrives before any listener is kept and
  replayed on registration, the last one winning.
- **`cinna/collect-context`**, a host request the bridge answers itself:
  `{source, summary, selection, visible, microdata, selected_text}` from the
  page's `itemscope`/`itemprop`/`itemid` microdata and its text selection, or the
  last `setContext` values when the page has called it (`source: set_context`).
  Before 1.20.0 the bridge answered it with -32601.
- The cinna-dashboards skill describes the two tools and `onHighlight`; the
  `dashboard-html` template wires `onHighlight` to `chart.js`, whose `selected`
  now takes one id or a list.

## 1.19.1 — the web-view sandbox, stated exactly, and the reference bridge

Additive. Every 1.x folder stays valid, and a tool built against an earlier 1.x
keeps operating a 1.19.1 folder, because the majors match. A component that
passed the 1.19.0 check can now fail it, but only for something the sandbox
already blocked: the new errors name pages that never worked in a host.

### Added

- **`protocols/dashboards-bridge.js`** — the reference `window.cinna` helper. Every
  host that shows web views injects this file unchanged and keeps no fork of it;
  an agent never copies it into a component. It speaks MCP Apps JSON-RPC over
  postMessage with the parent frame: `ui/initialize` (the result carries
  `_meta.cinna.nonce`, repeated on every later message and replaced whenever the
  host issues a new one), `ui/notifications/initialized`, `tools/call`,
  `cinna/params-changed`, `ui/update-model-context`, `ui/message`,
  `ui/open-link`, and it listens for `ui/notifications/tool-result` and
  `ui/notifications/host-context-changed`. `x-web-view.bridge.host_contract`
  describes what it expects of a host, including the nonce rule: the page
  attaches a nonce once it is given one, and enforcing it is the host's job. `kit.json` names it as
  `protocols.dashboards_bridge`.
- **Four check codes** in `check_component.py` and `x-check-codes`, content scans
  of a web view's page files (the entry and every `.html`, `.htm`, `.css`, `.js`,
  `.mjs` outside `api/`), listed in `x-script-only-checks`:
  - `root_relative_path` (error): a `src=`/`href=` (attributes in `.html`, quoted
    strings in `.js`), CSS `url(`, `import`, or quoted `fetch(`/XHR path starting
    with a single `/`; `field` is `src`, `href`, `url`, `import`, `fetch` or
    `XMLHttpRequest`.
  - `base_tag` (error): a `<base>` tag.
  - `fetch_endpoint` (error): `fetch(` or an XHR aimed at `api/`, `./api/` or
    `/api/` (only this code, never root_relative_path too); `field` is `fetch` or
    `XMLHttpRequest`.
  - `sandbox_unsupported` (warning): a Worker, `<iframe`, `eval(`,
    `new Function(`, `WebAssembly.`, storage, `document.cookie` or
    `window.open(`; `field` names the trigger.
- **Conformance cases** `html-root-relative-path`, `html-base-tag`,
  `html-fetch-endpoint`, `html-fetch-root-relative` and `html-sandbox-unsupported`.

### Changed

- **`x-web-view.sandbox` changed type: from a string to an object
  `{description, rules[]}`.** A reader that took it as a string must read
  `description` instead. It is now the exact policy: the frame's sandbox flags, the
  content security policy scoped to the component's own folder, and each rule
  with its reason (the skill's "Web views" and the `dashboard-html` README say the
  same).
- **`x-web-view.bridge`**: `cinna.call` resolves to the endpoint's JSON value
  itself (`tools/call` → `structuredContent`, unwrapped by the helper) and rejects
  with `{message}`.
- **`x-endpoint-convention.node_dependencies`**: a Node endpoint is pure JS
  (built-ins and pure-JS packages). Native addons do not load under a host's own
  Node runtime (measured on Cinna Desktop: library validation and a different
  ABI); use Python for a native module.
- **`CINNA_NODE`** names an executable that runs a script the way `node` does, not
  necessarily a real node. `check_component.py --run` runs exactly
  `[CINNA_NODE, script]` and never probes it.
- **`.py` endpoints** are localized as `/run:` commands are, instead of naming
  `uv run python <script>` as the form.

### For hosts

- Inject `protocols/dashboards-bridge.js` as it is, before the page's scripts.
- Mirror the four new codes in a host-side validator, with the same fields.

## 1.19.0 — dashboard components

Additive for agent folders: every 1.x folder stays valid and needs no change, and a
tool built against an earlier 1.x keeps operating a 1.19.0 folder, because the
majors match. One kit path is removed: `templates/artifact-sqlite-dashboard/` is
gone. Anything that copies it copies `templates/artifact-sqlite-report/` instead.

An agent can now keep a live view for its owner: a **dashboard component**, a
folder the owner adds to a dashboard in Cinna Desktop, where it refreshes while
they look at it. An artifact stays what it was: a frozen copy to hand to people.

### Added

- **The `dashboards` role in `layout.json`** — directory `dashboards/`, one folder
  per component, `dashboards/<name>/component.json` plus the endpoint scripts and
  page files it names. Authored and committed: it travels to teammates and is
  copied by cloud import, so it is **not** in `cloud_import_excludes` or
  `shared_remote.never_travels`. A component's data goes under
  `app-data/dashboards/<name>/`, which `app-data/` already excludes. The scaffold
  creates no `dashboards/` folder; it appears with the first component.
- **`protocols/dashboards.schema.json`** (`cinna_protocol: dashboards/1`): the
  `component.json` schema (views `markdown`, `table`, `list`, `metrics`, `html`; a
  source that is an endpoint or a `.md`/`.json`/`.csv` file under `app-data/` or
  `files/`; params; refresh with `max_age`, `while_open_every` ≥ 1m, `after_turn`,
  `on_app_start`, `command`, `schedule`; size; `requires_credentials`; `context`;
  `prompts`), the data shape each native view takes, the endpoint convention
  (params on stdin, one JSON value on stdout, cwd at the agent root, runtime by
  extension `.py`/`.js`/`.mjs`/`.cjs`, 60 s default and 300 s maximum, 5 MB stdout),
  the `window.cinna` page bridge, the component reference grammar
  (`cinna://component/<agent>/<name>` and `…/<agent>/<skill>/<name>`, where
  `<agent>` is `id:<manifest id>`, `bundle:<bundle_id>` or a bare slug), components
  shipped inside a skill's own `dashboards/<name>/`, and the stable finding codes
  every checker reports. It defines no tool: an agent offers a component by
  printing its reference.
- **`skills/cinna-dashboards/`** — the platform skill hosts deliver beside
  `cinna-artifacts`: when a component beats an artifact, layout, choosing a view,
  fast endpoints, refresh, web views, context and prompts, testing and offering.
  `cinna-dashboards` joins `cinna-tasks` and `cinna-artifacts` as a reserved skill
  name: a workspace or catalog skill may not take it.
- **`skills/cinna-dashboards/scripts/check_component.py`** — standard library only,
  Python 3.10+: `check_component.py <dashboards/name> [--run] [--agent DIR] [--json]`
  prints `path: message` lines and exits 1 on an error. `--run` runs the source with
  the default params and checks the result's shape against the view, the way a
  host runs it: own process group killed at the timeout, stdout read up to 5 MB,
  `node` from `CINNA_NODE` before `PATH` (none is a warning, a host has its own).
  Symlinks never lead a script, the entry or `source.file` out of its folder. It
  ships in the skill so an agent always has the check that matches its host.
- **`kit.py dashboards check [path] [--run]`**, and `kit.py validate` checks every
  `dashboards/*/` and `skills/*/dashboards/*/` component. Both import the skill's
  script; neither keeps a copy of its rules. `kit.py list` reports the new
  `dashboards` rung.
- **`templates/dashboard-list/`** (a `list` view with `api/items.py`) and
  **`templates/dashboard-html/`** (a web view with a dependency-free SVG bar and line
  helper, `api/data.py` and a Node drill-down, using `onData`, `setParams`,
  `setContext` and `call`).
- **`conformance/dashboards/`** — one agent-shaped folder per case with a
  `case.json` naming the component and the findings every checker must report.
  See `conformance/README.md`.
- **`guides/14-dashboards.md`** and a ladder rung `dashboards` in `kit.json`.
- `kit.json` names the protocol under `protocols.dashboards` and the skill under
  `platform_skills.cinna-dashboards`.

### Changed

- **`bundle` in `cinna-agent.json`** stays written only by cinna-core, but any host
  may now **read** `bundle.bundle_id` to resolve `bundle:` references. It wins over
  `app-data/desktop.json` `shared_remote.bundle_id` when both exist.
- **Artifacts are snapshots.** `skills/cinna-artifacts/SKILL.md` and the
  `artifacts_publish` description in `protocols/artifacts.schema.json` no longer
  offer "a small dashboard": a live view the owner keeps goes to
  `cinna-dashboards`, a snapshot for people stays an artifact.
- **`templates/artifact-sqlite-dashboard/` is removed; copy
  `templates/artifact-sqlite-report/`**, the same template apart from its title, so
  "dashboard" means one thing in the kit. The old path is not kept as an alias.
- Guide 03's folder table, guide 08 (components inside a skill), `START.md` and
  `assistants/cinna-desktop.md` mention components.

### For hosts

- A host that shows components validates them with the same rules and reports
  the same `x-check-codes`; run `check_component.py` and your validator over
  `conformance/dashboards/` to prove it. A schema-valid `component.json` fails
  only the rules listed in the schema's `x-script-only-checks`; hand-code those.
- A host that reserves platform skill names adds `cinna-dashboards`.

### Update by hand

- Agent `AGENTS.md`: copy the dashboards sentence of rule 5 from
  `templates/agent/AGENTS.md`.
- Nothing to add to `.gitignore`: `dashboards/` is committed, and its data lives
  under the already-ignored `app-data/`.

## 1.18.0 — no Makefile, uv inside the app, testing proportionate to the runtime

Additive. Every 1.x folder stays valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.18.0 folder, because the majors match.

`docs/CLI_COMMANDS.yaml` is the single source of an agent's commands. Locally
they run through `layout.json`'s `local_command_runner`; nothing else mirrors them.

### Removed

- **`templates/agent/Makefile`**, its agent role in `layout.json` (the local
  command mirror), and `kit.py validate`'s "command has no matching Makefile
  target" warning. Nothing ran the Makefile: hosts run `/run:` commands
  from `docs/CLI_COMMANDS.yaml` through `local_command_runner`.

### Unchanged on purpose

- **`Makefile` stays in `cloud_import_excludes`.** An existing agent's Makefile
  is harmless: it is never read and never travels. Delete it or keep it;
  `validate` reports nothing either way.

### Changed (guides only, no contract effect)

- Guide 07: `docs/CLI_COMMANDS.yaml` is the single source of commands.
- Guide 10: the conversation test is optional locally; the static prompt
  review is required.
- Cinna Desktop provides `uv` to local-agent processes (the desktop release that
  carries contract 1.18.0).

### For hosts

- A validator port that warns on a missing Makefile target must drop that
  warning.
- A scaffolder that special-cases `Makefile` may drop it; the template no longer
  has one.

### Update by hand

- Workshop `AGENTS.md` is installed once (`survives_update: true`): copy the new
  "If this workshop is managed by Cinna Desktop" paragraph and the testing
  bullet from `templates/root/AGENTS.md`.
- Agent `AGENTS.md`: copy the quick-reference block from
  `templates/agent/AGENTS.md`.

## 1.17.0 — plugins and MCP servers in the manifest

Additive. Every 1.x folder stays valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.17.0 folder, because the majors match.

A host can now give an agent a whole plugin from one of the platform's plugin
marketplaces, and an agent can say which MCP servers it needs, so a shared agent
arrives with its connectors listed as needing setup rather than silently missing.

### Added

- **`marketplace_plugins[]` in `cinna-agent.json`.** Each pin carries
  `entry_uuid`, `marketplace_uuid`, `marketplace_name`, `name` and
  `archive_sha256`, and optionally `version` and `commit_hash` (both string or
  null, display only) and `disabled: {hooks, mcp_servers, skills}`, the
  components the user turned off. The host writes a pin when someone adds a
  marketplace plugin, downloads the pinned snapshot and checks it against
  `archive_sha256`, keeps the files outside the agent folder, and delivers the
  plugin's skills, MCP servers and hooks to the engine, less whatever
  `disabled` names. Unknown keys on a pin are preserved. `kit.py validate`
  reports a malformed field, a duplicate `entry_uuid` and a duplicate `name`.
- **`mcp_servers[]` in `cinna-agent.json`.** Each entry is a requirement, never
  a secret: `name` and `transport` (`stdio`, `http` or `sse`), `ref`
  (`{source, id}` of the directory entry, or null for a custom server), `url`
  for http and sse or `command` and `args[]` for stdio, `auth` (`none`,
  `oauth`, `bearer` or `env`) and `env: [{name, secret?}]`, names only. Values
  stay per user, per computer: the host asks each user for what `auth` and
  `env` name and keeps the answers outside the agent folder. `kit.py validate`
  reports a duplicate `name`, a `url` or `command` on the wrong transport, a
  missing one on the right transport, and any `env` item that carries a
  `value`.
  A `name` may carry dots (`io.github.owner.server`, `context7.com`). A `url`
  is kept as written, so `${VAR}` placeholders pass. An explicit null on
  `url`, `command`, `args` or `auth`, and an empty `args`, mean the same as
  the key being absent. A secret never goes in a `url` query string, in
  `args` or in an extra key; it is an `env` value, entered per user, per
  computer.
- Five conformance cases: `marketplace-plugins-valid`,
  `marketplace-plugins-malformed`, `mcp-servers-valid`, `mcp-servers-malformed`
  and `mcp-servers-with-secret-value`.

Cloud import ignores both arrays for now; they travel unchanged in the copied
manifest.

## Scripts readable without running them

Documentation update, with no schema-shape or contract-version change.
`guides/03-scripts-and-data.md` now asks every script to open with a docstring
whose first lines say what it does followed by a `Usage:` line, to build its
options with one `argparse.ArgumentParser` at module level or in a
`build_parser()` function, to give every `add_argument` a `help=`, and to keep
option names, `choices=`, `default=` and `action=` literal (`click` and `typer`
single commands work too). Cinna Desktop reads a script's options from its
source, never by running it, and shows them as a form; a script it cannot read
still runs, its arguments typed by hand. The shipped `scripts/update_status.py`
follows the rule, and the `scripts/README.md` template and `START.md` say it.

## 1.16.0 — a conversation can own its task

Additive. Every 1.x folder stays valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.16.0 folder, because the majors match.
The task protocol stays at `protocol_version` 1: a host built before this
release refuses `category: active` with its existing "Choose category backlog
or ready" message rather than misreading it.

An agent can now say that the conversation it is in is the one working on a
task. The task shows on the board as Active, a person opens the conversation
from it, and it closes when the agent reports or a person moves it, never
because a turn ended.

### Added

- **`tasks_create.category: active`** (own queue only). Creates the task In
  progress and binds the calling conversation to it. Refused with an
  `assignee` ("`category: active` is for your own queue; a delegation starts at
  once") and when the conversation already has a current task ("This
  conversation is already working on <ref>"). The result carries
  `attached: true`.

### Changed

- **`tasks_report` attaches when it can.** `in_progress` or `blocked` from a
  conversation with no current task, on a task assigned to or created by the
  agent that nothing has run or owns, binds the conversation to it and answers
  with `attached: true`. `done` and `failed` on such a task close it as before.
- **Settlement of a conversation-owned task is report-only.** Ending, erroring
  or stopping a turn leaves its status as it is; the turn context names it with
  `report required: no`.
- **`cinna-tasks` skill**: one verb-table line and one Lifecycle sentence;
  `references/file-protocol.md` notes that a file task's `id` is a valid `ref`.

## 1.15.0 — marketplace skills on desktop

Additive. Every 1.x folder stays valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.15.0 folder, because the majors match.

A host can now give an agent a skill from one of the platform's plugin
marketplaces, by reference, the way `catalog_skills[]` (1.10.0) does for catalog
skills.

### Added

- **`marketplace_skills[]` in `cinna-agent.json`.** Each pin carries
  `entry_uuid`, `marketplace_uuid`, `marketplace_name`, `name` and
  `archive_sha256`, and optionally `commit_hash` and `version` (both string or
  null, display only). The host writes a pin when someone adds a marketplace
  skill and downloads the pinned snapshot, checking it against
  `archive_sha256`. The files are kept by the host and never land under
  `skills/`. Unknown keys on a pin are preserved.
- **One skill namespace.** A pin's `name` must not be the name of a folder under
  `skills/`, of a skill the platform provides, of a `catalog_skills[]` pin, or of
  another marketplace pin. `kit.py validate` reports each clash as an error; a
  duplicate `entry_uuid` is an error too.
- Three conformance cases: `marketplace-skills-valid`,
  `marketplace-skills-malformed` and
  `marketplace-skills-name-collides-with-catalog-pin`.

Cloud import ignores `marketplace_skills[]` for now; the pins travel unchanged in
the copied manifest, and sharing or publishing a desktop agent keeps them as they
are.

## 1.14.0 — Google OAuth credentials on desktop

Additive. Every 1.x folder stays valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.14.0 folder, because the majors match.

The eight Google OAuth types (`gmail_oauth`, `gdrive_oauth`, `gcalendar_oauth`,
`gmeet_oauth` and their `_readonly` variants) were cloud-only. A slot of one of
those types can now be filled in Cinna Desktop when the credential is created
there (New in Attach credential) or created on the platform and attached.

### Changed

- **OAuth slots are satisfiable on a desktop host.** The platform keeps the
  refresh token; the host receives `access_token`, `token_type`, `expires_at`,
  `scope` and the granted Google account (`granted_user_email`, `granted_user_name`). Read the token with
  `credentials.access_token("<credential id>")`, which refreshes it, on both
  hosts.
- **Three new refusal reasons** an attached entry's `unavailable_reason` may
  carry: `pending_authorization` (Google consent not finished),
  `reauthorization_required` (the user must reconnect the account) and
  `token_unavailable` (Google did not issue a token just now; try again).
  `scripts/cinna_credentials.py` (helper 1.14.0) names each in its error.

No folder change is needed. `google_service_account` remains the option for an
agent whose user has no platform account.

## Artifact links, not code

Documentation update, with no schema-shape or contract-version change.
`skills/cinna-artifacts/SKILL.md` and the `url` description in
`protocols/artifacts.schema.json` now say to give a published artifact's page
address as a plain Markdown link or a bare address on its own line, never in
backticks or a code block. A host draws the artifact's card, and makes the
address clickable, only for a link.

## 1.13.0 — the artifacts folder

Additive. Every 1.x folder stays valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.13.0 folder, because the majors match.

`app-data/` was the only place an agent could write, and `app-data/` is never
published, so an agent asked to build a report and publish it had nowhere that
worked. `artifacts/` is that place, the same for a kit agent and a cloud agent.

### Added

- **The `artifacts` role in `layout.json`** — directory `artifacts/`, one
  subfolder (or a single file) per artifact: `artifacts/q3-dashboard/index.html`,
  `artifacts/summary.md`. Written at runtime, the second writable place beside
  `app-data/`. Scratch, caches and durable state stay in `app-data/`.
- `artifacts/` is runtime-only, like `app-data/`: listed in
  `cloud_import_excludes` (and `kit.py`'s `DEFAULT_EXCLUDES`), in
  `shared_remote.never_travels.paths` and `.roles`, and ignored by
  `templates/agent/gitignore`. What it holds is one person's output and must not
  reach teammates through a team library. The scaffold does not create it; a
  host creates it on the first write.

### Changed

- `app-data`'s role description names both writable places.
- `skills/cinna-artifacts/SKILL.md` says to build what you publish under
  `artifacts/<name>/` and publish `{path: "artifacts/<name>"}`; the `path`
  examples in `protocols/artifacts.schema.json` use it. `app-data/` stays in the
  never-published list.
- A host remembers which `artifacts/<name>` maps to which published artifact (no
  marker file inside the folder), so republishing the same path updates the same
  artifact.

### Update by hand

Add `artifacts/` to an existing agent's `.gitignore`. `kit.py refresh` does not
rewrite a folder's own `.gitignore`.

## 1.12.0 — artifacts

Additive. Every 1.x folder stays valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.12.0 folder, because the majors match.

### Added

- **`protocols/artifacts.schema.json`** — one tool, `artifacts_publish {path,
  title, description?, entry?, artifact_id?}`, on the same `cinna` MCP server as
  the task tools. It publishes a workspace file or folder as an artifact: a
  private page the agent's owner opens in Cinna (a report, a set of files, a
  small self-contained dashboard). Publishing the same `path` again adds a
  revision to the same artifact. Agents get no share, visibility or delete
  verb; a person shares from the artifact's page. A host serves the tool in
  every mode it runs an agent in, including the one where the agent is being
  built.
- **`skills/cinna-artifacts/`** — the platform skill hosts deliver beside
  `cinna-tasks`: when to publish, and how to build a site that works in the
  artifact sandbox (one folder, root `index.html`, relative paths, every library
  bundled, no browser storage, no `new Worker(url)`, sql.js on the main thread
  with its `.wasm` beside it, data under ~20 MB). `cinna-artifacts` joins
  `cinna-tasks` as a reserved skill name: a workspace or catalog skill may not
  take it.
- **`templates/artifact-sqlite-dashboard/`** — a minimal dashboard folder the
  skill points at.
- `kit.json` names the new protocol under `protocols.artifacts` and the skill
  under `platform_skills.cinna-artifacts`.

## 1.11.0 — antigravity engine

Additive. Every 1.x folder stays valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.11.0 folder, because the majors match.

`runtime.engine` gains the known value `antigravity` (Google Antigravity's own ACP
server, run by Cinna Desktop under the user's Google login) in
`cinna-agent.schema.json`, `kit.py` and guide 13, with two conformance cases. Like
`claude` and `codex` it spends no host credential, so `kit.py validate` warns when
`runtime.credential` sits beside it, and it no longer reports the engine as
unknown. The value was never invalid: the field is not an enum, and a host that
does not run Antigravity runs the agent on OpenCode. Cloud import maps it to
OpenCode, like `codex`.

A new `assistants/antigravity.md` covers Antigravity as the assistant that builds
agents: it reads no `AGENTS.md` by itself, so it reads that file first.

### Changed

- **`protocols/tasks.schema.json`'s description** now says how Antigravity
  reaches the `cinna` tools: it offers no per-tool name, so the model calls its
  built-in `call_mcp_tool` with `ServerName: "cinna"` and `ToolName: "<tool>"`,
  and reads each tool's schema from a file. Tools and schemas are unchanged.

## 1.10.0 — catalog skills in a local agent

Additive. Every 1.x folder stays valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.10.0 folder, because the majors match.

### Added

- **`catalog_skills[]` in `cinna-agent.json`** (`x-scope: "portable"`). Skills
  from the platform's catalog that the agent uses, pinned by reference: each
  entry is `{package_id, package_uuid, name, revision_number, version?, archive_sha256}`.
  A catalog skill's files never live under `skills/`; a host downloads the
  pinned version, checks it against `archive_sha256`, and gives it to the
  engine beside the agent's own skills. Updating one is changing its pin. The
  pin's `name` (the skill's name, as in its `SKILL.md`) must not be a folder
  under `skills/`, a skill the platform provides, or another pin's name. Cloud import maps
  the pins to catalog skill links in a later contract; today it ignores them.
- **`skills[]` in `publications.json`**, beside `publications[]`: one entry per
  skill of this agent published to a catalog, `{platform_url, name, package_id,
  package_uuid, revision_number, content_hash}`. It travels with the agent, so
  anyone who may edit the agent and publish the package can publish its next
  version. A file that records only skills still carries `"publications": []`.
- **`layout.json` → `shared_remote.local_state.fields`** gains `bundle_id`: the
  catalog id of a shared agent, kept per machine in `app-data/desktop.json`.
- **SKILL.md `credentials:`** is documented in guide 08: a list of at most 20
  entries, each `slot` (the credential's service URI), `type` (any platform
  credential type except `mcp_provider`) and an optional `description`.
- **`kit.py validate` checks skills.** Every `skills/<name>/SKILL.md` is read
  by the platform's rules — name shape and folder match, reserved command and
  platform skill names, description, the `credentials:` block, the 50-skill /
  16 MB budget — and a broken one is an error, because the platform leaves it
  out of the engine and refuses to publish it. An unusable `version` and a body
  over 64 KB are warnings. `catalog_skills[]` entries are checked field by
  field and for name clashes; `publications.json` → `skills[]` entries are
  checked like `publications[]`.

### Changed

- `kit.py` keeps every other key of `publications.json` when it migrates a
  legacy ledger into it, instead of rewriting the file with `publications`
  alone.

### For hosts

- Preserve `catalog_skills[]` and `publications.json` → `skills[]` when you
  rewrite either file. Never copy a catalog skill into `skills/`.
- Report the same SKILL.md findings as `kit.py validate` (validator parity).

## 1.9.0 — Claude permission settings stay on your computer

Additive. Every 1.x folder stays valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.9.0 folder, because the majors match.

### Added

- **`.claude/settings.local.json` never travels.** `layout.json` →
  `shared_remote.never_travels.paths` gains it beside `credentials/` and
  `app-data/`. The file holds one machine's Claude permission allow rules
  (`Bash(uv run:*)`, `Bash(make:*)`); a shared copy would let anyone with write
  access widen what runs without a prompt on every teammate's computer at their
  next update. It belongs to no folder role, so `never_travels.roles` is
  unchanged.
- **`never_travels.paths` holds files as well as folders.** An entry ending in
  `/` is a directory and covers everything under it; any other entry is one
  file, matched exactly. Both compare case-insensitively.
- `templates/agent/gitignore` ignores `.claude/settings.local.json`. The rest
  of `.claude/` is untouched by this rule.

### For hosts

- Drop every `never_travels` path from what you share, files included. A
  team library refuses a version that still contains the file; a version that
  removes it is accepted, so a folder that already shared it heals on its next
  share. Nothing to migrate.

## 1.8.0 — shared agents

Additive. Every 1.x folder stays valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.8.0 folder, because the majors match.

### Added

- **`layout.json` → `shared_remote`.** How an agent folder travels through a
  shared remote such as a team library: the agent folder is the tree as it is
  on disk (`tree: "agent_folder"`, `cinna-agent.json` at the root), on one
  branch (`default_branch: "main"`, `one_branch: true`). `never_travels` names
  the paths of the `credentials` and `runtime_data` roles (`credentials/`,
  `app-data/`) and points at the `secret_files` rule; `local_state` names where
  a host keeps its per-machine link to the remote (`app-data/desktop.json`, key
  `shared_remote`, fields `kind`, `repo_id`, `clone_url`, `kind` one of
  `cinna`/`external`). That file sits under `app-data/`, so it never travels.
  Hosts and the server read these keys rather than prose.
- **Workshop role `Marketplaces`** (`role: "marketplaces"`, a directory that
  survives updates): external marketplace checkouts, managed by the host and
  never edited by the workshop assistant. `templates/root/gitignore` ignores it.
- **`schema/cinna-marketplace.schema.json`** for `.cinna-plugin/marketplace.json`,
  Claude-compatible at the top level, with an optional `metadata.cinna` block per
  entry (`kind`, `minContract`). Unknown keys are accepted everywhere; a host
  warns about them and never rejects. Pointed at from `kit.json` →
  `marketplace_schema`.
- **`bundle` in `cinna-agent.json`** is registered (`x-scope: "host:cinna-core"`,
  ignored on import): the revision block cinna-core writes when it exports an
  agent to a shared tree. Other hosts preserve it and ignore it.

## 1.7.0 — issued agent API keys

Additive. Every 1.x folder is still valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.7.0 folder, because the majors match.

### Added

- **Issued `agent_api` keys reach local agents.** A producer's owner can issue
  an API key to a person; that person's key credential may now be delivered by
  Cinna Desktop (it opts in) and, as before, synced to their cloud agents.
  Connections (agent-to-agent `agent_api` credentials) are still never
  delivered locally. A key's slot is its `service_uri`, `<producer-slug>-api` by
  default. The entry is Bearer-only: identity is bound to the key, so no
  identity header is sent.
- **`unavailable_reason` gains `key_revoked`, `key_expired`, `key_paused`**, each
  with a `key_status` detail (`revoked_by_issuer`, `producer_removed`,
  `issuer_removed`, `expired`, `api_disabled`, `external_access_paused`). The
  same token-less entry shape is written in the cloud and on Desktop.
  `key_paused` recovers by itself; the other two do not.
- **`cinna_credentials.agent_api_session(slot, *, requests=False)`** in
  `templates/agent/scripts/cinna_credentials.py`: a stdlib client
  (`get`/`post`/`put`/`patch`/`delete`/`request`, `get_json`/`post_json`,
  `.base_url`, `.spec_url`) that joins relative paths onto `base_url`, re-reads
  the token on every request, and sends `Authorization` only to `base_url`'s
  exact origin, on every redirect hop too. `requests=True` returns an
  origin-pinned `requests.Session` when `requests` is installed.
- `HELPER_VERSION` is `1.7.0`; the unavailable hints name the new reasons and
  append `key_status`.

### For hosts

- Desktop lists and delivers `agent_api` only with
  `?include=agent_api_keys`, only for the caller's own key issued to them, and
  delivers only an active key; other statuses are refused with the reasons
  above. Public URLs are recomputed on every delivery.

## 1.6.0 — the Cinna Task Protocol

Additive. Every 1.x folder is still valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.6.0 folder, because the majors match.
Nothing in an agent folder moves.

### Added

- **`protocols/tasks.schema.json`** — the Cinna Task Protocol (CTP) v1, MCP
  binding: the eight tools every Cinna host registers on the MCP server named
  `cinna` (`tasks_targets`, `tasks_list`, `tasks_get`, `tasks_create`,
  `tasks_update`, `tasks_comment`, `tasks_report`, `tasks_reply`), their input
  schemas, the `category` and report-status words, the result packet and the
  turn context block. Hosts load this file and assert their registered tools
  equal it; it is data, so it is part of the contract bundle.
- **`skills/cinna-tasks/`** — the platform-owned skill that teaches the
  protocol (`SKILL.md`, `references/file-protocol.md`), versioned with it.
  Hosts deliver it to agents; it is not copied into agent folders, and an agent
  folder's own `skills/` is unaffected.
- `kit.json` names both: `protocols.tasks` and `platform_skills.cinna-tasks`.

### For hosts

- The tool names replace the hosts' earlier dialects (Cinna Desktop's
  `task_*` / `handover_*`, cinna-core's `agent_task` server). The schema's
  `aliases` block records the old names; they are never registered as tools,
  only kept in pre-approval lists for one release.
- cinna-core agent environments now serve these tools on `cinna` and carry the
  schema and the skill at `/app/core/protocols/tasks.schema.json` and
  `/app/core/skills/cinna-tasks/`.

## Google Meet credential types

No contract-version change. The credential `type` values gain `gmeet_oauth` and
`gmeet_oauth_readonly` (`cinna-agent.schema.json`, `kit.py`, `guides/04-credentials.md`).
Like every OAuth type they are cloud-only: the kit never fills them locally, so a
slot of either type stays a placeholder until the agent runs in the cloud. Nothing
in an existing folder moves, and a tool that does not know the two values still
operates the folder, because the majors match.

## Desktop installs the full kit

Documentation update, with no schema or contract-version change. Cinna Desktop now
bundles the whole kit — guides, assistant notes, `tools/kit.py` — and installs it into
`.cinna-kit/`, so `assistants/cinna-desktop.md` and the root `AGENTS.md` stop saying a
desktop workshop may hold only the contract. `kit.py` still needs `uv` or Python 3.10+.

## Desktop local scheduling guidance

Documentation update, with no schema or contract-version change. Desktop supports
reviewed `static_prompt` and `script_trigger` schedules while open with the owning
profile active. Its editor saves presets, selected weekdays/hours, or advanced
numeric cron with a frozen explicit timezone. One overdue execution covers missed
times after sleep, shutdown, or profile inactivity; enabling starts in the future.
A script is quiet only for exit 0 and untruncated stdout whose trimmed value is
exactly `OK`; stderr is retained and does not change that decision. Other completed
results start one agent task. Interrupted commands are never automatically replayed.
Definitions travel with an agent, but consent, due cursors, and receipts stay on
each device/profile. Imported or externally changed definitions require review.

## 1.5.0 — one contract for every host

Additive. Every 1.x folder is still valid and needs no change, and a tool built
against an earlier 1.x keeps operating a 1.5.0 folder, because the majors match.
From this release the contract is minted in one place — this kit — and every
host re-bundles it rather than keeping its own copy.

### Added

- **Three fields Cinna Desktop introduced are now part of the one schema**
  (their history is in the note below):
  - `runtime.engine` — which engine the author *prefers*: `opencode`, `claude`
    (Claude Code) or `codex` (the Codex CLI). **A preference, never a
    requirement.** Absent means the host's default engine; a named engine the
    host does not support — including a value it does not recognise — runs the
    agent **on OpenCode**, and the host never refuses the folder. It is
    deliberately not an enum. `claude` or `codex` together with
    `runtime.credential` is a warning: those engines run under their own CLI
    login, so the credential is ignored. On cloud import the preference picks
    the new agent's environment SDK — `claude` becomes Claude Code, anything
    else OpenCode — and an existing agent's engine is left as it is.
  - `runtime.complexity` — `simple` | `medium` | `complex`, a portable
    alternative to a concrete model id that the host resolves against the
    models its credential offers. Like `engine` it is deliberately not an enum,
    so an older strict validator never rejects a tier a newer minor adds. An
    unrecognised tier is a warning and reads as no tier; a manifest carrying it
    together with `runtime.model` is a warning, and the model wins.
  - `handovers[].target_kind` — an optional host role, without an enum. The
    exact pair `target_kind: "coordinator"`, `target_slug: "coordinator"` is
    Cinna Desktop's explicit return to the coordinator owning the current task;
    `target_kind: "coordinator"` with any other slug is an error, a non-string
    kind is an error, and any other kind is accepted and grants nothing.

  `kit.py validate` checks all three with the desktop validator's severities.
- **Every schema property is annotated with `x-scope` and `x-import`.** These
  are JSON Schema annotations and change no validation outcome. `x-scope` is
  `portable` (every host gives the field one meaning), `host` (interpreted by the
  host that wrote it: `runtime.permissions`), or `host:<name>` (registered to one
  host so nobody reuses the name: `handovers[].target_kind` is
  `host:cinna-desktop`). `x-import` records what `cinna agent import` actually
  does with the field — `imported`, `ignored`, or the mapping. Reading them
  answers "does this reach the cloud?" without reading the importer:
  `runtime.engine` is carried, while `runtime.model`, `runtime.complexity`,
  `runtime.credential` and `runtime.permissions` stay local.
  `publications.schema.json` is annotated too; its `x-import` describes how the
  import reads and writes the ledger, since the file itself never travels.
- **A host-registered or not-yet-registered field is preserved and ignored.** A
  host may ship a field before this contract names it, or register one for
  itself; every other host keeps the key untouched when it rewrites the
  manifest, gives it no meaning, and the cloud import ignores it.
- **`conformance/` — the contract's own test set.** `conformance/manifests/*.json`
  pairs a manifest with the field paths a validator must report for it: errors
  (the exact set), warnings that must appear, and warnings that must not.
  `conformance/README.md` states the format and the matching rule. Every
  validator of this contract — `kit.py` and the desktop's — runs the whole set
  in its tests, so two hosts can no longer disagree about a manifest silently.
  The directory ships in the contract bundle.

### Changed

- **`runtime.model` no longer claims to seed the cloud's model override.** The
  cloud import has never read it; the description now says so. Likewise
  `schedules[].timezone` is documented as what it is on import — the cloud
  schedule's timezone, UTC when absent — rather than local-only metadata.
- **`schedules` and `handovers` are described for both hosts.** Platform import
  creates schedules; Cinna Desktop can run `static_prompt` and `script_trigger` schedules
  locally after a separate per-profile, per-device opt-in, only while the app is
  open. Handovers name sibling agents unless a host-registered `target_kind`
  says otherwise.
- **The agent and root `gitignore` templates ignore every credential value the
  contract names.** They covered only `credentials/.env` and
  `credentials/credentials.json`, while `cloud_import_excludes` and
  `secret_files` also treat a root `credentials.json`, every dotenv shape
  (`.env`, `.env.<suffix>`, `<name>.env`) and `*.pem` / `*.key` / `*.p12` as
  secret — so a scaffolded folder could commit a file the export would never
  send. Files ending `.example`, `.sample` or `.template` stay tracked, matching
  `secret_files`' `unless`. Existing folders keep their own `.gitignore`; copy
  the Secrets block across by hand.

### Note — contract versions minted outside this kit

Before 1.5.0, Cinna Desktop kept its own copy of this contract and minted
versions in it. The two histories diverged, and this note records them so this
file is the complete one:

- **1.1.0 was minted twice.** Here it is "skills are folders" (below). In Cinna
  Desktop it was **work complexity**: optional `runtime.complexity`
  (`simple` | `medium` | `complex`), mutually exclusive with `runtime.model`.
  Writing both is refused by the desktop; reading both is a warning and the model
  wins, and an unrecognised tier reads as no tier rather than a broken folder, so
  a host keeps running what a newer tool wrote. It exists because a model id is
  the least portable thing a manifest can carry — it is wrong on a machine with a
  different credential and stale when the provider retires it — while `medium`
  means the same everywhere; a host should resolve a tier against its live
  catalogue by model family, not against a table of ids.
- **1.2.0 — engine (Cinna Desktop).** Optional `runtime.engine`, first `opencode`
  and `claude`, later `codex`. An unrecognised value read as "no engine
  declared", and the schema deliberately left the value set open. `claude` with
  `credential` was refused on write and a warning on read, with the credential
  ignored, because that engine resolves its own login.
- **1.3.0 — explicit coordinator handback (Cinna Desktop).** Optional
  `handovers[].target_kind`, without an enum. Only the exact pair
  `target_kind: "coordinator"`, `target_slug: "coordinator"` enables the
  desktop's return to the coordinator already owning a handed-off task, and an
  eligible agent may end a successful answer with `/handback <note>`, which the
  desktop consumes only for an already handed-off owner after all questions are
  settled. An absent kind keeps sibling-slug semantics, including for a sibling
  literally named `coordinator`; an unknown kind grants no handback authority.
- **1.4.0** is the first version both carried, and its entry below is shared.

1.5.0 adopts all three fields as described above. Nothing in a folder written
against any of these versions needs migrating: minors gate nothing.

## 1.4.0 — cloud and local credential delivery

- One reader for injected and cloud credential arrays, legacy objects, and local env files; strict slot lookup and service-account side files.
- Exclude the entire credentials directory from exports and content hashes.
- Reconcile the core skills folder definitions with Desktop runtime, schedule, and coordinator handback fields. Publication history remains in publications.json.
- Desktop attachments and generated secrets are host-owned; no credential values enter the manifest.
- An injected entry the host could not deliver may carry `unavailable_reason` (a Core refusal reason such as `local_use_not_allowed` when the owner has not allowed use on recipients' computers). The reader treats it like a placeholder (no env fallback) and names the reason in its error and in `cinna_credentials.py` status output.
- Desktop only receives credential types that work locally out of the box (email IMAP/SMTP, Odoo, API token, Google service account). OAuth, SSH key, Agent API and MCP provider credentials are never delivered to Desktop; attach them in the cloud instead.
- A type or `service_uri` resolves a slot only when exactly one declared slot matches; otherwise the reader raises an ambiguity error instead of picking the first.

## 1.1.0 — skills are folders

Additive. Every existing agent folder is still valid and needs no change; a tool
built against 1.0.0 keeps operating a 1.1.0 folder, because the majors match.

### Added

- **`skills/` — one folder per skill, at the agent root.** A skill is one
  standalone capability, packaged as `skills/<name>/SKILL.md` (YAML frontmatter
  plus a markdown body) with optional `scripts/`, `references/` and `assets/`
  beside it. It is shaped like the open Agent Skills standard, which is what
  buys the behaviour the folder exists for: the engine reads only every skill's
  `name` and `description` up front and loads a body when that skill is actually
  invoked, so a capability can be as long as it needs to be without sitting in
  the prompt all the time. `layout.json` declares the folder with role `skills`
  and `survives_update: true`, and `templates/agent/skills/README.md` explains
  the layout in the scaffold. Two frontmatter fields are validated: `name`
  (`^[a-z0-9]+(-[a-z0-9]+)*$`, 1–64 characters, and it must equal the folder
  name) and `description` (1–1024 characters). Everything else in the
  frontmatter is passed through untouched. Caps: 50 skills per agent, 16 MB
  across `skills/`; a body over 64 KB is still shipped but flagged. A skill name
  may not collide with a platform command name (`files`, `files-all`, `run`,
  `run-list`, `skills`, `session-recover`, `session-reset`, `session-improve`,
  `webapp`, `rebuild-env`, `agent-status`). `skills/` is **not** in
  `cloud_import_excludes`: it is part of what the agent *is*, so it travels.

- **Two sections on designing around skills, and on publishing one.**
  `guides/08-knowledge-and-local-skills.md` gains both. *Designing around skills*
  turns the split table around for the design phase: an agent with several distinct
  internal workflows gets one skill folder per workflow by default, and a prompt
  that only routes between them; the tiebreak for a workflow that argues otherwise
  is separate trigger + separate output + reusable by another agent. *Publishing a
  skill* covers the other end — `cinna skills publish <slug> <name>`, or the
  **Addons** tab's **Share…** on the agent's page. Two facts that section exists to
  state: publishing reads the **cloud** agent's workspace, never this folder, so the
  agent must already be in the cloud (`guides/11-go-cloud.md`) and the local edit
  must have travelled there first — a revision is immutable, and publishing a stale
  copy cannot be undone, only appended to. A package is also **private by default**,
  so the bare command succeeds, prints a catalog URL and shares the skill with
  nobody — the guide hands over `--visibility public` (or `--visibility users
  --grant <email>`) and never the bare form. And the secret gate is filename-based
  only: nothing reads inside the files. `templates/agent/AGENTS.md` carries the rule
  in one line; the `knowledge` rung's `trigger` in `kit.json` (and its two
  restatements in `README.md`) widens to fire on a finished skill worth publishing,
  not only on three capabilities or a page of domain docs. Guidance only — no folder
  role, manifest field or validation rule moved, which is why this sits under
  contract 1.1.0 rather than bumping it.

- **A `design` rung, and guide 13 on the patterns behind it.**
  `guides/13-design-patterns.md` lifts the house style of agents running in
  production into one guide: the prompt routes and skills execute; an external
  credential lives in one narrow producer, even for a private agent; one
  pre-computed payload per question, so the model never does arithmetic; durable
  state in SQLite under `app-data/storage/`; side effects behind a confirmation
  gate, `--dry-run`, an idempotency key and an audit log; recorded test scenarios
  under `docs/test_scenarios/`, re-run after any prompt, model or provider change;
  a strong building model and a small conversation model; and a
  `docs/AGENT_DEVELOPMENT.md` with a defects log. Its §0 is an advisor table: the
  assistant *recommends* a pattern, with the reason, when its trigger fires, and
  then builds what the user chooses. `kit.json`'s ladder gains the `design` rung
  after `scripts` (`README.md` restates it), `START.md`, `templates/root/AGENTS.md`
  and guide 01 carry the advisory duty in a sentence each, and
  `templates/agent/docs/WORKFLOW_PROMPT.md` gains a scope stanza and an optional,
  commented-out routing table. `kit.py list` reports the rung once an agent has
  `docs/AGENT_DEVELOPMENT.md` or `docs/test_scenarios/`. Guidance only: both are
  domain docs under the existing `docs/` role, nothing validates them, and no
  folder role, manifest field or validation rule moved — contract 1.1.0 stands.
  The same guide ships to cloud building sessions as
  `/app/core/prompts/AGENT_DESIGN_PATTERNS.md`.

### Changed

- **`docs/` is no longer where a local skill is documented.** Its `layout.json`
  role text drops "one doc per local skill" — `docs/` is the three
  document-backed prompts and the command catalog. **The `docs/skill_*.md` form
  is legacy, not removed**: those files still ship, still travel to the cloud,
  and are still read by an agent whose workflow prompt points at them. What they
  do not get is the engine's own progressive disclosure, because nothing but the
  prompt knows they exist. `guides/08-knowledge-and-local-skills.md` is rewritten
  around the folder convention and carries the five-step migration for one
  legacy doc — to be applied when you next touch that capability, never as a
  sweep. Half a migration is worse than none: a capability living in both
  `docs/skill_x.md` and `skills/x/SKILL.md` is two sources of truth, and the
  agent follows whichever it reads first.

## 1.0.0 — first contract release

The kit's conventions become a versioned **contract**, so a second host — Cinna
Desktop — can create, validate and export agent folders this kit accepts
unchanged, and the other way round. `kit.json`, `layout.json`,
`CONTRACT_VERSION`, this file, `schema/` and `templates/` are that contract; the
guides and `tools/` stay kit-only.

### Breaking

- **`contract_version` replaces `schema_version` as the compatibility gate.**
  Every manifest records the contract version it was scaffolded with, and
  `kit.py validate` compares its major against this kit's: the same major runs
  silently whatever the minor, a newer major is an error asking you to
  `kit.py refresh`, an older major is a warning saying the folder can be
  migrated. The integer `schema_version` is still *parsed* — a manifest carrying
  it is read, never rejected — but nothing branches on its value any more.
  Re-stamp a pre-1.0.0 manifest by adding `contract_version` and `id`.
- **A manifest carries a stable `id`** (UUID v4), written once at scaffold and
  never rewritten. Identity now survives a folder move or a slug rename, so
  chats, publications and cloud twins stay attached to the agent rather than to
  its path.
- **Identity is required of everything but a legacy folder.** `contract_version`
  and `id` are deliberately *not* in the schema's top-level `required`, because a
  legacy folder must still parse — legacy meaning "carries `schema_version` and
  neither of them". Such a folder gets one warning asking for a re-stamp;
  anything else missing them is an error. The rule is encoded in three places —
  the Compatibility table below, `schema/cinna-agent.schema.json`'s identity
  `$comment`, and the desktop's `checkIdentity()` — and a change to one is a
  change to all three.
- **`cloud` becomes `publications[]`, in a new sibling file.** One entry per
  instance the agent was published to — `{platform_url, agent_id, workspace,
  imported_at, updated_at, contract_version, content_hash}` — because a single
  `cloud` object cannot express an agent published to two servers. The ledger
  lives in `publications.json` beside the manifest rather than inside it: it is
  mutable per-instance sync state, not identity, and each entry records a
  `content_hash` **of the exported tree** — a tree the manifest is a member of,
  so a hash stored in the manifest could never match the tree it describes. The
  old `cloud` object is still accepted and still parsed; every manifest write
  migrates it, and a stale `publications` array with it, into the ledger — all of
  one key or none of it, never half. `validate` names either key until it moves.

### Added

- **`layout.json` — the folder model as data**, so every host reads the rules
  instead of hard-coding them: the role of each workshop and agent folder and
  whether a refresh may replace it (`survives_update`), the
  `cloud_import_excludes` list and the semantics its notes define, the
  `secret_files` rules, the `scaffold_ignore_files` dotless-to-dotted pairs, the
  `local_command_runner` rule that turns a cloud-first `python …` command into
  `uv run …` when the agent has a `pyproject.toml`, and `desktop_owned`. The
  contract's own version ships beside it in `CONTRACT_VERSION`.
- **Nothing that can hold a credential value travels or is committed.** One rule,
  kept identical in three places: `cloud_import_excludes` (what never travels),
  `templates/agent/gitignore` (what is never committed) and every validator's
  secret check. It covers `credentials.json` — what the platform injects at the
  agent root, and what `scripts/cinna_credentials.py` reads in the cloud, so a
  folder that has run there can otherwise carry live values home — plus any
  `.env`, `*.pem`, `*.key`, `*.p12` and `*.tmp`. What a glob cannot express is
  declared instead as `layout.json`'s `secret_files` rules: every dotenv shape
  (`.env`, `.env.<suffix>`, `<name>.env`) holds a value unless the name ends
  `.example`, `.sample` or `.template`. A host applies that rule to the file set
  it *hashes*, not only to the files it copies — a path withheld from the upload
  but counted in the hash moves the hash for a change that can never be
  published, which reads as unpublished changes forever.
- **Optional manifest `runtime`** — `{model, credential, permissions}`.
  `credential` is a *reference* (a credential type, or the name of a credential
  configured in the host), never a key or a value: one that looks like a secret
  is an error telling you to rotate it, because a value in the manifest is
  already in every copy, export and hash of the folder. Absent means "use the
  host's default runtime", which is what a freshly scaffolded agent does.
- **Optional manifest `created_at`** (ISO 8601, UTC), written by the scaffolder.
- **`app-data/desktop.json` is named as the single desktop-owned file.**
  `layout.json`'s `desktop_owned` block freezes exactly the keys another tool may
  read — `api_base_url`, `agent_token`, and an optional `chat_path` — and
  everything else in that file is Cinna Desktop's to shape. `kit.py` reads those
  keys and no others; it never writes the file, never commits it, and never
  prints its contents. It is git-ignored and excluded from cloud import already.
- **`kit.py chat <agent-folder> "<prompt>"`** — send one prompt to a locally
  running agent through Cinna Desktop's local API and stream the answer back.
  It is how you test an agent for real instead of role-playing it, so it **never
  falls back to role-play**: every failure exits non-zero with one line that
  could not be mistaken for the agent's answer. Nothing on any path prints the
  token or the URL. It reads `app-data/desktop.json`, so it works only while the
  desktop is running with this agent connected.
- **`publications.json`, with its own schema** (`schema/publications.schema.json`).
  Absent until the first publish, never travels to the cloud, and survives a kit
  refresh — it is the user's own record of where their agent went.

### Changed

- **`schema_version` leaves the `/agent-start/version` response, and `kit.json`
  with it.** `GET /agent-start/version` — the unauthenticated endpoint
  `kit.py refresh` polls — returned a `schema_version` key on every response. It no
  longer does, and the same field is gone from `kit.json`. The two moved in one
  change on purpose: a number served on the wire with no backing field in the
  shipped tree reads as a serving fault rather than as a deliberate removal, and
  sends a reader hunting something that is not broken. Nothing could have been
  computing from it — it was a constant, compiled into the payload, identical on
  every instance, version and request — and `contract_version` is what answers the
  version question now, on `/agent-start/contract/version`. **This is not the
  manifest's `schema_version`**, which merely shares the name: that field is live,
  it is the sole marker of a legacy folder, and it stays exactly as the Breaking
  entries above describe.
- **The cloud-import exclude list moves to `layout.json`.** It was `kit.json`'s
  `cloud_import.exclude`; it is now `cloud_import_excludes`, with its semantics
  written down beside it in `cloud_import_excludes_notes` and one matcher
  implementing them on every host: a pattern with a trailing `/` excludes that
  directory and everything under it, `*` and `?` match within one segment, `**`
  matches zero or more whole segments, and a pattern without a leading `**` is
  anchored at the agent root and must match the whole path. Alongside what it
  already excluded, the list gains the remaining editor directories (`.cursor/`,
  `.vscode/`, `.idea/`), the tool caches (`.mypy_cache/`, `.ruff_cache/`),
  `node_modules/`, `venv/`, `Thumbs.db`, git's own metadata (`.gitignore`,
  `.gitattributes`), `publications.json`, and the credential and key material
  named above. A directory is listed in **both** the root-anchored and the `**/`
  form on purpose: a `**/`-prefixed directory pattern cannot match at the root,
  so `**/.mypy_cache/` alone would miss the only one that ever exists.

  What that changes for an agent you already have:

  - `AGENTS.md` and `CLAUDE.md` were dropped by basename at any depth, so
    `knowledge/AGENTS.md` never reached the cloud. They are root-anchored now:
    the agent's own assistant wrapper still stays behind, and one you wrote
    inside `docs/` or `knowledge/` travels.
  - `README.md` and `Makefile` **at the agent root** are newly excluded — the
    platform provides its own, and catalogued commands resolve through
    `docs/CLI_COMMANDS.yaml` rather than through `make`. `docs/README.md` and
    `scripts/README.md` are untouched; that is what the anchoring buys.
  - `.gitkeep` is newly excluded at any depth, so an agent whose `files/` holds
    nothing else no longer creates an empty `files/` in the cloud workspace.
  - `*.pyc` is now `**/*.pyc` rather than a basename match — the same files, by
    a mechanism another host can implement from the list alone.
  - The export no longer drops a file merely because its name starts with
    `.env.`. That short-circuit also swallowed `.env.example`; the `secret_files`
    rule decides now, and it spares `.example`, `.sample` and `.template`
    explicitly.

  **Two deliberate divergences from the desktop's authored list**, recorded here
  because anyone comparing the two lists will otherwise read them as drift:

  - **`credentials/` stays excluded wholesale**, documentation included; the
    finer per-file list does not apply inside it. The platform generates its own
    `credentials/credentials.json` and `credentials/README.md` on every
    credential sync and feeds that README straight into the agent's system
    prompt — so a local `credentials/README.md` that travelled would inject
    local-machine `.env` instructions into a cloud agent's prompt until the first
    sync silently overwrote them. `credentials/.env.example` is excluded with it:
    on its own it buys nothing.
  - **The pattern `**/*.env` is added.** The authored list carries `**/.env` and
    `**/.env.local` but not `**/*.env`, so `prod.env` or `staging.env` at any
    depth would travel under it. The three dotenv globs are a belt-and-braces
    subset of the `secret_files` rule, kept for a host that has not implemented
    that block yet; the rule is the authority.

- **The export walk is the same walk on both hosts, and it refuses rather than
  guessing.** Symlinks are never followed and never listed, an excluded directory
  is never descended into, and a directory or file the walk could not read is
  named and stops the export — a complete-looking tree with a subtree missing
  from it yields a `content_hash` that reads "up to date" forever.
  `kit.py export --hash` prints that hash: it is the number a publication entry
  records.
- **The scaffold's tokens are UPPER_SNAKE, and the manifest is filled by
  substitution like every other template file.** The set is `NAME`, `SLUG`,
  `DESCRIPTION`, `ID`, `CREATED_AT`, `CONTRACT_VERSION` and `KIT_VERSION`, each
  written in the templates as its name between double braces. The template used
  to carry literal sample text (`"New Agent"`, `"new-agent"`) that the tool
  patched onto the parsed manifest afterwards; one substitution pass now fills
  the whole tree, escaping values as JSON string bodies inside `.json` members,
  which is what lets two hosts scaffold byte-identical folders. `kit.py new`
  gains `--description` (it fills the DESCRIPTION token) and `--json`, which
  prints `{path, slug, id, contract_version}` and nothing else.
- **The dotless-to-dotted ignore-file pairs are declared data.** They live in
  `layout.json`'s `scaffold_ignore_files`, per template tree, instead of being
  prose in this file — which meant a scaffolder could restore `gitignore` and
  miss `app-data/cache/gitignore`. The files still ship dotless, and
  `templates/agent/credentials/.gitignore` still keeps its dot on purpose.
- **`Cloud/` holds one workspace per instance, `Cloud/<host>/`.** An account on two
  Cinna instances is two accounts, so a cloud workspace is named by the host it
  belongs to — `Cloud/acme.opencinna.io/` — and `kit.py list` reports each of them
  under its own heading. **An existing flat `Cloud/` keeps working**: it is still
  recognised, still listed, and lists alongside per-instance workspaces in the same
  run, so nothing has to be moved. Two smaller changes ride along: the heading above
  a listed workspace now names which workspace it is, and the table gained a
  `DESKTOP` column saying whether Cinna Desktop has that agent connected. `CLOUD`
  now answers `yes` for a folder whose `publications.json` records a publication,
  where it used to read only the deprecated `cloud` stamp — the same question, asked
  of the file the answer moved into. `list` output is written for a person to read
  and has never been a declared contract surface; nothing should parse it.

## Pre-contract — the first kit

First published kit, before the conventions were versioned as a contract.

- **`uv` is the kit runtime.** Setup checks for `uv` and installs it when missing;
  the kit tool is always invoked as `uv run .cinna-kit/tools/kit.py …` (it carries
  PEP 723 inline metadata, `requires-python >= 3.10`), so the macOS system Python
  3.9 is never a blocker. A bare `python3` below 3.10 now prints the `uv` fix
  instead of a dead end.
- `cinna-agent.json` carried **`schema_version` `1`**. Every agent this kit
  scaffolded recorded it, and `kit.py` refused a manifest whose `schema_version`
  was higher than the one it understood. **Superseded by 1.0.0:**
  `contract_version` is the gate now and nothing branches on the integer; a
  folder carrying `schema_version` and neither `contract_version` nor `id` is a
  legacy folder — read, reported, and asked for a re-stamp.
- Local agent layout mirrors the cloud workspace one-for-one: `docs/`, `scripts/`,
  `knowledge/`, `files/`, `config/`, `credentials/`, `app-data/{storage,cache,uploads}/`.
- Prompts live in `docs/WORKFLOW_PROMPT.md`, `docs/ENTRYPOINT_PROMPT.md` and
  `docs/REFINER_PROMPT.md` — the same three files the platform reconciles.
- `docs/CLI_COMMANDS.yaml` is cloud-first: commands use `python scripts/x.py` with
  paths relative to the workspace root. The `Makefile` mirrors each command with
  `uv run` for local use.
- `scripts/cinna_credentials.py` is the portability shim: `credentials.json` in the
  cloud, `credentials/.env` locally, one `get_credential()` call either way.
- `scripts/update_status.py` writes `app-data/storage/STATUS.md` atomically with
  YAML frontmatter (`status`, `summary`, `timestamp`).
- The capability ladder in `README.md` is the discovery mechanism; nothing is added
  to an agent until its trigger fires.
- Ignore rules that exclude paths ship as dotless `gitignore` files
  (`templates/agent/gitignore`, `templates/agent/app-data/cache/gitignore`,
  `templates/root/gitignore`). `kit.py new` restores the dot in the created agent;
  when you install `templates/root/` by hand, copy `gitignore` to
  `<root>/.gitignore`. (Shipping them dotted would make them live ignore rules
  wherever the kit is stored, hiding scaffold files from that repository.)
  `credentials/.gitignore` keeps its dot — it names files no repository should track.

## How to read a future entry

Each release lists, in this order:

1. **Breaking** — a convention that makes an existing agent invalid. `kit.py validate`
   will flag it; the entry says how to migrate.
2. **Added** — new optional artefacts. Existing agents keep working untouched.
3. **Changed** — wording, defaults, guide reorganisation. No action needed.

A bump of the contract's **major** version is always a Breaking entry.

## Compatibility

| Folder vs. tool | Behaviour |
|-----------------|-----------|
| Same major | Run as-is, whatever the minor. |
| Folder major **newer** | Refuse to run it: "update the app" / "refresh the kit". |
| Folder major **older** | Migratable — apply the Breaking entries for the gap, which is what a "Migrate to contract N.0" action does. |
| No `contract_version` | Unknown. Treat as legacy, read it, ask for a re-stamp. |
