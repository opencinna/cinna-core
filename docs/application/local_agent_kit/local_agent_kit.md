---
feature: local_agent_kit
domain: application
one_liner: "Gives anyone without a Cinna account a versioned starter kit for building local AI agents in a layout compatible with a future cloud agent workspace."
docs:
  tech: local_agent_kit_tech.md
---
# Local Agent Kit

## Purpose

Lets someone with **no Cinna account** and any local coding assistant (Claude
Code, Codex, opencode, …) start building AI agents on their own machine today,
using conventions that are byte-compatible with a Cinna cloud agent workspace —
so the agent moves to the cloud later without being rewritten.

The user pastes one prompt into their assistant:

```
read https://<instance>/agent-start and help me start making my agents
```

The assistant fetches a versioned, platform-maintained *kit* from the public
`/agent-start` surface: how to lay out a local folder tree, how to build an agent
whose layout and metadata mirror a cloud agent, a *capability ladder* that adds
only the artefacts a task actually needs, and a *go-cloud* playbook that turns
one of the local folders into a real Cinna account workspace and imports an
agent into it with one command.

## Core Concepts

- **The kit** — A tree of markdown guides, a JSON index, a folder model, a
  manifest schema, scaffold templates, and a stdlib-only Python helper
  (`kit.py`), authored under `docs/local_agent_kit/` and served rendered
  (instance placeholders filled in) at the public `/agent-start` surface. See
  [tech](local_agent_kit_tech.md) for the routes, rendering and versioning.
- **The contract, and the guides** — The kit has two halves with two audiences,
  and only one of them is a promise to anybody.
  - The **contract** is the machine-readable half: `kit.json`, `layout.json`,
    `CONTRACT_VERSION`, `CHANGELOG.md`, `schema/**`, `templates/**` and
    `conformance/**` (the contract's own test set, below). It is
    what a *second host* — Cinna Desktop — needs in order to create, validate
    and export agent folders that `kit.py` accepts unchanged, and the other way
    round. It is published on its own as `GET /agent-start/contract.tar.gz`
    (rooted at `cinna-contract/`) with `GET /agent-start/contract/version`
    beside it, so a host that wants none of the prose can pull and pin just
    this.
  - The **guides and tools** — `START.md`, `README.md`, `guides/`,
    `assistants/`, `tools/kit.py` — are prose for a human or a coding
    assistant. They ship in the full kit only, and nothing outside this
    repository depends on their shape.
  - **The contract is a declared member subset of the one tree, never a second
    tree.** There is no `contract/` directory in this repository and no copy to
    keep in step: the same rendered snapshot is packed twice, once whole and
    once filtered. Two trees would be two truths, and the drift would surface
    only when a desktop scaffold and a `kit.py new` scaffold stopped matching —
    which is exactly the failure the contract exists to prevent.
- **Three version numbers, three questions.** They are easy to confuse and each
  answers something the others cannot.
  - `kit_version` — a content hash over the rendered tree, moving on any
    guide, template or tool edit. Answers *"is my copy of the kit current?"*,
    and it is what `kit.py refresh` polls and what every ETag is keyed on. It
    gates nothing.
  - `contract_version` — a hand-maintained semantic version (`1.44.0` today; 1.44.0 gives cloud agents and the Cinna CLI `messages_send` too: they prepare a draft for the user to approve and get the result `pending` (`x-hosts` in `protocols/messages.schema.json` says which host blocks), see [User Messages](../user_messages/user_messages.md); 1.43.0 lets a message attach files under `app-data/storage/` (wording of the `files` description in `protocols/messages.schema.json`, no shape change); 1.42.0 adds `protocols/messages.schema.json`, the `messages_send` tool of Cinna Desktop, which cloud agents do not have, see [User Messages](../user_messages/user_messages.md); 1.41.0 is guide 15 only: in the cloud the same `gh` and `git` commands work, as Cinna signs them in to the repositories an agent's plugins need while its owner runs it; 1.40.0 lets a marketplace plugin declare the repositories it works with and the MCP servers it needs in `.cinna-plugin/plugin.json`, adds the `cinna_repos.py` helper and the `marketplace_plugins[].repositories` pin, additive; 1.33.0 is wording only: guide 13 gains §12, the agent's role (assistant, autonomous, or both as two agents), and §13, the on-request "review my agent" checklist that recommends and changes nothing until the user picks, with the §0 table, START, README and the root `AGENTS.md` template pointing at both, no manifest or schema change; 1.32.0 adds three optional agent-root roles in `layout.json` that survive an update, `python_dependencies` (`workspace_requirements.txt`), `system_packages` (`workspace_system_packages.txt`, apt) and `environment_setup` (`agent_env_setup.sh`, run as root by the cloud container after apt and pip; never run by the kit), and two advisory `validate` warnings for the script (CRLF line endings, no `set -e` line), with no manifest or schema change; 1.31.0 is one account workspace per account under `Cloud/` (guide 11 step 5; no manifest, schema or helper change); 1.30.1 is wording only: guide 04 states the real `file` lookup order; 1.30.0 adds the `file` credential type ("Secret file"): a slot may be `type: "file"` with an optional `filename`, and `cinna_credentials.py` (`HELPER_VERSION` 1.30.0) gains `credential_file_path(name)` and `credential_file_bytes(name)` (see [Secret File Credentials](../../agents/agent_credentials/file_credentials.md)); 1.29.1 is wording only for folders: `cinna_credentials.py` (`HELPER_VERSION` 1.29.1) never re-creates the scratch folder Cinna Desktop removed at lock and raises `CredentialLocked` instead, and a broker `404` is a plain `CredentialError`; 1.29.0 lets `cinna_credentials.py` (`HELPER_VERSION` 1.29.0) read the credentials of a Cinna Desktop agent whose credentials are locked from a loopback broker, with a new `CredentialLocked` error and `service_account_file_path(slot)`; the cloud never sets the broker variables (see [Desktop Credential Delivery](../desktop_credentials/desktop_credentials.md)); 1.28.0 adds the optional reserved Details page `docs/AGENT_DETAILS.html` / `.md` (`layout.json` `agent.details_files`) and guide 16, which says when to write one and the authoring rules; 1.27.1 is wording only: guide 13 and the Cinna Desktop assistant file say `runtime.engine`, `runtime.credential` and `runtime.model` are set only when the user asks, and the `runtime` block is never rewritten from an older copy; 1.27.0 adds a line to the agent template's `AGENTS.md` sending a running agent to guide 15 when the user wants to work on a GitHub repository, and a guide 15 rule never to set a commit identity (Cinna Desktop supplies the user's); 1.26.1 is wording only: guide 15 relays every `gh`/`git` sentence that asks the user to act and retries once on a try-again-in-a-moment sentence; 1.26.0 adds guide 15, working on a GitHub repository with `gh` and `git`, which Cinna Desktop authenticates, wording only for folders; 1.23.0 makes a bearer `api_token` slot declare only `api_token` (guide 04), has `cinna_credentials.py` (`HELPER_VERSION` 1.23.0) derive `http_header_name` / `http_header_value` from `.env` exactly as core does and add `api_token_headers(slot)`, and has `kit.py validate` warn on `credentials[].fields` listing `api_token_template` without `api_token_type`; 1.22.0 is wording only: `publications.json` `skills[].revision_number` is the revision the folder holds and `content_hash` that revision's hash, and guide 08 tells the agent to ask the person to press **Edit skill** on a catalog pin they may edit rather than copy it into `skills/`, with **Get Version N** for a newer version and a share from an older one refused (see [Agent Skills](../../agents/agent_skills/agent_skills.md)); 1.21.0 is wording only: cinna-core hosts dashboards for cloud agents, so it registers `dashboards_tiles` and `dashboards_update_tile` like Cinna Desktop, sends the web-view sandbox as the CSP `sandbox` directive with `frame-ancestors`, ignores `refresh.on_app_start` (tiles refresh when opened), runs `.js` endpoints with the environment's `node`, and resolves `bundle:` references to an agent the viewer owns there — see [Agent Components](../user_dashboards/agent_components.md); 1.20.0 adds `protocols/dashboards-tools.schema.json` (the `dashboards_tiles` and `dashboards_update_tile` tools a dashboard host registers on the `cinna` server), `cinna.onHighlight` with the `cinna/highlight` / `cinna/highlight-ready` notifications and the `cinna/collect-context` request in the reference bridge, and wires the `dashboard-html` template to highlights; 1.19.1 states the dashboard web-view sandbox exactly in `x-web-view`, adds the reference `window.cinna` helper `protocols/dashboards-bridge.js` that every host injects unchanged, adds the `root_relative_path`, `base_tag`, `fetch_endpoint` and `sandbox_unsupported` checks, makes Node endpoints pure JS and words `CINNA_NODE` as an executable that runs a script the way `node` does; 1.19.0 adds the `dashboards/` folder role, `protocols/dashboards.schema.json` (`dashboards/1`), the `cinna-dashboards` platform skill with `scripts/check_component.py`, the `dashboard-list` and `dashboard-html` templates, `kit.py dashboards check`, conformance fixtures and guide 14, sends live views from the artifacts skill and `artifacts_publish` tool text to dashboards, renames the `artifact-sqlite-dashboard` template to `artifact-sqlite-report`, and lets any host read the manifest `bundle` block while only cinna-core writes it; 1.11.0 adds `antigravity` as a known `runtime.engine` value (a CLI-login engine, so `runtime.credential` beside it is warned about); 1.10.0 adds the manifest's `catalog_skills[]` pins (catalog skills by reference, never under `skills/`), `publications.json` → `skills[]`, `bundle_id` in `shared_remote.local_state.fields`, documents SKILL.md `credentials:` in guide 08, and gives `kit.py validate` the platform's SKILL.md rules; 1.9.0 makes `.claude/settings.local.json` a never-travels file entry of `shared_remote` (a `/`-ending entry is a folder, otherwise one exact file), so core refuses it; 1.8.0 adds `layout.json` `shared_remote`, the `Marketplaces` workshop role and `schema/cinna-marketplace.schema.json`, see [Desktop Agents](../catalog/desktop_agents.md); sharing and local installs are described in [Catalog](../catalog/catalog.md)), <!-- nocheck -->
    carried in three places that must agree (changing it also means updating `layout.json` and the pinned version in `backend/tests/unit/test_local_kit_conformance.py`, then `make sync-platform-knowledge`): the `CONTRACT_VERSION` file,
    `kit.json` and `layout.json`. Every manifest records the one it was
    scaffolded with. Answers *"may this tool operate this folder?"*
  - `schema_version` — the manifest's pre-1.0.0 legacy marker. It is still
    parsed, and **nothing branches on its value**; a manifest carrying it with
    neither `contract_version` nor `id` is read, warned about and asked to be
    re-stamped, never rejected. It answers nothing any more and survives only so
    those folders keep parsing. It is *not* in the `/agent-start/version`
    response or in `kit.json` — both dropped it, so a second number that decides
    nothing is not published on a wire anyone polls.
- **The compatibility gate is the major version, and only the major version.**
  `kit.py validate` compares the folder's `contract_version` against the kit's:
  the same major runs silently whatever the minor (minor releases are additive
  by definition), a **newer** folder major is an error telling the user to
  `kit.py refresh`, an **older** folder major is a warning saying the folder can
  be migrated — read `CHANGELOG.md`'s Breaking entries — and an unparseable or
  absent one is reported as unknown. The two directions are not one symmetric
  "mismatch" because the remedies differ. Cinna Desktop implements the same
  four-way verdict from the same table in `CHANGELOG.md`.
- **Capability ladder** — The kit's core teaching device. An agent starts with
  nothing but a prompt and grows one rung at a time, only when a rung's trigger
  fires (prompts → scripts/data → design patterns → credentials → schedules →
  status reporting → CLI commands → knowledge/local skills → multi-agent → go
  cloud). The assistant re-walks the ladder after every substantive change and is
  told, explicitly, to add nothing whose trigger hasn't fired — a hard
  anti-over-engineering rule, not a preference.
- **Design patterns and the advisor duty** — Guide 13
  (`guides/13-design-patterns.md`) lifts the house style of agents running in
  production into one guide: skills behind a routing table, an external
  credential held by one narrow producer API even for a private agent, one
  pre-computed payload per question so the model never does arithmetic, SQLite
  state under `app-data/storage/`, side effects behind a gate, `--dry-run`,
  idempotency key and audit log, recorded test scenarios under
  `docs/test_scenarios/`, a strong building model with a small conversation <!-- nocheck -->
  model, and a `docs/AGENT_DEVELOPMENT.md` with a defects log. Its §0 advisor <!-- nocheck -->
  table makes the assistant *recommend* a pattern with its reason when a trigger
  fires, before building, and then build what the user chooses. A new agent first
  settles its role (§12: assistant, autonomous, or both as two agents), and on
  "review my agent" the assistant follows the §13 review, which reports
  recommendations and changes nothing until the user picks. The guide is the
  single source for every channel: `make sync-platform-knowledge` also copies it
  raw into the cloud building prompts as `AGENT_DESIGN_PATTERNS.md` (so it must
  carry no placeholder), the §0 table is copied into `BUILDING_AGENT.md` and the
  cinna-cli `CLAUDE.md` templates, and the account context package ships it
  inside `context/local-kit/`. `kit.py list` reports the `design` rung once an
  agent has `docs/AGENT_DEVELOPMENT.md` or `docs/test_scenarios/`. <!-- nocheck -->
- **Agent Details page** — Guide 16 (`guides/16-agent-details.md`) says when to write the
  optional reserved `docs/AGENT_DETAILS.html` / `.md` and the authoring rules; cinna-core shows <!-- nocheck -->
  it as the agent's Details page, see [Agent Details](../catalog/agent_details.md). Like guide 13,
  `make sync-platform-knowledge` copies it raw into the cloud building prompts as
  `AGENT_DETAILS_GUIDE.md` (no placeholder allowed).
- **The three roles** — the assistant switches between *Orchestrator* (root
  folder; creates/lists/coordinates agents), *Builder* (inside one agent's
  folder; writes its scripts, prompts, config, manifest), and *Agent* (inside
  the same folder; acts as the agent by following its own workflow prompt). The
  kit tells the assistant to announce which hat it is wearing.
- **Cloud-mirroring layout** — A locally scaffolded agent has the exact same
  top-level folders a cloud agent workspace has: `docs/` (prompts,
  `CLI_COMMANDS.yaml`), `skills/` (one folder per skill, contract 1.1.0),
  `scripts/`, `knowledge/`, `files/`, `config/`,
  `credentials/` (local `.env`, never copied to the cloud, but a signed-in Cinna Desktop session
  may also write a `credentials/credentials.json` into it via
  [Desktop Credential Delivery](../desktop_credentials/desktop_credentials.md), read by
  `scripts/cinna_credentials.py` the same way a cloud agent reads its own `credentials.json`), and
  `app-data/{storage,cache,uploads}/`. Nothing about the layout is
  kit-specific — it is the same convention [agent_prompts](../../agents/agent_prompts/agent_prompts.md),
  [agent_bundles](../../agents/agent_bundles/agent_bundles.md) and
  [agent_skills](../../agents/agent_skills/agent_skills.md) already use.
  Locally, a skill's progressive disclosure is an `AGENTS.md` instruction the
  assistant follows, not machinery — nothing on the user's machine registers
  `skills/` with their coding assistant.
- **`cinna-agent.json`** — The manifest at an agent folder's root, and the one
  file every host agrees on. Identity first: a stable `id` (UUID v4, written
  once at scaffold and never rewritten, so a folder move or a slug rename does
  not detach the agent from its chats and publications), the
  `contract_version` it was built against, and `created_at`. Then the same
  definitional metadata a bundle revision carries: `name`, `slug`,
  `description`, `example_prompts`, `router_trigger_prompt`, paths to the three
  prompt documents, `status_refresh_command`, declared `credentials[]` (slot
  name + platform credential type + `.env` field names — never a secret value),
  `schedules[]`, `handovers[]`, a `features` block, a `runtime` block whose
  `credential` is always a *reference* and never a value, and a deprecated
  `cloud` block from before the ledger moved out. Validated against
  `docs/local_agent_kit/schema/cinna-agent.schema.json`.
- **One contract, minted here (1.5.0).** Cinna Desktop used to keep its own copy
  of the contract and minted versions in it — its 1.1.0 (`runtime.complexity`),
  1.2.0 (`runtime.engine`) and 1.3.0 (`handovers[].target_kind`) existed only
  there, and the cloud import silently dropped them on publish. 1.5.0 brings the
  three fields into this schema; from here a contract version is minted only in
  `docs/local_agent_kit/`, and the desktop re-bundles the rendered contract. The
  `CHANGELOG.md` 1.5.0 entry records the desktop-minted history.
  - `runtime.engine` is a **preference**: absent means the host's default engine;
    a named engine the host does not support runs on OpenCode, never a refusal.
    It is the one `runtime` field the cloud import carries (into the new agent's
    environment SDK). `runtime.model`, `runtime.complexity`, `runtime.credential`
    and `runtime.permissions` stay local.
  - `handovers[].target_kind` is registered to Cinna Desktop (its coordinator
    handback pair); other hosts preserve it and ignore it.
- **Plugins and MCP servers in the manifest (contract 1.17.0).** `marketplace_plugins[]` pins a whole plugin from a claude- or codex-format marketplace by entry id and archive digest, with a `disabled` block for the hooks, MCP servers and skills the user turned off; the host delivers the rest to the engine. `mcp_servers[]` lists the MCP servers the agent needs as requirements only (`name`, `ref` to a directory entry or null, `transport`, `url` or `command`/`args`, `auth` kind, `env` names), never values, so a shared agent arrives with its connectors marked as needing setup and each user fills them in on their own computer. `kit.py validate` refuses an `env` item that carries a `value`. Cloud import ignores both arrays.
- **Dashboards (contract 1.19.0; cloud hosting 1.21.0).** Live views an agent builds in a `dashboards/<name>/` folder (a `component.json` plus its files) are shown by Cinna Desktop for kit agents and, since contract 1.21.0, by cinna-core's [Agent Components](../user_dashboards/agent_components.md) for cloud agents: the kit defines the folder role, the `dashboards/1` protocol and the `cinna-dashboards` platform skill, and `artifacts_publish` is for frozen snapshots only. Core reserves the skill name and reports `has_dashboards` for skills that ship dashboard components.
- **Plugin repositories and MCP needs (contract 1.40.0).** A plugin's `.cinna-plugin/plugin.json` may list `repositories` (by role, a fixed `https` address or `null` for the user to choose, `read` or `write`) and `mcp` (names of servers the plugin already defines); core reads them at sync and shows them ([Plugin Marketplaces](../plugin_marketplaces/plugin_marketplaces.md#repositories-and-mcp-servers-a-plugin-needs)). A host that provides repositories writes the JSON file named by `CINNA_REPOS_FILE` before each turn (`{"schema": 1, "repositories": [{plugin, role, url, owner, name, access, path, cloned, status}]}`, `status` one of `ready`, `needs_choice`, `needs_sign_in`, `needs_reconnect`, `needs_access`, `unsupported_host`, `unknown`), and the agent reads it with the shipped helper `scripts/cinna_repos.py` (`require_repo(role, plugin=None)`, `list_repos()`, `uv run scripts/cinna_repos.py require <role>`; exit 0 ready, 1 not usable with a sentence for the user, 3 where `CINNA_REPOS_FILE` is not set so the plugin's own instructions apply). The helper is not a credential helper and is a separate file: `kit.py refresh` never touches an agent's `scripts/`, so a host creates it in an agent that lacks it. The manifest's `marketplace_plugins[].repositories` (`role -> https URL`) holds the repositories the user chose for roles whose manifest `url` is `null`; hosts write it, cloud import ignores it. Core does not clone. For cloud agents core writes `CINNA_REPOS_FILE` (`/run/cinna/repos.json`) before each turn (contract 1.41.0; see [Agent Environment Core](../../agents/agent_environment_core/agent_environment_core.md#github-for-gh-and-git)). Guide 15 teaches the agent to use it.
- **GitHub repositories (contract 1.26.0).** Guide 15 (`guides/15-github-repos.md`) tells an agent to work on a user's repository with plain `gh` and `git`: clones under `app-data/repos/<owner>__<repo>/`, never committed; `git -C` and `gh --repo` instead of `cd`; the repository's own docs and conventions before any change. On Cinna Desktop the app authenticates `gh` and `git` and the agent relays the app's access sentences instead of logging in; in the cloud the environment provides its own access where it has any. Core ships no server code or schema for it, and it adds no ladder rung.
- **Marketplace skill pins (contract 1.15.0).** `marketplace_skills[]` in `cinna-agent.json` pins a skill from a skills-format marketplace by plugin id and archive digest; it shares the one skill namespace (a clash with a catalog pin is invalid). See guide 08 and the [marketplace snapshots](../plugin_marketplaces/plugin_marketplaces_tech.md).
- **Google OAuth slots on a desktop host (contract 1.14.0).** The eight Google OAuth credential
  types can now fill a slot locally: Core keeps the refresh token and Desktop gets an access token
  (`credentials.access_token(id)` refreshes it). `cinna_credentials.py` (`HELPER_VERSION` 1.14.0)
  names the new `unavailable_reason` values `pending_authorization`, `reauthorization_required`
  and `token_unavailable`. See [Desktop Credential Delivery](../desktop_credentials/desktop_credentials.md).
- **One `api_token` shape in both runtimes (contract 1.23.0).** Core hands a script an `api_token`
  credential as `http_header_name` / `http_header_value`; the helper now derives the same pair from a
  `.env` slot (bearer when no type, else the template with `{TOKEN}`), keeps an attached pair as it
  is, and offers `api_token_headers(slot)`. A bearer slot declares `"fields": ["api_token"]`.
- **Issued API keys and `agent_api_session` (contract 1.7.0).** A person a producer's owner has
  issued an API key to can now use it from a local agent: Cinna Desktop delivers the key (it opts
  in; connections are still never delivered) and the helper `scripts/cinna_credentials.py`
  (`HELPER_VERSION` 1.7.0) gains `agent_api_session(slot, *, requests=False)`. The slot is the key's
  `service_uri`, `<producer-slug>-api` by default. The session is a small stdlib client (relative
  paths join the key's `base_url`; `get`/`post`/`put`/`patch`/`delete`/`request`,
  `get_json`/`post_json`) that re-reads the token on every request, so a rotation (the previous
  value works for 5 minutes) is picked up mid-turn, and that sends the bearer only to the exact
  origin of `base_url`, including on every redirect hop. `requests=True` returns an origin-pinned
  `requests.Session` when `requests` is installed. Identity is bound to the key, so no identity
  header is sent. A key that is not active arrives token-less with `unavailable_reason`
  (`key_revoked` | `key_expired` | `key_paused`) plus `key_status`, and the helper raises an error
  naming the human reason; `key_paused` recovers by itself. See
  [Agent REST API — Issued Keys](../../agents/agent_api/agent_api.md#issued-keys). Guide 13
  (design patterns) was rewritten in the same release: the old "no agent API locally" statement
  is gone.
- **Schema annotations `x-scope` / `x-import`.** Every property in both schemas
  says whether every host gives it one meaning (`portable`), only the host that
  wrote it (`host`), or one registered host (`host:<name>`), and what
  `cinna agent import` actually does with it (`imported`, `ignored`, or the
  mapping). A field a host ships before the contract registers it is preserved
  by every host and ignored by the import.
- **The conformance set** — `conformance/manifests/*.json`, each a manifest plus
  the field paths a validator must report (errors exactly, warnings present,
  warnings absent), with the format and matching rule in
  `conformance/README.md`. `kit.py` and the desktop validator both run the set
  in their tests, so the two hosts' validators cannot drift apart silently.
- **`publications.json`** — Where the agent has been published, one entry per
  Cinna instance (`platform_url`, `agent_id`, `workspace`, `imported_at`,
  `updated_at`, `contract_version`, `content_hash`), in a **sibling file at the
  agent root, never inside the manifest**. Two reasons, and the first is a hard
  one: every host hashes `cinna-agent.json`, so a `content_hash` of the exported
  tree stored *in* the manifest would be a value inside the file it is a hash of
  — writing it changes the bytes it describes, and the folder would read
  "unpublished changes" the instant a publish succeeded, forever. The second is
  that a mutable per-instance sync ledger was never identity, and a manifest's
  job is metadata that travels unchanged. The ledger is excluded from cloud
  import, so it never travels. The legacy `cloud` block migrates into it at the
  next manifest *write*, never at export.
- **`app-data/desktop.json` — desktop-owned, two frozen keys.** When Cinna
  Desktop manages a workshop it writes this file into each agent folder. The
  contract freezes exactly two keys of it — `api_base_url` (the desktop's
  loopback API, re-written on every start because the port is random) and
  `agent_token` (a bearer token scoped to that one agent, absent or empty when
  the agent's Connected toggle is off) — plus an optional `chat_path` that
  defaults to `/chat`. Everything else in the file is the desktop's to shape.
  A tool reads those keys and no others; it never writes the file, never commits
  it, and never prints its contents — the URL included, since an error message
  that echoes the object it read is the cheapest way to leak the token beside
  it. Either frozen key missing or empty, or the file absent, means "not
  connected".
- **`kit.py`** — The stdlib-only helper the assistant runs through `uv run` (setup installs `uv` when missing; it provisions Python 3.10+ so the macOS system Python is never a blocker; inside Cinna Desktop the app provides `uv` itself — desktop release carrying contract 1.18.0)
  (`uv run .cinna-kit/tools/kit.py <command>`, no install step): `new` scaffolds
  an agent from the template, `validate` checks it is coherent and (with
  `--cloud-ready`) import-ready, `list` tables every local agent with its ladder
  rungs and whether the desktop has it connected, `refresh` compares and updates
  the kit itself, `export` produces the exact tree a cloud import pushes (and
  with `--hash`, that tree's `content_hash`), and `chat` sends one prompt to an
  agent running under Cinna Desktop and prints its answer. The tool reads the
  folder model from `layout.json` rather than knowing it: which directories the
  workshop has, which paths inside an agent are the manifest / the ledger / the
  prompt files / the command catalog / the status file, which files never
  travel, which are secret, and which the desktop owns.
- **`Cloud/<name>/` — one workspace per account (contract 1.31.0).** A cinna-cli
  account workspace belongs to one account, and two people on one instance are two
  accounts. The folder is the one Cinna Desktop named, else
  `Cloud/<host>~<user id>/` after matching `account.id` (from
  `cinna account status --json`) against every existing workspace; never a second
  account in an existing folder. Each folder has its own `.cinna/account.json` and
  `agents/`. `kit.py list` enumerates all of them,
  and still reads the older flat layout (`Cloud/.cinna/account.json`) where it
  exists — a workshop that silently stopped being listed would look like data
  loss to the person whose workshop it is.
- **Publishing a skill** — Guide 08 (`guides/08-knowledge-and-local-skills.md`)
  covers both ends of a skill's life: *Designing around skills* (an agent with
  several distinct internal workflows gets one skill folder per workflow by
  default, and a prompt that only routes between them; the tiebreak for a
  workflow that argues otherwise is separate trigger + separate output + reusable
  by another agent) and *Publishing a skill* to the platform's skills catalog
  with `cinna skills publish <slug> <name>`, or from the agent page's **Addons**
  tab. `templates/agent/AGENTS.md` carries the rule in one line. Three facts the
  guide exists to state, because each is quiet and each bites: **publishing reads
  the cloud agent's workspace, never this folder** — so the agent must already be
  in the cloud (`guides/11-go-cloud.md`) *and* the local edit must have travelled
  there, since a stale local copy publishes the older cloud content as an
  immutable revision that can only be appended beside; **a package is private by
  default**, so the bare command succeeds, prints a catalog URL and shares the
  skill with nobody; and **the secret gate is filename-only** — nothing reads
  inside the files, so a token pasted into `SKILL.md` publishes cleanly.
  Guidance only: no folder role, manifest field or validation rule moved, which
  is why this sits under contract **1.1.0** rather than bumping it, and why the
  capability ladder's `knowledge` rung only widened its *trigger* (it now fires
  on "a finished skill worth publishing to the catalog") rather than gaining a
  rung of its own. See [agent_addons](../../agents/agent_addons/agent_addons.md).
- **Go-cloud** — The migration playbook (`guides/11-go-cloud.md`). From here on
  an account is required: `cinna login <host> --dir Cloud/<host>` turns that
  folder into a real
  [Account CLI Workspace](../cinna_cli_integration/account_cli_workspace.md),
  then `cinna agent import ../../Local/<slug>` (cinna-cli, separate repo) creates the
  agent, writes its prompts/metadata, syncs and pushes its workspace, drafts its
  credentials, creates its schedules, and stamps the manifest's `cloud` block. A
  manual fallback using only long-standing CLI verbs covers an older `cinna-cli`
  that lacks `agent import`.
- **Instance toggle** — `ServerConfig.local_agent_kit_enabled` (default on).
  Turning it off makes every path under both `/agent-start` and `/api/agent-start` return
  **404** (not 403) on that instance, everywhere.

## User Flows

### Assistant — first contact, no account

1. User pastes `read https://<instance>/agent-start and help me start making my
   agents` into their coding assistant.
2. Assistant fetches `GET /agent-start` (markdown, since it isn't a browser) and reads
   `START.md`: who it is now, one-time setup (choose a root folder, default
   `~/Documents/CinnaAgents`; create `Local/` and `Cloud/`; download the kit
   tarball into `.cinna-kit/`; install `AGENTS.md` / `CLAUDE.md` / `.gitignore`
   at the root without ever overwriting an existing one), the three roles, the
   non-negotiables (never print a secret, keep the layout cloud-compatible, run
   the ladder check after every change), and where to go when the user wants the
   cloud.
3. Assistant reads `.cinna-kit/README.md` — the document index and the
   capability ladder — then follows `guides/01-first-agent.md`: interview the
   user, scaffold with `kit.py new <slug>`, build one capability at a time,
   test as the agent, validate.
4. No login, signup, or platform API call happens anywhere in this flow — the
   assistant is only ever reading static files and running a local Python
   script.

### Visitor — plain browser

1. Someone opens `https://<instance>/agent-start` directly in a browser.
2. Content negotiation serves a self-contained HTML landing page instead of raw
   markdown: headline, the copy-able starter prompt, a link to the raw markdown
   (`?format=md`), and the same instructions rendered in a `<pre>` block so
   nothing is lost to a browser-only reader.
3. If the instance disabled the kit, the proxy either 404s (if a `/agent-start` block
   exists) or falls through to the SPA shell — either way there is nothing to
   read and no login link points here (see below).

### Logged-in user — discovering the kit inside the app

1. **Getting Started** — a "Build agents locally with your coding assistant"
   article (`local-first`) sits in the Getting Started Modal, after "How to
   Build An Agent": the three-step flow (paste prompt → build in `Local/` → say
   "move it to the cloud"), the same copy-able prompt block, the resulting
   folder diagram, and a note that no account is needed until the cloud step.
   Cross-links to "How to Build An Agent" (the in-app equivalent) and
   "Conversation vs Building".
2. **Rotating Hints** — one hint ("Already use Claude Code or Codex? …") is
   appended to the shuffled hint pool and opens the same article.
3. **Settings → Security → Local Development card** — a collapsed line under
   the existing cloud-workspace Setup section: "Starting from scratch on a new
   machine? Paste into your coding assistant", expanding to the same copy
   button. Placed here because the Setup command above it bootstraps a *cloud*
   workspace and needs the account the visitor might not have yet.
4. **Login page** — a small muted link under the form, "Building agents locally
   with Claude Code or Codex? Start here", pointing at `/agent-start?format=html` in a
   new tab.

Every one of these four surfaces is conditional on the instance actually
publishing the kit — see **Business Rules** below.

### Admin — instance control

1. Superuser opens **Admin → Server Configuration → Interface** and finds the
   **"Public local-agent starter (`/agent-start`)"** card next to the Disclaimer card.
2. The card shows the instance's `/agent-start` URL (with a copy button) and a
   switch. Flipping it off immediately makes the whole surface 404, on both
   `/agent-start` and `/api/agent-start`, for every caller — including the four in-app
   surfaces above, which stop showing themselves within one query's staleness
   window (an infinite `staleTime` probe, invalidated on the same save that
   flips the switch).
3. No content is configurable per instance beyond this one switch — the kit's
   text is fixed platform content, rendered with this instance's own URLs.

### Going to the cloud

1. From inside `Local/<slug>`, the user tells the assistant to move the agent
   to the cloud (or the assistant recognizes the need itself — 24/7 runs,
   channels, sharing, a webapp).
2. The assistant follows `guides/11-go-cloud.md`: checks `uv`, `cinna-cli`
   (installs/upgrades if needed), an account (signs the user up if needed —
   email confirmation and the `agent-developer` role may gate agent creation),
   runs `cinna login <host> --dir Cloud/<host>` (device-flow browser approval),
   and runs `kit.py validate Local/<slug>` with the go-cloud gate
   (`--cloud-ready`)
   — a real description, at least one example prompt, a non-empty workflow
   prompt, no tracked secrets.
3. `cd Cloud/<host> && cinna agent import ../../Local/<slug>` (cinna-cli,
   separate repo) creates the agent, writes its prompts and metadata, syncs and pushes
   its workspace (honouring the kit's exclude list — `credentials/` is never
   copied), creates credential drafts and schedules, sets the status refresh
   command, and stamps the local publication record. (cinna-cli still writes
   the deprecated manifest `cloud` block today; moving it to `publications.json`
   is a cinna-cli follow-up in that repo, not a change this platform makes.) It
   prints one setup
   URL per credential so the user fills secrets in the browser — the CLI never
   sees them.
4. The user verifies (the post-import cloud test is mandatory; the local conversation test is optional, only the static prompt review and `kit.py validate` are required locally) with `cinna chat --agent <slug> "<first example prompt>"`
   and decides, out loud with the assistant, which copy — local or cloud — is
   now authoritative. See
   [Account CLI Workspace](../cinna_cli_integration/account_cli_workspace.md)
   for everything that happens on the platform side of this step.

## Business Rules

- **Unauthenticated, read-only, static.** The whole `/agent-start` surface serves
  only rendered snapshot content, identical for every caller. No user, agent,
  credential, or session data is ever read or returned; the only database read
  on the entire surface is the instance's `local_agent_kit_enabled` flag.
- **Opt-out, not opt-in.** `local_agent_kit_enabled` defaults to `true` at both
  the model and the migration's server default, so every existing and new
  instance publishes the kit until an admin turns it off.
- **Disabled means 404, never 403.** An instance that opted out must not
  confirm the feature exists here at all — every path on both mounts 404s.
- **Every in-app pointer is conditional on the public probe, not on a
  privileged read.** `GET /admin/server-config` (which carries the real flag)
  is superuser-only, and the login page has no session at all, so all four
  human-facing surfaces (Getting Started article, Rotating Hints entry, Local
  Development card hint, login-page link) gate on a plain unauthenticated fetch
  of the kit's own `/api/agent-start/version` endpoint instead — the same request an
  assistant makes, cached for the session (infinite `staleTime`, silent on
  failure). A hint pointing at a URL that 404s is worse than no hint.
- **`credentials/` never travels — the whole directory, and this is a
  deliberate divergence from the desktop's finer list.** Cinna Desktop's
  authored exclude list is per-file inside `credentials/`, which would let the
  directory's `README.md` and `.env.example` ride to the cloud. Ours does not,
  and the reason is measurable rather than cautious: on the platform side
  `AgentEnvService.update_credentials`
  (`backend/app/env-templates/app_core_base/core/server/agent_env_service.py`)
  **overwrites `credentials/README.md` on every credential sync**, and
  `PromptGenerator._load_credentials_readme`
  (`.../core/server/prompt_generator.py`) reads that file straight into the
  agent's system prompt — so a travelling kit README would inject
  local-machine `.env` instructions (`cp credentials/.env.example
  credentials/.env`) into a *cloud* agent's prompt until the first credential
  sync silently replaced it. `credentials/` is in `BUNDLE_EXCLUDED_TOPLEVEL`
  (`backend/app/services/environments/workspace_classification.py`) as well, so
  the two files would not have reached a published bundle anyway. Every other
  refinement in the desktop's list was adopted. Beyond the list, neither
  `kit.py export` nor `cinna agent import` copies any `.env` file — secrets
  stay on the user's machine; only setup URLs cross the wire.
- **A rule two hosts must both apply lives in `layout.json` as data, not in
  each host's code.** Folder names, the exclude list and its matching
  semantics, the dotless-to-dotted scaffold renames, the dotenv secret rule,
  the desktop-owned file — all declared once and read by both. A rule
  re-implemented from prose on each side diverges, and the divergence is
  invisible until it isn't: the two hosts hash the file set the exclude list
  selects, so a single file's difference makes the hashes disagree forever
  while every individual step still looks like it worked.
- **When a rule cannot be evaluated, the safe direction is a property of the
  consequence — not a house style.** A `layout.json` this build cannot read
  fails one way for secrets and the opposite way for hashes, on purpose. An
  unevaluable *secret* rule withholds the **file**, because a leaked credential
  is unrecoverable. An unevaluable *exclude list* withholds the
  **`content_hash`** — the export still runs on the built-in fallback and says
  so — because a plausible wrong drift number is untraceable where a missing
  one is merely visible. A `desktop_owned` block that is present and
  unreadable makes `kit.py chat` refuse outright rather than guess which file
  holds the bearer token. A host that copies one of these directions instead of
  deriving it will get the next case backwards.
- **Both contract representations degrade together; the kit surface does not
  degrade with them.** A snapshot missing `kit.json`, `layout.json` or
  `CONTRACT_VERSION`, or whose three `contract_version` declarations disagree,
  makes `/agent-start/contract.tar.gz` and `/agent-start/contract/version` both
  **503**. `START.md`, `/version`, `kit.tar.gz` and `/kit/{path}` keep serving:
  the anonymous kit surface is designed to work for a stranger whatever state
  the contract is in. Two representations of one thing reporting different
  health is the asymmetry the guard exists to remove — an endpoint a host
  *polls*, publishing an unvalidated number a compatibility gate keys on, is
  worse than one that refuses, because a false compatibility fails silently
  where a refusal at least stops. A thin `schema/` or `templates/` is a
  *content* problem and stays a 200; it must not be dressed up as an identity
  failure.
- **`kit.py chat` never falls back to role-play.** Every failure — desktop not
  connected, connection refused, 401, any non-2xx — exits non-zero with one
  line and prints nothing that could be mistaken for the agent's answer. A
  tester who cannot tell whether they were talking to the agent or to an
  assistant imitating it has learned nothing, which is the entire reason the
  verb exists.
- **Scripts are written to be readable by Cinna Desktop's Run Script form.**
  Guide 03 (`guides/03-scripts-and-data.md`) asks every workspace script to open
  with a module docstring carrying a `Usage:` line and to define one argparse
  parser (at module level or in `build_parser()`), with `help=` on every
  argument and the option names, choices and defaults written as literals (a
  click or typer single command is also readable). Cinna Desktop reads the
  script's source — it never runs it — and builds one form field per option.
  A script that does not follow the rule still runs; the user just types its
  arguments by hand. This is authoring guidance, not a contract change: the
  contract stays at 1.16.0 and the `CHANGELOG.md` entry is unversioned.
- **Anti-over-engineering is an explicit rule, not a suggestion.** The kit's own
  text tells the assistant never to add a capability-ladder rung whose trigger
  has not fired, and `kit.py validate` only ever advises (warnings) until the
  go-cloud gate (`--cloud-ready`) promotes readiness gaps to hard errors.
- **No account, no platform write, until the go-cloud step.** Everything before
  `guides/11-go-cloud.md` — scaffolding, building, testing, ladder growth — runs
  entirely on the user's machine with a stdlib-only Python tool. The first
  platform-authenticated action of the whole flow is `cinna login`.
- **The kit's own content is the shipped product, not repo documentation.**
  `docs/local_agent_kit/` is authored like code: it is synced into the backend
  image's knowledge template (see [tech](local_agent_kit_tech.md#kit-content-sync))
  and served byte-for-byte (after placeholder rendering); the platform's own
  documentation reference checker deliberately does not resolve its internal
  paths, since they describe the *user's* machine (`~/Documents/CinnaAgents`,
  `Local/`, `Cloud/`, `.cinna-kit/`), not this repository's tree.

## Integration Points

- **[Account CLI Workspace](../cinna_cli_integration/account_cli_workspace.md)** —
  `Cloud/<host>/` *is* an account workspace once `cinna login --dir Cloud/<host>`
  runs — one per Cinna instance, since an account on two instances is two
  accounts;
  `cinna agent import` reuses the same account-CLI create/sync/credential-draft/
  schedule/status verbs documented there. The account workspace's context
  package also carries a rendered copy of the kit under `context/local-kit/`, so
  a cloud orchestrator agent knows the local conventions when a user asks it to
  import one.
- **[Agent Prompts](../../agents/agent_prompts/agent_prompts.md)** — a locally
  scaffolded agent's `docs/WORKFLOW_PROMPT.md`, `ENTRYPOINT_PROMPT.md`, and <!-- nocheck -->
  `REFINER_PROMPT.md` are the *same three files* the cloud reconciles into
  `Agent.workflow_prompt` etc. once imported.
- **[Agent Bundles](../../agents/agent_bundles/agent_bundles.md)** —
  `cinna-agent.json`'s `credentials[]` / `schedules[]` / `prompts` blocks mirror
  the definitional metadata a bundle revision carries, so a local agent has
  exactly the shape a publish would snapshot.
- **[Agent Addons](../../agents/agent_addons/agent_addons.md)** — guide 08 and
  `templates/agent/AGENTS.md` carry the "designing around skills" and "publishing
  a skill" guidance in the local vocabulary; the same two subsections were added
  to the cloud building prompt, so a builder gets the same advice whether it runs
  in a container or on a laptop. `cinna skills list|publish` are the CLI verbs
  the guide hands over.
- **[Getting Started](../getting_started/getting_started.md)** — new article
  (`local-first`) and a Rotating Hints entry, both gated on the public probe.
- **[Server Configuration](../server_configuration/disclaimer.md)** — the
  instance toggle lives on the same Interface tab, next to the Disclaimer card,
  and shares its `ServerConfig` singleton row and `["serverConfig"]` query key.
- **[Cinna CLI Integration](../cinna_cli_integration/cinna_cli_integration.md)** —
  the go-cloud playbook's preconditions cover installing/upgrading `cinna-cli`
  itself (`CINNA_CLI_INSTALL_SPEC`, `MINIMUM_CLI_VERSION`).
- **[Nginx Setup](../../infrastructure/nginx_setup.md)** — `/agent-start` is an
  origin-root backend path in the unified production proxy config (like the `.well-known/*` routes); the
  `/api/agent-start` alias is the fallback that already works through the universal
  `/api/` block on every deployment.
- **The `platform-knowledge-env` snapshot** — `docs/local_agent_kit/` is the
  authoring source; `make sync-platform-knowledge`
  (`.cinna-core-kit/scripts/sync_platform_knowledge.py`) `rmtree`s and rewrites
  the template's `knowledge/local-kit/` tree from it, alongside the `docs/agents/`,
  `docs/application/` and `docs/README.md` snapshots and the `openapi.json`-derived
  `knowledge/platform/api_reference/`. **Editing the snapshot directly is erased
  by the next sync.**

  > **Known gap.** Nothing verifies the two trees agree — no test, and this
  > repository has no CI. Worse, `backend/tests/unit/test_local_kit_tool.py`
  > resolves its kit directory to `docs/local_agent_kit/` **first**, with the
  > snapshot only as a fallback, so a drifted snapshot passes every test while
  > `/agent-start` serves stale bytes to every user. Keeping them in step depends
  > on somebody remembering to run the sync.

- **Cinna Desktop (separate repo, external consumer)** — the contract's second
  host. It pulls `/agent-start/contract.tar.gz`, detects a contract tree by
  `kit.json` + `layout.json` at the root, pins `contract_version` through the
  same major-version gate, scaffolds from the same `templates/agent/`, and owns
  `app-data/desktop.json` in each agent folder. `kit.py chat` calls its
  loopback API. Nothing in this repository imports from it, and **no *contract*
  endpoint is desktop-specific**: the contract endpoints inherit the anonymous
  `/agent-start` surface's behaviour unchanged. One platform endpoint outside the
  contract does exist for the desktop —
  [`POST /api/v1/cli/account/desktop-token`](../cinna_cli_integration/account_cli_workspace.md#7g-exchanging-the-account-token-for-a-desktop-session),
  which trades a `Cloud/<host>/.cinna/account.json` account token for a desktop
  session so the desktop can link a workshop it finds already logged in. It is
  authenticated by the account CLI token, not by the anonymous kit surface, and
  no kit or contract member depends on it.
- **cinna-cli (separate repo)** — `cinna agent import` and the go-cloud manual
  fallback are implemented in the `cinna-cli` repository
  (`src/cinna/local_import.py`), not in this backend. This platform's only
  server-side involvement in the go-cloud step is the pre-existing account-CLI
  endpoints the import command calls.

---

*Last updated: 2026-10-07*
