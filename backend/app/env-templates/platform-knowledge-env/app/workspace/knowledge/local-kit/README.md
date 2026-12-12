# Cinna local agent kit — index and capability ladder

This is the index of `.cinna-kit/`. Read this file at the start of any session that
changes an agent. Then read only the guides whose trigger has fired.

Kit version `{{KIT_VERSION}}` · contract version in `CONTRACT_VERSION` · instance {{PLATFORM_URL}}

## Documents

| Document | Read when |
|----------|-----------|
| `START.md` | First contact: setting up the root folder, roles, non-negotiables. |
| `guides/01-first-agent.md` | Creating a new agent, from interview to first working answer. |
| `guides/02-prompts-and-description.md` | Always, before the agent's first check. |
| `guides/03-scripts-and-data.md` | The agent must do something beyond answering from its prompt. |
| `guides/04-credentials.md` | Anything the agent touches needs a token, login, key or OAuth. |
| `guides/05-schedules.md` | The user says daily / weekly / every / at …, or wants unattended runs. |
| `guides/06-status-reporting.md` | The agent runs unattended, or the user wants to know it is healthy. |
| `guides/07-cli-commands.md` | The same operation gets run repeatedly and deserves a name. |
| `guides/08-knowledge-and-local-skills.md` | The agent has 3+ distinct capabilities, domain docs longer than a page, or a finished skill worth publishing. |
| `guides/09-multi-agent.md` | A second agent appears, or one agent should hand work to another. |
| `guides/10-testing-locally.md` | Before declaring anything finished, and before going cloud. |
| `guides/11-go-cloud.md` | The user asks to move an agent to {{INSTANCE_NAME}}. |
| `guides/12-keeping-up-to-date.md` | The kit may be stale, or a convention changed under you. |
| `guides/13-design-patterns.md` | Interviewing for any new agent (§0, the role in §12), whenever the agent reaches an external system, sends or posts, answers several kinds of question, or will serve other people, and when the user asks to "review my agent" (§13). |
| `guides/14-dashboards.md` | The owner wants to see, track or keep an eye on something over time in Cinna Desktop, or in Cinna for a cloud agent. |
| `guides/15-github-repos.md` | The user wants to work on a GitHub repository, or a plugin needs one. |
| `guides/16-agent-details.md` | The user asks for a Details page for the agent. |
| `assistants/claude-code.md` | You are Claude Code. |
| `assistants/codex.md` | You are Codex or another sandboxed CLI assistant. |
| `assistants/antigravity.md` | You are Google Antigravity's agent. |
| `assistants/cinna-desktop.md` | You are the assistant building agents inside Cinna Desktop. |
| `assistants/other.md` | You are anything else. |
| `schema/cinna-agent.schema.json` | You need the exact manifest contract. |
| `schema/cinna-plugin.schema.json` | You author a marketplace plugin that declares credential slots, repositories or MCP servers in `.cinna-plugin/plugin.json` (guide 08). |
| `protocols/tasks.schema.json` | You implement a host's `cinna` task tools, or need their exact names and schemas — the Cinna Task Protocol. |
| `skills/cinna-tasks/` | The skill that teaches agents the task protocol. Hosts deliver it; it is not part of an agent folder. |
| `protocols/artifacts.schema.json` | You implement a host's `artifacts_publish` tool on the same `cinna` server, or need its exact schema. |
| `skills/cinna-artifacts/` | The skill that teaches agents to publish artifacts and build sites that work in the artifact sandbox. Hosts deliver it beside `cinna-tasks`. |
| `templates/artifact-sqlite-report/` | A minimal report site an agent copies, fills with its data and publishes as an artifact (a snapshot for people). |
| `protocols/dashboards.schema.json` | You implement a host that shows dashboard components, or need the exact `component.json`, data shapes, endpoint convention, page bridge or reference grammar (`cinna_protocol: dashboards/1`). |
| `protocols/dashboards-bridge.js` | You implement a host that shows web-view components: the reference `window.cinna` helper every host injects unchanged (since 1.19.1). Agents never copy it. |
| `protocols/dashboards-tools.schema.json` | You implement a host's `dashboards_tiles` and `dashboards_update_tile` tools on the `cinna` server, through which an agent changes its own tiles' params and highlights from a dashboard chat (since 1.20.0). |
| `skills/cinna-dashboards/` | The skill that teaches agents to build dashboard components, live views the owner keeps, and its `scripts/check_component.py`. Hosts deliver it beside `cinna-artifacts`. |
| `templates/dashboard-list/`, `templates/dashboard-html/` | Starter components: a native `list` view, and a web view with a dependency-free SVG chart helper. Copy one to `dashboards/<name>/`. |
| `protocols/messages.schema.json` | You implement Cinna Desktop's `messages_send` tool on the `cinna` server, or need its exact schema (since 1.42.0). Cloud agents and the CLI prepare drafts with it and return `pending` (since 1.44.0). |
| `layout.json` | You need the folder model as data: what each folder is for, what a kit refresh may replace, what never travels to the cloud, and which file Cinna Desktop owns. |
| `CONTRACT_VERSION` | You need the contract version this kit ships — the number `kit.py validate` gates a folder against. |
| `templates/root/` | Setting up the root folder. |
| `templates/agent/` | The scaffold `kit.py new` copies. |
| `CHANGELOG.md` | After a kit refresh, to see what changed. |

Ignore rules that exclude *paths* ship as dotless `gitignore` files, so they
cannot hide scaffold files from the repository that stores the kit.
`kit.py new` restores the dot in the created agent; when you install the root
template by hand, copy `templates/root/gitignore` to `<root>/.gitignore`.
(`templates/agent/credentials/.gitignore` keeps its dot on purpose — it names
`.env` and `credentials.json`, which no repository should track.)

Remote fallback for any of these, one file per request:
`{{KIT_BASE_URL}}/kit/guides/01-first-agent.md` and so on.

## The capability ladder

An agent starts minimal and grows only when a trigger fires. Each rung below adds
concrete artefacts. Walk the table top-down after every substantive change.

| Rung | Read the guide when… | Adds to the agent |
|------|----------------------|-------------------|
| **Prompts & description** | always, before the first test | `docs/WORKFLOW_PROMPT.md`, `description`, `example_prompts`, `router_trigger_prompt` |
| **Scripts & data** | the agent does anything beyond answering from prompts | `scripts/`, `config/`, `app-data/storage/`, cache rules |
| **Design patterns** | an external system, a send / create / sign / post, a second kind of question, or the agent will serve other people | recommendations made and recorded in `docs/AGENT_DEVELOPMENT.md`; then whichever patterns the user accepted — skills with a routing table, a narrow client module, `docs/test_scenarios/` |
| **Credentials** | any external system needs a token, login, key or OAuth | `credentials/.env(.example)`, `credentials/README.md`, manifest `credentials[]`, `cinna_credentials.py` usage |
| **Schedules** | the user says daily / weekly / every / at …, or the agent should run unattended | manifest `schedules[]`, `docs/ENTRYPOINT_PROMPT.md` becomes mandatory, the schedule dry-run with `uv run` (guide 05) |
| **Status reporting** | the agent runs unattended, or performs long-running checks | `scripts/update_status.py` usage, `app-data/storage/STATUS.md`, `status_refresh_command`, a `status` CLI command |
| **CLI commands** | the same operation is run repeatedly by name | `docs/CLI_COMMANDS.yaml` entries (run locally through `local_command_runner`) |
| **Knowledge & local skills** | 3+ distinct capabilities, domain docs beyond a page, or a finished skill worth publishing | `knowledge/<topic>/`, `skills/<name>/SKILL.md`, per-skill `scripts/` |
| **Multi-agent** | a second agent appears, or one agent should delegate | root orchestrator conventions, manifest `handovers[]` |
| **Dashboards** | the owner wants to see, track or keep an eye on something over time in Cinna Desktop, or in Cinna for a cloud agent | `dashboards/<name>/component.json` and its endpoints; data under `app-data/dashboards/<name>/` |
| **Go cloud** | the user asks, or the agent needs 24/7, email/chat channels, sharing or webapps | everything in `guides/11-go-cloud.md` |

### The ladder check

Run this after every substantive change — a new script, a new capability, a new
requirement from the user:

1. Walk the table from top to bottom.
2. For each rung, ask: **has the trigger fired?**
3. If it has fired **and** the artefacts are missing → read that guide and add them.
4. If it has fired and the artefacts exist → check they still describe reality
   (a renamed script, a new credential, a changed schedule).
5. If it has **not** fired → add nothing. This is a hard rule, not a preference.
6. Report in one line: `Ladder: added <rung> because <trigger>.` or `Ladder: no change.`

**Anti-over-engineering rule.** Never add a rung speculatively. An agent with no
external system does not get a `credentials/` entry. An agent nobody schedules does
not get `STATUS.md`. Unused scaffolding costs the user real attention later.

## The tool

`uv run .cinna-kit/tools/kit.py <command>` — stdlib only, no install step.

| Command | What it does |
|---------|--------------|
| `new <slug> [--name N] [--root DIR]` | Scaffold `Local/<slug>/` from `templates/agent/`. |
| `validate <path> [--fix] [--json]` | Check an agent is coherent and cloud-ready. |
| `list [--root DIR]` | Table of local agents, which rungs each has, cloud state. |
| `refresh [--check]` | Compare and update the kit from {{PLATFORM_URL}}. |
| `export <path> --to DIR` | Produce the cloud-import tree (exclude list applied). |
| `dashboards check [path] [--run]` | Check dashboard components (the `cinna-dashboards` skill's check, also run by `validate`). |

## Folder meanings (identical locally and in the cloud)

| Folder | Owner | Survives a cloud update? | Use for |
|--------|-------|--------------------------|---------|
| `docs/` | the agent's author | replaced on update | prompts, `CLI_COMMANDS.yaml`, domain docs |
| `skills/` | the agent's author | replaced on update | one folder per capability, `skills/<name>/SKILL.md` |
| `scripts/` | the agent's author | replaced on update | Python that does the work |
| `knowledge/` | the agent's author | replaced on update | static reference material, read-only at runtime |
| `files/` | the agent's author | replaced on update | static shipped assets (lookup tables, fixtures) |
| `config/` | the agent's author | replaced on update | user-tunable parameters |
| `credentials/` | the user | never copied to the cloud | `.env` locally, injected `credentials.json` in the cloud |
| `app-data/storage/` | runtime | yes, per install | results the agent produces, `STATUS.md` |
| `app-data/cache/` | runtime | yes, per install | disposable, rebuildable snapshots |
| `app-data/uploads/` | runtime | yes, per install | files the user attaches |
| `artifacts/` | runtime | yes, per install; never shared or copied to the cloud | what the agent builds to publish as Cinna artifacts, one subfolder per artifact |
| `dashboards/` | the agent's author | replaced on update | one folder per dashboard component, `dashboards/<name>/component.json`; its data goes to `app-data/dashboards/<name>/` |

Write runtime output to `app-data/storage/`, and anything meant to be published under
`artifacts/<name>/`. Never to `files/` or `docs/`.

## Placeholders

Kit files carry a small fixed set of tokens that the platform substitutes before you
ever see them: the instance URL, the kit base URL, the start URL, the instance name,
the kit version, the CLI install spec and minimum version, and the signup and login
URLs. By the time this text reaches you they are already real values. No other
double-brace token appears anywhere in the kit.

**One exception, inside `templates/agent/` only:** seven tokens are written there —
`NAME`, `SLUG`, `DESCRIPTION`, `ID`, `CONTRACT_VERSION`, `CREATED_AT` and `KIT_VERSION`,
UPPER_SNAKE in the same double-brace style. Six of them reach you unresolved, and are
what `kit.py new` fills in when it scaffolds an agent, from the name, slug and
description you gave it plus a fresh identity. Those six appear nowhere outside that
folder. The scaffold's own `README.md` repeats this note in a comment block you delete
after scaffolding.

`KIT_VERSION` is the seventh, and the awkward one: it is on the scaffolder's list **and**
on the platform's, so neither list settles it — and shape settles nothing either, since
both classes are UPPER_SNAKE. What settles it is where the kit came from. The platform
substitutes it across every file when it renders a kit for download; `kit.py new` fills
it only in a kit that was never rendered. You downloaded this one, so in
`templates/agent/cinna-agent.json` it is already a value, and the scaffolder's seventh
substitution finds nothing left to do.
