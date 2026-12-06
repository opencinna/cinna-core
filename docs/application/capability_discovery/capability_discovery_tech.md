# Capability Discovery - Technical Details

Business logic: [capability_discovery.md](capability_discovery.md).

## File Locations

**Backend**
- Models: `backend/app/models/addons/capabilities.py` (`CapabilityProposal`, `CapabilitySourceTrust`, wire models); `backend/app/models/addons/directory.py` (`AddonsPolicy.agent_proposals`); `backend/app/models/server_config/server_config.py` (`addons_agent_proposals`); `backend/app/models/events/event.py` (`EventType.CAPABILITY_PROPOSAL_UPDATED`)
- Services: `backend/app/services/addons/capability_search_service.py`, `capability_proposal_service.py`, `addon_install_service.py`; `addon_directory_service.py` (`rank_terms`, `source_id` on the index)
- Routes: `backend/app/api/routes/capabilities.py` (user), `backend/app/api/routes/capabilities_agent_tools.py` (environment)
- Migration: `backend/app/alembic/versions/*capability_discovery_proposals_and_*.py` (two tables plus the `server_config` column, server default `'auto_allowed'`, CHECK on the three values)
- Handlers registered in `backend/app/main.py` for `STREAM_COMPLETED`, `STREAM_ERROR`, `STREAM_INTERRUPTED` -> `CapabilityProposalService.handle_stream_ended`

**Environment template** (`backend/app/env-templates/app_core_base/core/`)
- `server/tools/cinna_capabilities_protocol.py` (client), `server/tools/cinna_tasks_claude.py` (`TOOLSETS` gains `capabilities`), `server/tools/mcp_bridge/cinna_server.py`, `server/adapters/{claude_code_sdk_adapter,opencode_sdk_adapter,tool_name_registry}.py`, `prompts/BUILDING_AGENT.md`
- Schema `docs/local_agent_kit/protocols/capabilities.schema.json`, listed in `PROTOCOL_FILES` (`backend/app/services/environments/platform_protocol_files.py`)

**Frontend**: `frontend/src/components/Chat/Capability*.tsx` and `useCapabilityProposalActions.ts`, `FinishSetupSlotRow.tsx`, `hooks/useOAuthPopup.ts`, `components/UserSettings/{TrustedSourcesCard,TrustedSourceRow,AllTrustedSourcesSheet}.tsx`, `components/Admin/AddonsPolicyCard.tsx`.

## Models

`capability_proposal`: `id`, `session_id` (CASCADE), `message_id` (the streaming agent row at propose time, SET NULL), `agent_id`, `user_id`, `ref` (`<source>:<id>`, max 160), `kind` (`plugin|skill|mcp`), `source_id`, `item` (JSON snapshot of the catalog item), `reason` (max 300, display only), `state`, `auto`, `refusal_code`, `progress` (JSON `[{step,status,detail?}]`), `signin` (JSON per open slot: `slot`, `type`, `credential_id`, `oauth_app`, `connected`), `outcome` (JSON: `link_id`, `installed_version`, `new_skills`, `credentials`, `auto_skipped`, ...), `error` (`{code,message}`), `continuation_message_id`, timestamps. Index `(session_id, created_at)`.

`capability_source_trust`: `user_id`, `agent_id` (nullable = all the user's agents; CASCADE), `source_id`, `source_name`, `created_at`; partial unique indexes per scope.

States: `refused, proposed, installing, needs_signin, ready, dismissed, failed, undone`. `CapabilityProposalPublic` adds server-computed `can_undo` and `can_remember_source`; clients gate the Undo and "Always install" actions on those only.

`ref` values: `core-catalog:<package id>`, `core-marketplace:<plugin id>`, `core-mcp-directory:<entry id>`. `source.id`: `marketplace:<uuid>`, `core-catalog`, `core-mcp-directory`; `source.trust`: `admin`, `catalog`, `public`. `AUTO_INSTALL_TRUSTS = frozenset({"admin"})` in `capability_proposal_service.py`.

## API

User routes (`CurrentUser`; a proposal or trust row of another user is 404):

| Method and path | Notes |
|---|---|
| `GET /api/v1/capabilities/search` | `q` (1..200), `kinds` (comma list), `agent_id` (owned, else 404), `runs_on=cloud|desktop`, `limit` (default 10, max 50). Returns `{data, count, policy}` |
| `GET /api/v1/capabilities/resolve` | `ref`, `agent_id?`, `runs_on?`; one row or 404 `{code:"not_found"}` (desktop re-resolution) |
| `GET /api/v1/capabilities/proposals?session_id=` | `{data, count}` oldest first; also expires stale installs |
| `GET /api/v1/capabilities/proposals/{id}` | one proposal |
| `POST .../{id}/install` | body `remember_source?: "agent"|"user"`; 202 + proposal. 422 `source_not_trustable`, 409 `item_changed` / `not_allowed` / `not_found` / `invalid_transition` |
| `POST .../{id}/dismiss`, `retry`, `skip-signin`, `refresh`, `undo` | from `proposed`, `failed`, `needs_signin`, `needs_signin`, `ready` (auto only) |
| `GET /api/v1/capabilities/trusted-sources` | `{data, count, policy}`, newest first; `?agent_id=` keeps that agent's rows plus the user-scope rows |
| `POST /api/v1/capabilities/trusted-sources` | body `{scope, agent_id?, source_id}`; 201 with the row, 200 when it already exists; 400 `source_not_trustable` (not a marketplace the caller sees), 403 policy not `auto_allowed`, 404 agent not the caller's. Desktop uses it for Cinna profiles |
| `DELETE /api/v1/capabilities/trusted-sources/{id}` | 204 |

Environment routes (`AgentEnvContextDep`, always HTTP 200, failures as `{error:{code,message}}`, `Cache-Control: no-store`; `invalid_session` unless the session belongs to that agent and owner):

| Method and path | Notes |
|---|---|
| `POST /api/v1/agent/capabilities/search` | `{session_id, q, kinds?, limit?}` -> `{data, count}` (no `policy`), always `runs_on=cloud` |
| `POST /api/v1/agent/capabilities/propose` | `{session_id, ref, reason}` -> `{status: proposed|auto_installing|refused, proposal_id, title?, version?, refusal?}` |

Event `capability_proposal_updated`, only from `CapabilityProposalService._emit`, to `proposal.user_id`, `model_id=proposal.id`, `meta.proposal` = `CapabilityProposalPublic`. Progress rides in it; there is no separate progress event.

## Service layer

- `CapabilitySearchService.search / resolve / find / rows_for / item_of`: filter by kind and `runs_on` (cloud keeps `ready` entries and MCP over `http|sse` with auth `none|oauth`), rank with `AddonDirectoryService.rank_terms` (per-token tiers, stopwords and tokens under 2 chars dropped; a one-token query ranks like `rank`), then `installed_state` and `actions` per row only when an agent is given.
- `CapabilityProposalService.propose`: locks the session row `FOR NO KEY UPDATE` so parallel proposes count the caps correctly; prechecks (`disabled`, `conversation_mode`, `limit`), resolve (`not_found`, `not_runnable`, `not_allowed`), `already_installed`, then `_auto_skip_reason` (first failing guard goes to `outcome.auto_skipped`: `policy|trust|kind|trust_row|components|mode|auto_limit`; MCP rows always report `trust`, since the trust guard runs before the kind guard and `kind` is unreachable for MCP today, kept as defence in depth; max `MAX_AUTO_PER_SESSION = 3`, `MAX_OPEN_PROPOSALS = 5`).
- Row lock rules: user actions use `_owned(lock=True)` then `_require(state)`; `_transition` is a no-op to the same state; `_post_continuation` writes the message and `continuation_message_id` in one commit (idempotent); `run_install` claims through `_lock_installing` (skip-locked, or waiting when started from a stream-end handler) and `_claim` (first real step `pending -> running` under the lock); `undo` re-locks after `uninstall` commits; `on_credential_connected` (called from `routes/oauth_credentials.py` after a credential connects, best-effort) locks each waiting proposal and re-checks; the MCP `oauth_callback` rechecks `needs_signin` proposals server-side the same way.
- Install steps: `wait_turn` (only when the session streams; resumes on `STREAM_COMPLETED`/`STREAM_ERROR`/`STREAM_INTERRUPTED` and also when the session's interaction status is cleared, i.e. a cancelled or torn-down stream), `link`, `credentials`, `env_sync`; MCP: `connect` (`MCPProviderService.connect_to_external`, `auth_mode` `none|oauth_dcr`). `AddonInstallService.finish_install` (credential sync then plugin sync, optional `on_step`) is shared with `routes/llm_plugins.py` and `routes/skills.py`; `AddonInstallService.uninstall` backs Undo.
- Continuation: `[Cinna] ` + text built from the item; metadata `{"system_notice": {"kind":"capability_proposal","proposal_id","state","title"}}`; `sent_to_agent_status="pending"`; `SessionService.initiate_stream` is always scheduled after the post (it queues behind the session lock while a stream runs; a pending row is not picked up on its own on web sessions). This mirrors `InputTaskService.deliver_feedback_to_source`.
- Env pickup: Claude Code rebuilds its plugin list from `settings.json` on every message; OpenCode restarts its per-mode server on a plugin config change, which is why installs wait for the turn end.

## Environment toolset

Tools `capabilities_search`, `capabilities_propose` (Claude Code `mcp__cinna__capabilities_*`, OpenCode `cinna_capabilities_*`), both pre-approved in `tool_name_registry.py`. Claude Code: `cinna_toolsets_for_mode` returns `("artifacts","capabilities"[,"api_requests"])` in building mode; the toolset is skipped with a warning when the schema is missing. OpenCode: `cinna_server._capabilities_offered()` is true only for `CINNA_OPENCODE_MODE == "building"`. Schema `capabilities/1` (`protocol_version` 1).

## Frontend

- `CapabilityProposalsProvider` (mounted by the session page): query `capabilityProposalsQueryKey(sessionId)` from `GET /capabilities/proposals`, kept live by `capability_proposal_updated` events.
- `CapabilityProposalBlock` (from `ToolCallBlock` for `capabilities_propose`) picks the proposal for the tool event: the k-th with `message_id == message.id` and the same `ref`, else the newest in the session with the same `ref` and `reason`, else a "Not recorded" row (a live message shows a skeleton). `StreamEventRenderer` computes k.
- `CapabilityCard`, `CapabilityCardDetails`, `CapabilityInstallButton` (split button with the "Always install from {source}" menu, shown by `can_remember_source`), `CapabilityProgress`, `CapabilitySignin` (uses `useOAuthPopup`), `useCapabilityProposalActions`. `MessageBubble` renders any user message with `system_notice` through `CapabilityNoticeLine`.
- `UserSettings/TrustedSourcesCard` sits in the Security tab group of `routes/_layout/settings.tsx`; `Admin/AddonsPolicyCard` holds the three-way select.

## Desktop contract

Cinna Desktop implements the same two tools against the user routes (`/capabilities/search` with `runs_on=desktop`, `/capabilities/resolve`); the exact payloads are in `docs/local_agent_kit/protocols/capabilities.schema.json` and the 1.36.0 and 1.36.1 entries of `docs/local_agent_kit/CHANGELOG.md`. Proposal installs and trusted sources are cloud-only.

## Tests

`backend/tests/api/addons/capabilities_search_test.py`, `capability_proposals_test.py`, `capability_auto_install_test.py`, `capability_source_trust_test.py`; `backend/tests/unit/test_cinna_capabilities_parity.py`; `frontend/tests/capabilityCard.test.mjs` (`npm run test:capability-card:ui`). Helpers in `backend/tests/utils/capabilities.py`.
