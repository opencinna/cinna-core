# Capability Discovery - Technical Details

Business logic: [capability_discovery.md](capability_discovery.md).

## File Locations

**Backend**
- Models: `backend/app/models/addons/capabilities.py` (`CapabilityProposal`, `CapabilitySourceTrust`, wire models); `backend/app/models/addons/directory.py` (`AddonsPolicy.agent_proposals`); `backend/app/models/server_config/server_config.py` (`addons_agent_proposals`); `backend/app/models/events/event.py` (`EventType.CAPABILITY_PROPOSAL_UPDATED`)
- Services: `backend/app/services/addons/capability_search_service.py`, `capability_knowledge_source.py` (knowledge rows, article read), `capability_agent_source.py` (agent rows), `capability_proposal_service.py`, `addon_install_service.py`; `addon_directory_service.py` (`rank_terms`, `source_id` on the index)
- Routes: `backend/app/api/routes/capabilities.py` (user), `backend/app/api/routes/capabilities_agent_tools.py` (environment), `backend/app/api/routes/cli.py` (`POST /cli/agents/{agent_id}/capabilities/search`)
- Migration: `backend/app/alembic/versions/*capability_discovery_proposals_and_*.py` (two tables plus the `server_config` column, server default `'auto_allowed'`, CHECK on the three values)
- Migration (phase 2): `backend/app/alembic/versions/d59cc8122bec_capability_discovery_p2.py` (nullable `capability_proposal.action` (20) and `brief` (1000); `capability_source_trust.local_agent_id` (36); the user-scope unique index now also requires `local_agent_id IS NULL`; new unique index `uq_capability_source_trust_local_agent` on `(user_id, local_agent_id, source_id)`; check constraint `ck_capability_source_trust_one_scope` forbids `agent_id` and `local_agent_id` together; downgrade deletes `local_agent` rows)
- Handlers registered in `backend/app/main.py` for `STREAM_COMPLETED`, `STREAM_ERROR`, `STREAM_INTERRUPTED` -> `CapabilityProposalService.handle_stream_ended`

**Environment template** (`backend/app/env-templates/app_core_base/core/`)
- `server/tools/cinna_capabilities_protocol.py` (client), `server/tools/cinna_tasks_claude.py` (`TOOLSETS` gains `capabilities`), `server/tools/mcp_bridge/cinna_server.py`, `server/adapters/{claude_code_sdk_adapter,opencode_sdk_adapter,tool_name_registry}.py`, `prompts/BUILDING_AGENT.md`
- Schema `docs/local_agent_kit/protocols/capabilities.schema.json`, listed in `PROTOCOL_FILES` (`backend/app/services/environments/platform_protocol_files.py`)

**Frontend**: `frontend/src/components/Chat/Capability*.tsx` (phase 2: `CapabilityGenericCard`, `CapabilityCardParts`, `CapabilityAgentReadyLine`), `frontend/src/components/KnowledgeSources/KnowledgeArticleCards.tsx`, route `frontend/src/routes/_layout/knowledge/$articleId.tsx`, and `useCapabilityProposalActions.ts`, `FinishSetupSlotRow.tsx`, `hooks/useOAuthPopup.ts`, `components/UserSettings/{TrustedSourcesCard,TrustedSourceRow,AllTrustedSourcesSheet}.tsx`, `components/Admin/AddonsPolicyCard.tsx`.

## Models

`capability_proposal`: (phase 2 adds `action`, the action the user chose, and `brief`, own-agent proposals only) `id`, `session_id` (CASCADE), `message_id` (the streaming agent row at propose time, SET NULL), `agent_id`, `user_id`, `ref` (`<source>:<id>`, max 160), `kind` (`plugin|skill|mcp|knowledge|agent`), `source_id`, `item` (JSON snapshot of the catalog item), `reason` (max 300, display only), `state`, `auto`, `refusal_code`, `progress` (JSON `[{step,status,detail?}]`), `signin` (JSON per open slot: `slot`, `type`, `credential_id`, `oauth_app`, `connected`), `outcome` (JSON: `link_id`, `installed_version`, `new_skills`, `credentials`, `auto_skipped`, ...), `error` (`{code,message}`), `continuation_message_id`, timestamps. Index `(session_id, created_at)`.

`capability_source_trust`: `user_id`, `agent_id` (nullable; with `local_agent_id` also null = all the user's cloud agents; CASCADE), `local_agent_id` (nullable string, a desktop agent id, opaque; never together with `agent_id`), `source_id`, `source_name`, `created_at`; partial unique indexes per scope.

Wire models (`models/addons/capabilities.py`): `CapabilityRow`/`CapabilityItem` gain `agent: CapabilityAgentInfo {sub_kind, agent_id, bundle_id, connector_id}` (agent rows) and `web_url` (knowledge and agent rows); `CapabilityAdd.transport` (`stdio|http|sse|null`, set on `mcp_server` adds); `CapabilitySearchPublic.warnings`; `CapabilityProposalPublic.actions` (what the card may offer now), `action`, `brief`; `CapabilityTrustScope = agent|user|local_agent`. `CapabilityAction` = `install, connect, finish_setup, open, use_in_chat, delegate, install_agent`. `can_remember_source` (`CapabilityProposalService.can_remember_source`): policy `auto_allowed`, trust `admin`, kind plugin or skill, no `hooks` add and no `mcp_server` add whose `transport` is `null` or `stdio` (an old snapshot without transport counts as stdio).

States: `refused, proposed, installing, needs_signin, ready, dismissed, failed, undone`. `CapabilityProposalPublic` adds server-computed `can_undo` and `can_remember_source`; clients gate the Undo and "Always install" actions on those only. `CapabilityProposalPublic.actions` is the list only while `state` is `proposed` (else `[]`); the `act` check uses the kind's offered actions, then the state check.

`ref` values: `core-catalog:<package id>`, `core-marketplace:<plugin id>`, `core-mcp-directory:<entry id>`, `knowledge:<article uuid>`, `agent:<uuid>`, `agent-connector:<connector uuid>`, `catalog-agent:<bundle id>`. `source.id`: `marketplace:<uuid>`, `core-catalog`, `core-mcp-directory`, `knowledge-source:<uuid>`, `core-own-agents`, `core-agent-connectors`, `core-agent-catalog`; `source.trust`: `admin`, `catalog`, `public`, `own` (own-agent rows; no auto-install or remember). `AUTO_INSTALL_TRUSTS = frozenset({"admin"})` in `capability_proposal_service.py`.

## API

User routes (`CurrentUser`; a proposal or trust row of another user is 404):

| Method and path | Notes |
|---|---|
| `GET /api/v1/capabilities/search` | `q` (1..200), `kinds` (comma list of `plugin,skill,mcp,knowledge,agent`; an unknown kind is 422 `invalid_input`), `agent_id` (owned, else 404), `runs_on=cloud|desktop`, `limit` (default 10, max 50). Returns `{data, count, policy, warnings}` (`warnings` may hold `knowledge_unavailable`) |
| `GET /api/v1/capabilities/resolve` | `ref`, `agent_id?`, `runs_on?`; one row or 404 `{code:"not_found"}` (desktop re-resolution) |
| `GET /api/v1/capabilities/proposals?session_id=` | `{data, count}` oldest first; also expires stale installs |
| `GET /api/v1/capabilities/proposals/{id}` | one proposal |
| `POST .../{id}/install` | alias of `act` for plugin, skill, mcp; body `remember_source?: "agent"|"user"`; 202 + proposal. 422 `source_not_trustable`, 422 `action_not_available` (knowledge or agent proposal), 409 `item_changed` / `not_allowed` / `not_found` / `invalid_transition` |
| `POST .../{id}/act` | body `{action, remember_source?}`; 202 + proposal. 422 `action_not_available` (action not in `actions`, always for `open`), 422 `source_not_trustable` (`remember_source` on a non-directory kind), 409 `invalid_transition` (not `proposed`), 409 `not_found` (item gone), plus the install errors for directory kinds |
| `GET /api/v1/capabilities/knowledge-articles/{id}` | one article the caller may read: `{id, title, description, content, file_path, tags, source:{id,name}, web_url}`; full `content`, no server cap and no `truncated` field (desktop caps at 20k itself). 404 `not_found` for missing or inaccessible alike |
| `POST .../{id}/dismiss`, `retry`, `skip-signin`, `refresh`, `undo` | from `proposed`, `failed`, `needs_signin`, `needs_signin`, `ready` (auto only) |
| `GET /api/v1/capabilities/trusted-sources` | `{data, count, policy, supported_scopes}`, newest first; `?agent_id=` (cloud agent) or `?local_agent_id=` (desktop agent) keeps that agent's rows plus the user-scope rows; both is 422 `invalid_input`; without either, `local_agent` rows are listed only with `include_local_agents=true` |
| `POST /api/v1/capabilities/trusted-sources` | body `{scope: agent|user|local_agent, agent_id?, local_agent_id?, source_id}` (`local_agent` needs `local_agent_id` and no `agent_id`; other scopes take no `local_agent_id`: 422 `invalid_input`); 201 with the row, 200 when it already exists; 400 `source_not_trustable` (not a marketplace the caller sees), 403 policy not `auto_allowed`, 404 agent not the caller's. Desktop uses it for Cinna profiles |
| `DELETE /api/v1/capabilities/trusted-sources/{id}` | 204 |

Environment routes (`AgentEnvContextDep`, always HTTP 200, failures as `{error:{code,message}}`, `Cache-Control: no-store`; `invalid_session` unless the session belongs to that agent and owner):

| Method and path | Notes |
|---|---|
| `POST /api/v1/agent/capabilities/search` | `{session_id, q, kinds?, limit?}` -> `{data, count, warnings}` (no `policy`), always `runs_on=cloud`; runs in a threadpool because knowledge search embeds the query |
| `POST /api/v1/agent/capabilities/propose` | `{session_id, ref, reason, brief?}` (`brief` 1..1000, required for an `agent:<id>` ref, else tool error `invalid_input`) -> `{status: proposed|auto_installing|refused, proposal_id, title?, version?, refusal?}` |

CLI route (`CLIContextDep`, CLI agent token): `POST /api/v1/cli/agents/{agent_id}/capabilities/search`, body `CliCapabilitySearchRequest {q (1..200), kinds?, limit (1..50, default 10)}` -> `CapabilitySearchPublic`, always `runs_on=cloud`, `installed_state` set for the token's agent, not filtered by the agent-proposal switch. 403 when the token is scoped to another agent. Account workspaces use `POST /cli/account/api-proxy` with `GET /capabilities/search`, where `installed_state` is null. See [Cinna CLI integration](../cinna_cli_integration/cinna_cli_integration_tech.md).

Event `capability_proposal_updated`, only from `CapabilityProposalService._emit`, to `proposal.user_id`, `model_id=proposal.id`, `meta.proposal` = `CapabilityProposalPublic`. Progress rides in it; there is no separate progress event.

## Service layer

- `CapabilitySearchService.search / resolve / find / rows_for / item_of`: filter by kind and `runs_on` (cloud keeps `ready` entries and MCP over `http|sse` with auth `none|oauth`), rank with `AddonDirectoryService.rank_terms` (per-token tiers, stopwords and tokens under 2 chars dropped; a one-token query ranks like `rank`), then `installed_state` and `actions` per row only when an agent is given.
- `CapabilityProposalService.propose`: locks the session row `FOR NO KEY UPDATE` so parallel proposes count the caps correctly; prechecks (`disabled`, `conversation_mode`, `limit`), resolve (`not_found`, `not_runnable`, `not_allowed`), `already_installed`, then `_auto_skip_reason` (first failing guard goes to `outcome.auto_skipped`: `policy|trust|kind|trust_row|components|mode|auto_limit`; MCP rows always report `trust`, since the trust guard runs before the kind guard and `kind` is unreachable for MCP today, kept as defence in depth; max `MAX_AUTO_PER_SESSION = 3`, `MAX_OPEN_PROPOSALS = 5`).
- `CapabilitySearchService.search` merges `_directory_rows`, `CapabilityAgentSource.search` and `CapabilityKnowledgeSource.search` round-robin (`wanted_kinds`: `KNOWLEDGE_MIN_QUERY = 3`, `KNOWLEDGE_DEFAULT_CAP = 3`); `resolve` routes `knowledge:` and agent prefixes to their source. `CapabilityKnowledgeSource.search` returns `([], ["knowledge_unavailable"])` when the embedding or vector search fails; it wraps the SQL in a savepoint so the failed statement does not abort the request transaction (see [backend conventions](../../development/backend/backend_development_llm.md)).
- `CapabilityProposalService.propose` routes knowledge and agent refs to `_propose_new_kind` (resolve, precheck, `not_found`, `already_installed`, own-agent `brief` required, then state `proposed`; never `_auto_skip_reason`). `act` locks the row, requires `proposed`, checks `offered_actions(kind, item)`, then runs `_start_directory_install` (directory kinds), `_use_in_chat` (knowledge) or sets `action`, state `installing`, `progress` from `_pending_steps` and schedules the runner.
- Dispatcher `_runner_for(kind, action)`: `(plugin|skill, install)` -> `_install_addon` (steps `link, credentials, env_sync`); `(mcp, connect)` -> `_install_mcp` (`connect`); `(agent, connect)` -> `_connect_agent` (`MCPProviderService.connect_to_agent`, step `connect`); `(agent, install_agent)` -> `_install_catalog_agent` (`InstallService.install_bundle`, step `create_agent`, outcome `{agent_id, agent_name}`); `(agent, delegate)` -> `_delegate` (step `handover`, `InputTaskService.create_task_from_agent` with `external_ref "capability:<proposal id>"`, `source_session_id` = the proposing session, `MAX_TASKS_PER_SESSION` and `MAX_CHAIN_DEPTH` checks, outcome `{task_id, task_ref, agent_id, agent_name}`). A retry with an existing task for that `external_ref` starts it if its turn never began. The task result returns through `InputTaskService.deliver_feedback_to_source`. Failure codes: `not_found`, `invalid_input`, `task_limit`, `chain_limit`, `handover_failed`, `install_failed`, `connect_failed`, `interrupted`. An unmapped pair fails `action_not_available`.
- Continuation metadata `system_notice` is `{kind, proposal_id, state, action, title, item_kind}` (`item_kind` is the proposal kind plugin|skill|mcp|knowledge|agent, null when the item is missing; the web uses it to tell agent connects from MCP connects); text per kind in `continuation_text` / `_ready_text`.
- Trust: `create_trusted_source` / `list_trusted_sources` / `_remember_source` / `_trusted` add `local_agent_id IS NULL` to every user-scope predicate so a desktop row never matches a cloud agent.
- Row lock rules: user actions use `_owned(lock=True)` then `_require(state)`; `_transition` is a no-op to the same state; `_post_continuation` writes the message and `continuation_message_id` in one commit (idempotent); `run_install` claims through `_lock_installing` (skip-locked, or waiting when started from a stream-end handler) and `_claim` (first real step `pending -> running` under the lock); `undo` re-locks after `uninstall` commits; `on_credential_connected` (called from `routes/oauth_credentials.py` after a credential connects, best-effort) locks each waiting proposal and re-checks; the MCP `oauth_callback` rechecks `needs_signin` proposals server-side the same way.
- Install steps: `wait_turn` (only when the session streams; resumes on `STREAM_COMPLETED`/`STREAM_ERROR`/`STREAM_INTERRUPTED` and also when the session's interaction status is cleared, i.e. a cancelled or torn-down stream), `link`, `credentials`, `env_sync`; MCP: `connect` (`MCPProviderService.connect_to_external`, `auth_mode` `none|oauth_dcr`). `AddonInstallService.finish_install` (credential sync then plugin sync, optional `on_step`) is shared with `routes/llm_plugins.py` and `routes/skills.py`; `AddonInstallService.uninstall` backs Undo.
- Continuation: the helpers (`streaming_message_id`, `continuation_stamp`, `post_cinna_notice`) live in `services/sessions/session_continuation.py`, shared with message drafts ([User Messages](../user_messages/user_messages_tech.md)). `[Cinna] ` + text built from the item; metadata `{"system_notice": {"kind":"capability_proposal","proposal_id","state","action","title","item_kind"}}`; `sent_to_agent_status="pending"`; `SessionService.initiate_stream` is always scheduled after the post (it queues behind the session lock while a stream runs; a pending row is not picked up on its own on web sessions). This mirrors `InputTaskService.deliver_feedback_to_source`.
- Env pickup: Claude Code rebuilds its plugin list from `settings.json` on every message; OpenCode restarts its per-mode server on a plugin config change, which is why installs wait for the turn end.

## Environment toolset

Tools `capabilities_search`, `capabilities_propose` (Claude Code `mcp__cinna__capabilities_*`, OpenCode `cinna_capabilities_*`), both pre-approved in `tool_name_registry.py`. Claude Code: `cinna_toolsets_for_mode` returns `("artifacts","capabilities"[,"api_requests"])` in building mode; the toolset is skipped with a warning when the schema is missing. OpenCode: `cinna_server._capabilities_offered()` is true only for `CINNA_OPENCODE_MODE == "building"`. Schema `capabilities/1` (`protocol_version` 1).

## Frontend

- `CapabilityProposalsProvider` (mounted by the session page): query `capabilityProposalsQueryKey(sessionId)` from `GET /capabilities/proposals`, kept live by `capability_proposal_updated` events.
- `CapabilityProposalBlock` (from `ToolCallBlock` for `capabilities_propose`) picks the proposal for the tool event: the k-th with `message_id == message.id` and the same `ref`, else the newest in the session with the same `ref` and `reason`, else a "Not recorded" row (a live message shows a skeleton). `StreamEventRenderer` computes k.
- `CapabilityCard`, `CapabilityCardDetails`, `CapabilityInstallButton` (split button with the "Always install from {source}" menu, shown by `can_remember_source`), `CapabilityProgress`, `CapabilitySignin` (uses `useOAuthPopup`), `useCapabilityProposalActions`. `MessageBubble` renders any user message with `system_notice` through `CapabilityNoticeLine`.
- `UserSettings/TrustedSourcesCard` sits in the Security tab group of `routes/_layout/settings.tsx`; `Admin/AddonsPolicyCard` holds the three-way select.

## Desktop contract

Cinna Desktop implements the same two tools against the user routes (`/capabilities/search` with `runs_on=desktop`, `/capabilities/resolve`, `GET /capabilities/knowledge-articles/{id}` for "Use in this chat"); the exact payloads are in `docs/local_agent_kit/protocols/capabilities.schema.json` and `docs/local_agent_kit/CHANGELOG.md`. Proposal installs are cloud-only; trusted sources have the `local_agent` scope for desktop. Desktop falls back to the v1 `kinds` on a 422 and hides the `local_agent` option when `supported_scopes` is absent.

## A2A (mobile)

Cards and notices reach A2A clients as described in [A2A Protocol tech](../a2a_integration/a2a_protocol/a2a_protocol_tech.md): a `capability_proposal` part per proposal (history in `DatabaseTaskStore` via `CapabilityProposalService.by_message`, stream in `A2AStreamEventHandler._emit_proposal_parts`), `cinna.system_notice` on the `[Cinna]` user row, pickup by polling `tasks/get`, and `configuration.mode` for new sessions.

## Tests

`backend/tests/api/addons/capability_agents_test.py`, `capability_knowledge_test.py`, `backend/tests/api/cli/test_cli_capabilities_search.py`, `backend/tests/api/a2a_integration/test_a2a_capability_proposals.py`, `backend/tests/unit/test_a2a_capability_parts.py`, `backend/tests/unit/test_capability_remember_source.py`; `backend/tests/api/addons/capabilities_search_test.py`, `capability_proposals_test.py`, `capability_auto_install_test.py`, `capability_source_trust_test.py`; `backend/tests/unit/test_cinna_capabilities_parity.py`; `frontend/tests/capabilityCard.test.mjs` (`npm run test:capability-card:ui`). Helpers in `backend/tests/utils/capabilities.py`.
