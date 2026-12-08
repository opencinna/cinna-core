# 11 — Going cloud

## Read this when

The user asks to move an agent to {{INSTANCE_NAME}} ({{PLATFORM_URL}}), or the agent
needs something a laptop cannot give: 24/7 unattended runs, email or chat channels,
sharing with other people, a webapp, or an always-on API.

Everything before this point needed no account. From here on it does.

Work through the preconditions in order. Each one has a check and a recovery. Do not
skip ahead: a failure in step 8 usually means a precondition was assumed.

## Preconditions

### 1. `uv`

```bash
uv --version
```

Missing? Install it from `https://docs.astral.sh/uv/` (the site's one-line
installer). Do not install it silently — ask the user first.

### 2. cinna-cli, at least `{{MIN_CLI_VERSION}}`

```bash
cinna --version
```

Install or upgrade:

```bash
uv tool install {{CLI_INSTALL_SPEC}}
uv tool upgrade cinna-cli
```

If the version is below `{{MIN_CLI_VERSION}}`, upgrade before continuing. Some verbs
below may not exist in an older build — step 11 is the fallback that uses only
long-standing verbs.

### 3. Mutagen

The CLI uses Mutagen for live file sync. If it is not installed, `cinna` offers to
install it on first use — let it, or install it yourself from the Mutagen site.

### 4. An account on {{PLATFORM_URL}}

Sign up at {{SIGNUP_URL}}; sign in at {{LOGIN_URL}}. Two things commonly block a
brand-new account:

| Symptom | Meaning | Fix |
|---------|---------|-----|
| Agent creation refused, email not confirmed | The instance gates building until the address is confirmed | Open the confirmation link in the signup email |
| `403` on create / schedule / status commands | The account lacks the builder role | An admin grants the `agent-developer` role |
| `404` on an agent you believe exists | Not yours, or wrong workspace | `cinna account agents --all` |

`404` rather than `403` is deliberate on this platform: it does not confirm that
something exists to someone who may not see it.

### 5. Find or create this account's workspace under `Cloud/`

`Cloud/` holds **one account workspace per account**, each in its own folder. An account
is one user on one platform instance: two people signed in to the same instance are two
accounts, and so is one person on two instances. Each has its own token and its own
agents, so they never share a folder.

**Never log a second account into an existing folder.** A workspace belongs to the
account whose token it holds. Read that owner from inside the folder:

```bash
cinna account status --json
```

`account.id` is the owning account's user id. It is there even when the token has
expired or the platform is unreachable. Other keys in `account` may be absent. Do not
depend on them.

Pick the folder in this order:

1. **The folder Cinna Desktop named.** When the user is signed in to Cinna Desktop, the
   desktop has already created this account's workspace. Use it as it is. Do not run
   `cinna login` for it, and do not rename it. With several accounts several such folders
   exist: use the one Cinna Desktop gave you for this session (the desktop passes the
   account workspace folder to its build sessions). Outside such a session, use step 2
   and match by `account.id`.
2. **Otherwise sign in to a temporary folder, then match by id.** You do not know the
   user's id until they sign in, so do not guess a folder from its name:

```bash
cd ~/Documents/CinnaAgents
cinna login {{PLATFORM_URL}} --dir Cloud/<host>~new
(cd Cloud/<host>~new && cinna account status --json)   # note account.id
```

   Compare that `account.id` with the `account.id` of every existing workspace: run
   `cinna account status --json` inside each folder under `Cloud/` that holds
   `.cinna/account.json`, and inside `Cloud/` itself if it holds one. A match can be a
   flat `Cloud/`, a `Cloud/<host>/`, a desktop-named folder or `Cloud/<host>~<id>/`.
   - **Match:** delete `Cloud/<host>~new` and use the matching folder.
   - **No match:** rename it, once, while no agent is synced into it yet:

```bash
mv Cloud/<host>~new Cloud/<host>~<account.id>
```

   (No match means `Cloud/<host>~<account.id>` cannot exist, so `mv` renames instead of
   nesting.)

   **If `Cloud/<host>~new` already exists before you sign in** (a leftover from an
   aborted run), do not log in to it: read its `account.id` first. Remove it only when
   that id is the user's, or the user agrees; otherwise use another temporary name.

The CLI prints a code and opens the browser. The user clicks **Authorize** while signed
in as the account the workspace is for. Check `cinna login --help` first if your CLI
names the target directory differently.

**Run `cinna login` from the workshop root, and always name `--dir`.** `cinna login`
first looks for an account workspace at or above the current folder. Run from inside a
`Cloud/` that already holds an older flat workspace, it finds that one, refreshes its
token in place and ignores `--dir` with a warning. From the root there is nothing above
to find, so the folder you named is the folder you get. To refresh an expired token in
an existing workspace, first check that its `account.id` is the account signing in.

Afterwards the folder is a full account workspace: `.cinna/account.json` (it holds the
account token, and the CLI writes it `0600`), its own `CLAUDE.md`, an `agents/`
directory, and a `context/` folder with the platform's own documentation, including a
copy of this kit under `context/local-kit/`. **Inside that workspace, its `CLAUDE.md`
wins.** The rest of this guide calls it `Cloud/<workspace>/`.

Check it landed:

```bash
uv run .cinna-kit/tools/kit.py list
```

It prints a block for the new folder saying no agents are synced yet. Older workshops
still work and are still listed: a workspace directly in `Cloud/` (the flat layout), or
one named after the host alone (`Cloud/<host>/`). Leave them where they are. If Cinna
Desktop moves one to its owner's folder, that is the desktop's job, not yours.

### 6. Choose the target workspace (optional)

```bash
cinna account user-workspace list
cinna account user-workspace --activate=<id>
```

Only relevant if the user keeps several workspaces. Skip it otherwise.

### 7. The agent must validate

```bash
uv run .cinna-kit/tools/kit.py validate Local/<slug>
```

Blocking: a real `description`, at least one `example_prompt`, a non-empty workflow
prompt with no leftover template tokens, a manifest that matches the schema, and no
tracked secrets. Fix every error. Do not import a red agent — the import creates
platform objects and you will be cleaning up rather than iterating.

Run the secret sweep from `10-testing-locally.md` too.

## The import

### 8. Import

Every command from here runs inside the workspace from step 5, `Cloud/<workspace>/`,
so the workshop is two levels up — mind the `../../`.

```bash
cd Cloud/<workspace>
cinna agent import ../../Local/<slug>
```

It prints each step and is idempotent — rerun it with `--update` after a failure
rather than starting over. `--dry-run` prints the plan without writing anything;
prefer it the first time.

What it does: creates the agent, writes the prompts and metadata, syncs the
workspace, copies the tree, pushes it, creates credential drafts, creates schedules,
sets the status refresh command, and stamps a `cloud` block into `cinna-agent.json`.

**Of the manifest's `runtime` block, only `engine` travels.** It is a *preference*:
when the import creates the agent, `claude` picks a Claude Code environment and any
other value — or none — picks OpenCode, the same fallback every host applies to an
engine it does not support. It never changes the engine of an agent that already
exists, so `--update` leaves it alone. `runtime.model`, `runtime.complexity`,
`runtime.credential` and `runtime.permissions` stay local: the cloud agent runs on
the model and AI credential its environment selects, and you set those on the
agent's page (guide 13, §10). The schema's `x-import` annotation on each field says
which is which.

Two facts about that last pair, because this is where the CLI and this kit have
drifted apart:

- **The CLI applies its own exclude list, not the contract's.** It looks for
  `cloud_import.exclude` in `.cinna-kit/kit.json`; that key no longer exists, so it
  falls back to its built-in defaults and says so — watch for `Exclusions: built-in
  default list` in its output. The contract's list lives in `layout.json` as
  `cloud_import_excludes` and withholds more. See the comparison at the end of this
  guide before you trust either.
- **The `cloud` block is that CLI's record, and the schema deprecates it.** This kit's
  publication ledger is `publications.json` beside the manifest, which `kit.py` reads
  first and the `cloud` block only as a fallback. Do not delete what the CLI wrote: a
  later `cinna agent import --update` resolves the existing agent by the `agent_id` in
  that block, and clearing it makes the next import create a second agent.

**`credentials/` is never copied.** The CLI prints one setup URL per credential.
Give those links to the user and let them enter the secrets in the browser. Do not
offer to paste values for them; do not read `.env` to "help".

If the CLI does not have `agent import`, go to step 11.

### 9. Verify

```bash
cinna chat --agent <slug> "<the agent's first example prompt>"
```

A real answer means prompts, workspace and credentials all landed. An answer that
complains about a missing credential means step 8's setup URLs are still unopened.

From here the **cloud copy is the live one**:

```bash
cd agents/<slug>
cinna dev            # live sync while you iterate
```

Decide with the user, out loud, which copy is authoritative from now on. Normally
the cloud one is, and `Local/<slug>` becomes an archive. If they want to keep
experimenting locally, they must re-import with `--update` afterwards — and know
that anything changed in the cloud in the meantime is overwritten.

### 10. Optional: publish as a bundle

If the agent should be installable by other people, read
`context/platform/agents/agent_bundles/agent_bundles.md` inside `Cloud/<workspace>/`. Do not
publish anything without the user explicitly asking.

## 11. Manual fallback (no `agent import`)

Every step below uses long-standing verbs. Run them from inside `Cloud/<workspace>/`, the
workspace created in step 5 — which puts the workshop two levels up.

```bash
# 1. Create the agent (name and description from cinna-agent.json)
cinna agent create <slug> --description "<description>"

# 2. Sync it down as a standard per-agent workspace
cinna agent sync <slug>
```

```bash
# 3. Write the prompts and metadata in ONE bulk write.
#    Build <slug>-prompts.json at the workspace root (not under agents/, which
#    is the synced agent tree) from cinna-agent.json + the docs/*.md files:
#    description, workflow_prompt, entrypoint_prompt, refiner_prompt,
#    router_trigger_prompt, example_prompts.
cinna api PUT agents/<agent_id> --data @<slug>-prompts.json
cinna agent show <slug> --prompts        # verify what landed
```

If this CLI has `cinna agent prompts`, use it instead of the raw call:
`cinna agent prompts pull <slug>`, copy the manifest's values into the files under
`prompts/<slug>/`, then `cinna agent prompts push <slug>`. It sends each field from
its own file, so no JSON is built in the shell.

```bash
# 4. Copy the tree, applying the contract's exclude list — layout.json's
#    `cloud_import_excludes` plus its `secret_files` rules.
#    The manifest is copied UNCHANGED: export never rewrites it, so nothing
#    here clears a `cloud` block. Recording the publication is the last step,
#    after step 9, and it is yours to do.
uv run ../../.cinna-kit/tools/kit.py export ../../Local/<slug> --to agents/<slug>/workspace

# 5. Push it
cinna sync push
```

```bash
# 6. One credential draft per manifest slot. NO VALUES on the command line.
cinna account credentials create --name "<slot name>" --type <platform type>
cinna account credentials share-with-agent <cred_id> --agent <slug>
#    Then send the user to the platform UI to fill each one in.
```

```bash
# 7. One call per schedule in the manifest
cinna agent schedule create <slug> \
  --name "<name>" --cron "<cron_string>" --tz "<timezone>" \
  --prompt "<prompt>"
# script_trigger instead:
cinna agent schedule create <slug> \
  --name "<name>" --cron "<cron_string>" --tz "<timezone>" \
  --type script_trigger --command "<command>"
```

```bash
# 8. Status refresh command
cinna agent status set-command <slug> "/run:status"

# 9. Verify, as in step 9 above
cinna chat --agent <slug> "<first example prompt>"
```

Finally, record the publication. `cinna agent import` does this for you; on this
route it is yours, and it goes in **two** places because two different readers need
it.

**1. `publications.json`, beside `cinna-agent.json`** — this kit's ledger, and what
`kit.py list`, `kit.py validate` and the `go_cloud` rung read. Create it if it does
not exist; one entry per instance, matched later by `platform_url`.
`platform_url` is the only key, so two accounts on one instance publishing the same
local agent would share one entry (`kit.py` keeps the first and skips a later one with
the same `platform_url`). That is not supported; use one account per instance here:

```json
{
  "publications": [
    {
      "platform_url": "{{PLATFORM_URL}}",
      "agent_id": "<agent_id>",
      "workspace": "Cloud/<workspace>",
      "imported_at": "<ISO-8601 UTC timestamp>"
    }
  ]
}
```

`schema/publications.schema.json` carries the full shape, including the optional
`content_hash` a publishing tool writes to tell whether the instance is behind. The
file never travels to the cloud.

**2. The manifest's `cloud` block** (`platform_url`, `agent_id`, `imported_at`) — the
schema marks it deprecated and `kit.py` reads it only as a fallback, but it is still
what `cinna agent import --update` resolves the existing agent by. Write it too, and
keep it, until the CLI reads the ledger.

## What syncs once the agent is in the cloud

A cloud agent's workspace syncs with `cinna dev` in three classes:

- **Auto.** Everything else: prompts, scripts, skills, knowledge, the webapp and
  `files/`. It syncs live in both directions.
- **On request.** `app-data/`, `logs/`, `databases/` and `uploads/`. They never
  sync live. You list and fetch them by command.
- **Never.** `credentials/`, `node_modules/`, `.venv/`, caches, `.DS_Store` and
  version control folders such as `.git/`. They are not cloned, synced or fetched,
  and no setting changes that.

Without any setting, these defaults apply. To change them, add a `sync` section to
`cinna-agent.json` at the agent root:

```json
"sync": {
  "auto": ["app-data/memory/"],
  "on_request": ["files/archive/"]
}
```

Paths are relative to the workspace, with no leading `/`, no `./`, `..` or `//` and
no globs, and each is in one list only. A
trailing `/` marks a folder. The most specific path wins. A missing or invalid
section means the defaults, plus a warning from `kit.py validate`. A local agent
ignores the section until it is published.

Commands (they need a cinna-cli newer than 0.8.1; if `cinna sync ls` is missing,
use `cinna exec`):

```bash
cinna sync ls <path>                 # remote files, sizes and dates; downloads nothing
cinna sync get <path> --since 7d     # a one-time copy in fetched/, beside workspace/
cinna sync put <file> <path>         # upload test data to an on-request path
cinna sync scope                     # show the effective scope
cinna sync scope --auto <path>       # edit the `sync` section
```

Narrow first: `ls`, then `get` only what you need. Or analyse in place with
`cinna exec`, and nothing is downloaded. `fetched/` is not synced, so do not edit
a copy there expecting the cloud to change.

## The two routes do not exclude the same paths

`kit.py export` applies the contract's list: `cloud_import_excludes` in `layout.json`,
plus the `secret_files` rules that catch every dotenv shape (`.env`, `.env.<suffix>`,
`<name>.env`) rather than an enumerated few.

`cinna agent import` applies its own built-in list, because the `cloud_import.exclude`
key it looks for in `kit.json` no longer exists: `credentials/`, `.venv/`, `.claude/`,
`AGENTS.md`, `CLAUDE.md`, `app-data/`, `temp/`, `__pycache__/`, `*.pyc`, `.git/`,
`.DS_Store` — with `credentials/` and `app-data/` enforced whatever a kit says.

The contract's list covers everything in that list and more: `artifacts/` (what the
agent built to publish; the published copy is already in Cinna), `README.md`, a
`Makefile` left by an older kit,
`publications.json`, `.gitignore`, `.cursor/`, `.vscode/`, `.idea/`, `venv/`,
`node_modules/`, the `.mypy_cache/` and `.ruff_cache/` tool caches, `Thumbs.db`, any
`credentials.json` at any depth, and private key material (`*.pem`, `*.key`, `*.p12`).
So the CLI route pushes more of your folder than an export would. It is not careless
about secrets — it refuses the whole import if the copy plan reaches anything under
`credentials/` or `app-data/`, or a file named exactly `.env`. What it does not know
is the **suffixed** dotenv shapes: a `.env.local`, `.env.prod` or `staging.env` sitting
outside `credentials/` passes both its exclude list and that check. Those are precisely
what `layout.json`'s `secret_files` rules exist to catch, and `kit.py export` applies
them. If you took the CLI route, sweep for those yourself before pushing.

## If something fails halfway

Every step is idempotent by name or id: the agent by slug, credentials by name,
schedules by name. Rerun with `--update`. Do not create a second agent to "start
clean" — you will end up with two, and the platform resolves by id, not by name.

## Done when

- `cinna account agents` lists the agent.
- `cinna agent show <slug> --prompts` shows the real description, workflow prompt
  and example prompts.
- `cinna chat --agent <slug> "<example prompt>"` returns a correct answer.
- Every credential slot exists on the platform and the user has filled it in.
- Every manifest schedule exists (`cinna agent schedule list <slug>`).
- `cinna agent status show <slug>` shows a snapshot and the refresh command.
- `credentials/` was not copied — nothing under `agents/<slug>/workspace/credentials/`
  contains a secret.
- The publication is recorded: an entry in `publications.json` for this instance, and
  the `cloud` block in the local `cinna-agent.json` that the CLI resolves updates by.
  `uv run .cinna-kit/tools/kit.py list` shows the agent with `CLOUD` = `yes` and a
  `go_cloud` rung.
- The user has been told, explicitly, which copy is now authoritative.
