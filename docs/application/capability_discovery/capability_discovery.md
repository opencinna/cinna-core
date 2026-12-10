---
feature: capability_discovery
domain: application
one_liner: "A building agent that lacks access to a system can search plugins, skills, connectors, knowledge articles and agents and propose one as a card the user accepts, so it need not ask for raw credentials."
docs:
  tech: capability_discovery_tech.md
affects: [addons_directory, agent_plugins, agent_sessions, agent_environment_core, server_configuration, chat_windows, knowledge_sources, agent_handover, a2a_protocol, catalog, cinna_cli_integration]
---
# Capability Discovery

## Purpose

An agent that needs an outside system (an ERP, a CRM, a mail service) used to stop and ask the user for raw credentials. With capability discovery a **building-mode** agent first searches what its owner is allowed to install, proposes the best fit, and ends its turn. The user sees a card in the chat, decides, and the agent carries on from a `[Cinna]` message that reports the outcome.

The agent only ever proposes. The install is the user's decision, except for sources the user has explicitly marked "always install from" (see Auto-install).

Phase 2 widens what can be found and proposed beyond plugins, skills and MCP connectors: **knowledge articles** and **agents** (see Kinds below).

## Flow

1. **Search.** The agent calls the `capabilities_search` tool (`q`, optional `kinds`, `limit`; kinds are `plugin`, `skill`, `mcp`, `knowledge`, `agent`). It gets ranked rows from the same index as the [addons directory](../addons_directory/addons_directory.md), with the item's `ref`, source and trust level, what it adds, what credentials it needs, `runs_code`, and whether this agent already has it (`installed_state`: `not_installed`, `installed`, `installed_needs_setup`) with the matching `actions`.
2. **Propose.** The agent calls `capabilities_propose {ref, reason}` (plus `brief` when proposing one of the owner's own agents) and ends its turn. The result is `proposed`, `auto_installing` or `refused` (with a code and message). A refusal is a normal result, not a tool error.
3. **Card.** The web chat renders the `capabilities_propose` tool call as a capability card driven by a persisted proposal (see States). The user runs the card's primary action (install, connect, use in chat, delegate, install agent), dismisses, signs in, skips sign-in, retries or undoes from the card. Every primary action goes through one route, `POST /capabilities/proposals/{id}/act`.
4. **Install.** Never while the session's own turn is streaming: an install waits for the turn to end (progress step `wait_turn`), because an environment sync can restart the engine and kill the stream.
5. **Continuation.** When a proposal reaches `ready`, `failed`, `dismissed` or `undone`, the platform posts one user-role message beginning `[Cinna] ` with metadata `system_notice`, and always schedules a turn (it queues behind the running stream, if any). The agent continues from it. The web shows it as a status line, not a bubble.

## Kinds, refs and sources

| Kind | Ref | Source (trust) | Card action |
|---|---|---|---|
| `plugin`, `skill`, `mcp` | `core-marketplace:`, `core-catalog:`, `core-mcp-directory:` | marketplaces, skills catalog, MCP directory | `install` (plugin, skill), `connect` (mcp) |
| `knowledge` | `knowledge:<article id>` | the knowledge source of the article (`admin`) | `use_in_chat`, plus client-only `open` |
| `agent`, sub-kind `own_agent` | `agent:<id>` | "Your agents" (`own`, never auto-installed or remembered) | `delegate` |
| `agent`, `discoverable_agent` | `agent-connector:<connector id>` | "Shared agents" (`catalog`); `publisher.name` is the sharer | `connect` |
| `agent`, `catalog_agent` | `catalog-agent:<bundle id>` | agent catalog (`catalog`) | `install_agent` |

- **Search defaults.** With `kinds` omitted a search returns directory kinds and agents, plus at most 3 knowledge rows when the query has 3 or more characters; explicit `kinds` gives exactly those. The lists are merged round-robin (directory, agent, knowledge) and cut at `limit`.
- **Knowledge** rows come from the embedding search over the knowledge sources the caller may read (see [Knowledge Sources](../knowledge_sources/knowledge_sources.md)). When the search cannot run (no key, provider error) the call still succeeds without knowledge rows and `warnings` holds `knowledge_unavailable`.
- **Agent rows** list the caller's other active agents, agents someone shared through an agent-to-agent connector (not yet connected to this agent) and catalog agents the caller has not installed. Each row and the card carry `web_url`; the card title links to it in a new tab ("Open" is never a button).
- A knowledge or agent proposal is never auto-installed and no source of these kinds can be remembered (`source_not_trustable`).

## Per-action flow

`act` takes the action the user chose; it must be in the proposal's `actions` and the proposal must be `proposed`.

- `install` / `connect` on plugin, skill, mcp: the v1 install (with optional `remember_source`).
- `use_in_chat` (knowledge): no server work, straight to `ready`. The continuation names the article id and tells the agent to read it with the knowledge tool.
- `delegate` (own agent): state `installing`, step `handover`. Core creates a task for the chosen agent from the agent's `brief`, keyed `external_ref = capability:<proposal id>`, with the proposing session as its source, so a retry finds the task instead of creating a second one. It obeys the same per-conversation task cap and chain-depth limit as `tasks_create`. The proposal ends `ready`; the continuation tells the agent to end its turn. **The result returns later** as the ordinary task result message in the proposing session (see [Agent Handover](../../agents/agent_handover/agent_handover.md)), not as a capability notice.
- `install_agent` (catalog agent): step `create_agent`; installs the bundle as a new, separate agent of the user (an existing install is reused). The continuation says it is not connected to the proposer and can be proposed for delegation.
- `connect` on a discoverable agent: step `connect`; connects the shared agent to the proposing agent as an MCP tool provider. Outcome `{credential_id, provider_agent_id, provider_agent_name}`. Its tools are available from the agent's next turn.
- `open` is client-only; posting it is `action_not_available`.

`installing` is reused for these runs (there is no separate running state). Failures end `failed` with a code: `not_found` (target gone or no longer permitted), `invalid_input` (missing brief), `task_limit`, `chain_limit`, `handover_failed`, `install_failed`, `connect_failed`, `interrupted`. A `failed` card can be retried.

**Brief.** Only an own-agent proposal takes a `brief` (1..1000 chars, required: without it the propose result is the tool error `invalid_input`). The card shows it as labelled plain text. The brief becomes the task description; continuation texts are never built from it or from `reason`.

## Where it works

Building mode only. The `capabilities` toolset is omitted in conversation mode on both engines, and the backend also refuses (`conversation_mode`) as a backstop. The full mode-to-toolset matrix is in [Agent Environment Core](../../agents/agent_environment_core/agent_environment_core.md#mode--toolset-matrix).

## Proposal states

`proposed` (waiting for the user), `installing`, `needs_signin` (installed, a credential slot or MCP OAuth is still open), `ready`, `failed` (retry allowed), `dismissed`, `undone`, `refused` (persisted so the card can name the item).

Refusal codes: `not_found`, `not_allowed` (server policy forbids hooks or stdio MCP in it), `not_runnable` (cannot run in the cloud), `already_installed`, `conversation_mode`, `limit`, `disabled`.

Business rules:

- At most **5 open** proposals (`proposed`, `installing`, `needs_signin`) per session; more is refused as `limit`.
- Any transition not allowed from the current state is a 409 `invalid_transition`; a transition to the state the proposal is already in is a no-op.
- Before installing, the item is re-resolved. If its digest changed since it was proposed, the card is refreshed and the click answered 409 `item_changed`, so the user decides on what they now see. If the admin has since forbidden it, 409 `not_allowed`.
- An install with no update for 15 minutes is marked `failed` (`interrupted`), unless it is still waiting for a turn that is streaming.
- A proposal whose item is already installed but missing sign-in starts in `needs_signin`. Connecting the credential elsewhere (the OAuth callback) moves it on to `ready`; the MCP OAuth callback does the same for MCP proposals. A waiting install also resumes if the session's stream is cancelled or torn down.
- A knowledge or agent proposal skips the auto-install guards: it always starts `proposed`. Proposing an agent that is already connected or an item that is already `installed` is refused `already_installed`.
- Continuation wording by kind: dismissed (knowledge: "do not use it unless they ask"; own agent: "continue it yourself or ask the user"), failed (names the verb: delegating, installing as a new agent, connecting), ready (per action, above). Texts come from the trusted item and outcome only.
- MCP connectors have one install step (`connect`); with OAuth the proposal goes to `needs_signin`.
- Continuation texts are built from the trusted catalog item, never from the agent's `reason`. The card never renders `reason` outside its labelled field and shows nothing from tool input except for matching.
- Concurrent clicks and callbacks settle once: every state change locks the proposal row and re-checks, a continuation is posted at most once, and an install is claimed in the database by its first step so only one runner proceeds.

## Auto-install by trusted source

A user can tick "Always install from {source}" when installing a proposal (for one agent, or all their agents). Later proposals from that source install without a click when **every** guard holds:

- the admin setting `addons_agent_proposals` is `auto_allowed` (the default; `propose` keeps every install a click, `off` disables the toolset's proposals with `disabled`);
- the source is an **admin marketplace** (trust `admin`). Skills-catalog rows and MCP directory rows can never be auto-installed or remembered;
- the kind is plugin or skill, with no hooks and no stdio MCP servers (an MCP add whose `adds[].transport` is missing or `stdio` counts as stdio; `can_remember_source` on the proposal is `false` for such items);
- the session is in building mode and has fewer than 3 auto-installs;
- a trust row exists for the owner, agent (or all agents) and source.

When a guard fails the proposal is a plain `proposed` card. OAuth is never automatic: an auto install with open slots stops in `needs_signin`. An auto-installed item shows "Installed automatically" and can be undone while `ready` (it uninstalls and posts an `undone` continuation). A third trust scope, `local_agent`, serves Cinna Desktop: a trust row bound to the user and to a desktop agent id (opaque to core). It never auto-installs on a cloud agent. Core only stores and lists it; desktop applies its own guards and probes `supported_scopes` on the trusted-sources list to see whether the server accepts it. Trusted sources are listed and removed in **Settings > Security** (the card lists them with local agent rows, labelled "An agent on your computer" plus the first 8 characters of the id); when the admin has turned auto-install off the rows are kept but inert, and the card says so.

## User surfaces

- Chat: the capability card (states, progress, Sign in, Skip sign-in, Undo, "Always install from" menu, details), the `[Cinna]` status line, a one-line "Not recorded" row when no proposal matches the tool call.
- Knowledge article page `/knowledge/$articleId` (read-only; reachable by anyone with access to the article's source, not only admins; the admin source page is a different surface). The card's "Open" and desktop's "Use in this chat" use `GET /capabilities/knowledge-articles/{id}`.
- Settings > Security: the Trusted sources card (five rows, "Show all" sheet, remove).
- Admin > Server configuration > Catalog: the Addons policy card gains an "Agent proposals" select (`Off`, `Propose only`, `Auto-install allowed`).
- The OAuth step is labelled **Sign in** on the card and in the existing Finish setup row (`FinishSetupSlotRow`), which previously said Authorize.

## Integration points

- [Addons directory](../addons_directory/addons_directory.md): search reuses its per-user index; `policy.agent_proposals` is a fifth policy value.
- [Agent plugins](../../agents/agent_plugins/agent_plugins.md): install and uninstall go through the same link, credential and environment sync as the manual install routes (shared `AddonInstallService.finish_install`).
- [Agent Environment Core](../../agents/agent_environment_core/agent_environment_core.md): the `capabilities` toolset and the building prompt.
- [Agent sessions](../agent_sessions/agent_sessions.md) and [message ingress](../../flows/message_ingress.md): the continuation message.
- [Server configuration](../server_configuration/server_configuration.md): the `addons_agent_proposals` switch.
- [Tool rendering](../chat_interface/tool_rendering.md): the card replaces the generic tool block.
- [Local agent kit](../local_agent_kit/local_agent_kit.md): protocol `capabilities/1`, which Cinna Desktop implements for the same tools (contract in the tech doc).
- [Knowledge Sources](../knowledge_sources/knowledge_sources.md): knowledge rows and the article page reuse its access rules.
- [Agent Handover](../../agents/agent_handover/agent_handover.md): `delegate` creates the handover task; the result comes back as a task result message.
- [Agent-to-Agent MCP Connector](../mcp_integration/agent_to_agent_mcp_connector.md) and [Catalog](../catalog/catalog.md): agent `connect` and `install_agent` reuse their services.
- [A2A Protocol](../a2a_integration/a2a_protocol/a2a_protocol.md): mobile receives cards as `capability_proposal` parts and picks up the continuation by polling `tasks/get`.
- [Cinna CLI integration](../cinna_cli_integration/cinna_cli_integration.md): the CLI searches capabilities for its agent.

## Reach and compatibility

- **Mobile** (A2A): cards arrive as parts; a new A2A session can be started in building mode through `configuration.mode`, which is the contract for mobile's Building choice. See the [A2A protocol docs](../a2a_integration/a2a_protocol/a2a_protocol.md).
- **CLI**: `POST /cli/agents/{agent_id}/capabilities/search` with the agent token; account workspaces use the account API proxy on `/capabilities/search`.
- **Older clients.** Old desktop sends explicit `kinds` and never sees the new kinds; a new client on an older core gets 422 `invalid_input` for the new kinds and retries with the v1 kinds, and treats a missing `supported_scopes` as "no local_agent trust". An older environment omits `kinds`, so it also gets knowledge and agent rows; proposing an own agent without `brief` is refused `invalid_input` until the environment is rebuilt. Old mobile renders a proposal part as plain text.

## Changelog

- Initial version: search, proposals, continuation, auto-install by trusted source, web card.
- Phase 2: knowledge and agent kinds, the `act` route and per-action flow, delegate brief and result return, `adds[].transport`, `local_agent` trust scope, user article route and page, CLI search route, A2A parts and notices.
