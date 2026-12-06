# 14 — Dashboards

## Read this when

The owner wants to see, track or keep an eye on something over time — a pipeline,
an inbox ranked by their rules, a row of KPIs, this week's meetings — and they use
Cinna Desktop or run the agent in the cloud in Cinna. The agent that runs in
Cinna learns the details from the platform skill `cinna-dashboards`
(`skills/cinna-dashboards/SKILL.md` in this kit); this guide is for you, building
the agent.

## What a component is

A **dashboard component** is a folder in the agent, `dashboards/<name>/`, with a
`component.json` that says what to show and where the data comes from. The owner
adds it to a dashboard in Cinna Desktop, or in Cinna for a cloud agent, as a tile;
the tile refreshes while they look at it, and a chat docked beside the dashboard
asks the agent about what is on screen. In that chat the agent can also change its
own tiles, their params and what they highlight, with the `dashboards_tiles` and
`dashboards_update_tile` tools (`protocols/dashboards-tools.schema.json`, contract
1.20.0). The contract is
`protocols/dashboards.schema.json` (`cinna_protocol: dashboards/1`).

| | Component | Artifact |
|---|---|---|
| What | a live view the owner keeps | a frozen copy |
| For | the owner, every day | people you hand it to |
| Where | `dashboards/<name>/`, committed, travels with the agent | `artifacts/<name>/`, one person's output, never travels |
| Data | recomputed by its endpoint or re-read from a file | what you computed when you published |

Asked for both? Build both.

A cloud agent's components show on the owner's dashboards in Cinna too (contract
1.21.0). There, tiles refresh when opened, and `on_app_start` is ignored because
the cloud has no app launch.

## Layout

```
dashboards/
└── deals-pipeline/
    ├── component.json
    └── api/
        ├── deals.py
        └── deal_history.mjs
app-data/
└── dashboards/
    └── deals-pipeline/          # the component's data, written by scripts or schedules
        └── deals.json
```

- The folder name is the component name: `^[a-z0-9][a-z0-9-]{0,63}$`.
- `dashboards/` is authored and committed, like `skills/`. It is copied to teammates
  and by cloud import. Nothing is ever written into it at runtime.
- `app-data/dashboards/<name>/` holds the data. It never travels.
- The scaffold creates no `dashboards/`; it appears with the first component.

## component.json

```json
{
  "schema_version": 1,
  "title": "Deals pipeline",
  "description": "Open deals by stage with value and next step.",
  "view": "table",
  "source": { "endpoint": "deals" },
  "endpoints": {
    "deals":        { "script": "api/deals.py",          "description": "Open deals. Params: month, stage." },
    "deal_history": { "script": "api/deal_history.mjs",  "description": "One deal's activity. Params: deal_id.", "timeout_s": 30 }
  },
  "params": {
    "month": { "type": "month", "label": "Month", "default": "current" },
    "stage": { "type": "enum",  "label": "Stage", "values": ["lead", "proposal", "negotiation"] }
  },
  "refresh": { "max_age": "15m", "after_turn": true, "on_app_start": false,
               "while_open_every": null, "command": null, "schedule": null },
  "size": "l",
  "requires_credentials": ["crm"],
  "context": "Each row is one open deal. value is in EUR. Stage order: lead, proposal, negotiation.",
  "prompts": [ { "label": "At risk", "prompt": "Which deals in view are at risk this month, and why?" } ]
}
```

- **`view`**: `table`, `list`, `metrics` and `markdown` are drawn by the app in its
  own design. `html` is the agent's own page; use it only for what the native views
  cannot draw.
- **`source`**: one of the component's `endpoints`, or a `.md`, `.json` or `.csv`
  file under `app-data/` or `files/`.
- **`params`**: `enum`, `month`, `date`, `date_range`, `text`, `number`,
  `boolean`. The app draws controls and sends the values on stdin.
- **`refresh`**: `max_age` is how stale a visible tile may be; `after_turn`
  recomputes when the agent's turn ends; `while_open_every` (≥ `1m`) polls while
  the dashboard is open; `on_app_start` warms up at launch, which costs the owner
  at every launch (the cloud has no launch and ignores it). `command`
  (`/run:<name>`) rewrites a source file first; `schedule` names the schedule that
  writes it.
- **`requires_credentials`**: names from the manifest's `credentials[]`, so a
  teammate without one sees what is missing instead of an error. In the cloud a
  linked credential answers to the bundle's credential spec name, else (an agent
  that isn't a bundle install) to the credential's own name. A name is ready when
  any credential linked under it is usable; a name no linked credential resolves
  to counts as missing. A slot that arrived with a plugin or skill and that this
  agent's own components read is declared in `credentials[]` too, with the same
  `type` and `service_uri` (guide 04, §1).
- **`context`** and **`prompts`**: what the owner's chat needs to read the view, and
  the questions this owner would ask.

## Endpoints

An endpoint is a script in `api/`. Params arrive on stdin as one JSON object; it
prints one JSON value on stdout; cwd is the agent folder; it has the agent's
credentials, as `/run:` commands do. `.py` runs with Python, localized as `/run:`
commands are (through `uv` when the agent has a `pyproject.toml`); `.js`, `.mjs`
and `.cjs` run with Node. Pick the language the agent already uses.

A Node endpoint is pure JS: built-ins and pure-JS packages only. Native addons
(`.node`) do not load when the owner has no Node of their own, because the host
then runs its own runtime as Node (Cinna Desktop: Electron as Node, whose signed
app refuses unsigned addons, with a different Node ABI; measured). Use Python when
an endpoint needs a native module. A host that sets `CINNA_NODE` names an
executable that runs a script the way `node` does; the check runs exactly
`$CINNA_NODE <script>` and never probes it.

Keep endpoints fast: read what a script, a `refresh.command` or a schedule already
prepared. Anything that needs the model's judgment, such as ranking emails by the
owner's rules, comes from a prompt schedule (guide 05) that writes the file the
component reads.

## Starters

- `templates/dashboard-list/`: a `list` view and `api/items.py`.
- `templates/dashboard-html/`: a web view with `index.html`, `app.js`, a
  dependency-free SVG bar and line helper (`chart.js`), `api/data.py` and a Node
  drill-down. It shows `cinna.onData`, `cinna.setParams`, `cinna.setContext`,
  `cinna.call` and `cinna.onHighlight`. No CDN, relative paths only: web views get no network.

A web view runs in a sandbox scoped to its own folder: relative paths without a
leading slash (the page sits under a per-tile path prefix), no `fetch` of `api/`
(never served; use `cinna.onData` and `cinna.call`), no `<base>`, `<iframe>`,
workers, form submission, `eval`/`new Function`, WebAssembly, storage, cookies or
`window.open`. The `cinna-dashboards` skill and the template README give the reason
for each; `check_component.py` flags them. The host injects `window.cinna`, the
kit's `protocols/dashboards-bridge.js`, unchanged; a component never ships its own.
`cinna.call` resolves to the endpoint's JSON value itself and rejects with
`{message}`.

Copy one to `dashboards/<name>/`, rename, change.

## Checking

```bash
uv run python .cinna-kit/skills/cinna-dashboards/scripts/check_component.py dashboards/<name> --run
uv run .cinna-kit/tools/kit.py dashboards check Local/<slug> --run
```

Both apply the same rules; `kit.py validate` runs the static part over every
component, including those in `skills/*/dashboards/`. `--run` runs the source with
the default params and checks the result's shape.

## Offering

The agent offers a component by printing its reference on a line of its own, never
in backticks: `cinna://component/id:<manifest id>/<name>`, or
`cinna://component/bundle:<bundle id>/<name>` once the agent is shared. The app
draws a card with **Add to dashboard**. The host's prompt tells the agent which
prefix to print.

## Components inside a skill

A skill can ship components in its own `dashboards/<name>/`; see guide 08.

## Done when

- [ ] Each component is a folder under `dashboards/` with a `component.json`.
- [ ] Its data is written under `app-data/dashboards/<name>/`, never into `dashboards/`.
- [ ] Every endpoint was run with sample stdin and returns the view's shape quickly.
- [ ] `check_component.py dashboards/<name> --run` prints no error.
- [ ] `context` and `prompts` are written for this owner.
