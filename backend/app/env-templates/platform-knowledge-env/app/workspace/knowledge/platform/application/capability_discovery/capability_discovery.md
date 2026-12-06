---
feature: capability_discovery
domain: application
one_liner: "A building agent that lacks access to a system can search the plugins, skills and connectors its owner may install and propose one as a card the user accepts, so it need not ask for raw credentials."
docs:
  tech: capability_discovery_tech.md
affects: [addons_directory, agent_plugins, agent_sessions, agent_environment_core, server_configuration, chat_windows]
---
# Capability Discovery

## Purpose

An agent that needs an outside system (an ERP, a CRM, a mail service) used to stop and ask the user for raw credentials. With capability discovery a **building-mode** agent first searches what its owner is allowed to install, proposes the best fit, and ends its turn. The user sees a card in the chat, decides, and the agent carries on from a `[Cinna]` message that reports the outcome.

The agent only ever proposes. The install is the user's decision, except for sources the user has explicitly marked "always install from" (see Auto-install).

## Flow

1. **Search.** The agent calls the `capabilities_search` tool (`q`, optional `kinds`, `limit`). It gets ranked rows from the same index as the [addons directory](../addons_directory/addons_directory.md), with the item's `ref`, source and trust level, what it adds, what credentials it needs, `runs_code`, and whether this agent already has it (`installed_state`: `not_installed`, `installed`, `installed_needs_setup`) with the matching `actions`.
2. **Propose.** The agent calls `capabilities_propose {ref, reason}` and ends its turn. The result is `proposed`, `auto_installing` or `refused` (with a code and message). A refusal is a normal result, not a tool error.
3. **Card.** The web chat renders the `capabilities_propose` tool call as a capability card driven by a persisted proposal (see States). The user installs, dismisses, signs in, skips sign-in, retries or undoes from the card.
4. **Install.** Never while the session's own turn is streaming: an install waits for the turn to end (progress step `wait_turn`), because an environment sync can restart the engine and kill the stream.
5. **Continuation.** When a proposal reaches `ready`, `failed`, `dismissed` or `undone`, the platform posts one user-role message beginning `[Cinna] ` with metadata `system_notice`, and always schedules a turn (it queues behind the running stream, if any). The agent continues from it. The web shows it as a status line, not a bubble.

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
- MCP connectors have one install step (`connect`); with OAuth the proposal goes to `needs_signin`.
- Continuation texts are built from the trusted catalog item, never from the agent's `reason`. The card never renders `reason` outside its labelled field and shows nothing from tool input except for matching.
- Concurrent clicks and callbacks settle once: every state change locks the proposal row and re-checks, a continuation is posted at most once, and an install is claimed in the database by its first step so only one runner proceeds.

## Auto-install by trusted source

A user can tick "Always install from {source}" when installing a proposal (for one agent, or all their agents). Later proposals from that source install without a click when **every** guard holds:

- the admin setting `addons_agent_proposals` is `auto_allowed` (the default; `propose` keeps every install a click, `off` disables the toolset's proposals with `disabled`);
- the source is an **admin marketplace** (trust `admin`). Skills-catalog rows and MCP directory rows can never be auto-installed or remembered;
- the kind is plugin or skill, with no hooks and no stdio MCP servers;
- the session is in building mode and has fewer than 3 auto-installs;
- a trust row exists for the owner, agent (or all agents) and source.

When a guard fails the proposal is a plain `proposed` card. OAuth is never automatic: an auto install with open slots stops in `needs_signin`. An auto-installed item shows "Installed automatically" and can be undone while `ready` (it uninstalls and posts an `undone` continuation). Trusted sources are listed and removed in **Settings > Security**; when the admin has turned auto-install off the rows are kept but inert, and the card says so.

## User surfaces

- Chat: the capability card (states, progress, Sign in, Skip sign-in, Undo, "Always install from" menu, details), the `[Cinna]` status line, a one-line "Not recorded" row when no proposal matches the tool call.
- Settings > Security: the Trusted sources card (five rows, "Show all" sheet, remove).
- Admin > Server configuration: the Addons policy card gains an "Agent proposals" select (`Off`, `Propose only`, `Auto-install allowed`).
- The OAuth step is labelled **Sign in** on the card and in the existing Finish setup row (`FinishSetupSlotRow`), which previously said Authorize.

## Integration points

- [Addons directory](../addons_directory/addons_directory.md): search reuses its per-user index; `policy.agent_proposals` is a fifth policy value.
- [Agent plugins](../../agents/agent_plugins/agent_plugins.md): install and uninstall go through the same link, credential and environment sync as the manual install routes (shared `AddonInstallService.finish_install`).
- [Agent Environment Core](../../agents/agent_environment_core/agent_environment_core.md): the `capabilities` toolset and the building prompt.
- [Agent sessions](../agent_sessions/agent_sessions.md) and [message ingress](../../flows/message_ingress.md): the continuation message.
- [Server configuration](../server_configuration/server_configuration.md): the `addons_agent_proposals` switch.
- [Tool rendering](../chat_interface/tool_rendering.md): the card replaces the generic tool block.
- [Local agent kit](../local_agent_kit/local_agent_kit.md): protocol `capabilities/1`, contract 1.36.1, which Cinna Desktop implements for the same tools (contract in the tech doc).

## Changelog

- Initial version: search, proposals, continuation, auto-install by trusted source, web card.
