---
feature: agent_details
domain: application
one_liner: "Every agent has a readable Details page: the publisher's own docs/AGENT_DETAILS file when usable, else a platform summary built from the agent's definition."
docs:
  tech: agent_details_tech.md
affects: [catalog, desktop_agents, agent_bundles, local_agent_kit, cli_commands]
---
# Agent Details

## Purpose

Before someone installs an agent, or while they look at their own, they need a plain answer to "what does
this agent do and what does it need from me". Agent Details is that answer: one readable page per agent,
reachable without starting anything. The publisher may write the page; when they do not (or the file is
unusable), the platform builds a summary from the agent's definition. A reader can always switch to the
platform summary, so a page that overstates cannot hide what the agent really has.

## The reserved file

An agent's workspace may carry one of two reserved, optional files (kit contract 1.28.0, see
[Local Agent Kit](../local_agent_kit/local_agent_kit.md), guide 16):

- `docs/AGENT_DETAILS.html`: one self-contained HTML page. <!-- nocheck -->
- `docs/AGENT_DETAILS.md`: a markdown page. <!-- nocheck -->

Rules that decide what readers get:

- **HTML wins over markdown.** If both exist, HTML is shown and the warning `both_present` is raised; `warnings` carries it whenever both files exist, and the winner is read from `source` and `format`.
- **At most 1 MiB.** A larger file is skipped (`too_large`) and the next file, or the generated summary,
  is used.
- **UTF-8 only.** A file that does not decode as UTF-8, or that contains NUL bytes, is skipped
  (`invalid_encoding`).
- **A whitespace-only file counts as absent**, with no warning.
- **Warnings** are de-duplicated and always in the order `both_present`, `too_large`, `invalid_encoding`.
- The file is **bundle-owned**: it travels with the bundle snapshot and is replaced on update like the rest
  of `docs/` (see [Agent Environment Data Management](../../agents/agent_environment_data_management/agent_environment_data_management.md)).
- HTML is served with a Content-Security-Policy `<meta>` as the first child of `<head>` (no scripts, no
  network, only inline styles and `data:` images and fonts) and a viewport `<meta>` when the page has none.
  A page without `<head>` gets one, inserted after any BOM, doctype, comments and `<html>` tag; `<head>` or viewport tags inside comments do not count.
  Every `<meta http-equiv="refresh">` tag a browser would honour is removed, so a page cannot reload or redirect
  itself. Tags are found the way a browser tokenizes the page, so entity-encoded values and `<noscript>`
  content count; a tag that only appears inside a comment, inside the text of `<style>`, `<script>`,
  `<title>`, `<textarea>` and similar elements, or inside inert `<template>` content is left alone. Nothing else in the page is changed. Markdown is served unchanged.

## What readers see

The answer always has the chosen document (`source` `custom` or `generated`) and the platform summary
(`generated`). The web client shows a **Publisher's page / Platform summary** switch only when a publisher
page exists.

The platform summary is fixed-order markdown, with empty sections left out, and no model call:

| Section | Source |
|---------|--------|
| About | description |
| How to start | entrypoint prompt, as a quote; left out when the entrypoint is still the untouched template placeholder |
| Things you can ask | example prompts |
| Commands | the agent's CLI commands (`/run:<name>`), see [CLI Commands](../../agents/cli_commands/cli_commands.md) |
| Runs on its own | schedules, cadence worded from the cron string only; a disabled schedule is marked "paused", on live, revision and desktop-snapshot answers alike |
| Skills and plugins | the agent's own skills and its enabled plugins |
| Connects to | credential slots ("you provide", "provided by the publisher", "you provide (from the publisher's template)") and MCP servers of its plugins |
| Also offers | web app, dashboards (skills that have them), agent API, enabled webhooks, handover targets |
| What's new | release notes of the version |

**Never shown:** workflow, refiner, router, schedule, webhook and handover prompts, schedule descriptions,
credential values and template data. The summary builder has no field for them, and author text is escaped
so the summary emits no links, images or raw HTML.

## Where the data comes from

| Surface | Reads | Version |
|---------|-------|---------|
| Catalog page and install page, cloud agent | the version's bundle revision and its snapshot files | latest or a pinned `revision_number`; no webhooks or handovers (a revision does not store them) |
| Catalog page, desktop agent | `cinna-agent.json` and `docs/` at the version's commit in the shared git repo | latest or pinned; includes handovers, no webhooks |
| Own agent (Bundle tab preview, `GET /agents/{id}/details`) | the live agent, its environment caches and the last pulled copy of the file | `revision_number` null |
| Installed bundle (an agent installed from the catalog) | the **installed** revision's snapshot, with that revision's credential slots | the installed revision's number |

Reading never starts an environment. For a live agent the custom file comes from a cache on the active
environment. The cache is pulled when the environment starts or is rebuilt, at the end of every session turn
(finished, failed or stopped) and scheduled run, and at once when the environment reports a change to either
reserved path; a stopped environment shows the last copy. The owner can also ask for a fresh read of a
running environment (the Details dialog and the Bundle tab's Refresh do). See the [tech doc](agent_details_tech.md).

Two rules, by decision:

- **Catalog Details stay the published version**, including in the Desktop app: they never show the
  publisher's working copy.
- **The agent's own Details show the latest from its environment**: what the workspace holds now, not
  the version last published.

## Access

- Catalog Details need access to the item (the same rule as opening it); no access, a skill, an unknown
  item, a bundle without versions and an unknown version all answer 404 with the catalog's "not found" body.
- An agent's own Details are for its owner or an active superuser; anyone else gets 404.
- Cinna Desktop and Mobile may read both endpoints with their tokens. The discovery document carries
  `agent_details: 1`; a client shows its Details button only when that flag is present.

## Surfaces in the web app

- **Install page**: a Details card above the credentials form (fixed-height pane, Expand opens a dialog).
- **Catalog item page** (desktop items only): the page shows the Details document directly, without card chrome or header (only an Expand button above it); it follows the version picked in the Versions Sheet; the 404 case hides the card. Cloud items redirect to the install page, whose card always shows the latest version.
- **Agent settings, Information card (owner)**: a "Details" button opens a dialog that reads the latest copy from the agent's environment on every open (a loading state, no cached page shown meanwhile). With a custom page it offers the Publisher's page / Platform summary switch; with none it shows the platform summary and tells the owner to ask the building agent for a custom page. A stopped environment shows the last cached copy.
- **Bundle tab (owner)**: "Details preview" of the file (opens on the cached copy), with a Refresh button that does a fresh read from the running environment and an alert that lists file problems (`both_present`, `too_large`,
  `invalid_encoding`) before publishing. The `both_present` alert text is neutral and never names the
  winner. Without a Refresh, edits arrive when the env-core watcher reports them (only on environments
  rebuilt with the two watched paths) or on the next start, rebuild, or end of a session turn or cron run.
  Refresh reads the running environment (never starting it), waits at most a few seconds, and falls back to
  the cached copy when the environment is stopped, slow or failing; for an installed bundle it changes nothing,
  since that page is the installed revision's.
- A publisher's HTML page renders in a sandboxed frame (no scripts, no same-origin); markdown renders
  through a dedicated sanitising renderer that blocks raw HTML, non-http(s) links and images.
- The publisher's page follows the app's Light/Dark setting (System resolves to the OS value), not the
  browser's: a page that styles dark mode (`prefers-color-scheme`, `color-scheme` or `light-dark()`) renders
  in the app's theme and renders again when the user switches theme (scroll position may reset). A page with
  no dark support stays light on a white canvas in a dark app, so its own dark text stays readable. The
  stored page and its `etag` do not depend on the theme; the web, desktop and mobile clients each rewrite the
  page before showing it.

## Publishing

Publishing a version adds one plain sentence per problem to the publish notices (non-blocking, owner
only), for example that a file is larger than 1 MiB so people see the generated summary instead. Publishing
through the git source only logs them.

## Integration points

- [Catalog](catalog.md): each cloud and desktop version has a Details document.
- [Desktop Agents](desktop_agents.md): Details at a version reads the repo at that commit.
- [Agent Bundles](../../agents/agent_bundles/agent_bundles.md): the file is bundle-owned and snapshotted.
- [Local Agent Kit](../local_agent_kit/local_agent_kit.md): contract 1.28.0 reserves the file; guide 16
  teaches when to write one. Cloud building agents read the same guide as `AGENT_DETAILS_GUIDE.md`.
- [A2A Protocol](../a2a_integration/a2a_protocol/a2a_protocol.md): unrelated to the A2A extended card.
- [CLI Commands](../../agents/cli_commands/cli_commands.md): the Commands section.

## Changelog

- The publisher's HTML page follows the app's theme instead of the browser's colour-scheme preference.

- Own-agent Details are fresh: the owner's Details dialog and the Bundle tab Refresh read the running environment (`POST /agents/{id}/details/refresh`); the cache is also pulled at environment start and after a rebuild, and every end of a turn (including a stopped one) pulls regardless of the 30 s window. Catalog Details stay the published version.
- First version: reserved file, generated summary, catalog, agent and publish-notice surfaces, discovery flag.
