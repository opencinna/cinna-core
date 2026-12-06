# Addons tests

Covers the unified addons core (`docs/plans/unified_addons_plan.md`, K3 + K4):

- `addons_directory_test.py` — `GET /api/v1/addons/directory`: the union of
  catalog skills, marketplace skills/plugins and MCP directory entries,
  visibility per caller, ranking, filters, ETag / 304, policy.
- `mcp_directory_test.py` — `/api/v1/mcp-directory/*`: superuser-only CRUD,
  validation, ban / unban, and the opencinna import.
- `marketplace_access_test.py` — K5: marketplace access mode, per-entry
  allow / ban, visibility across discover, batch, archives and the directory,
  mode-switch counts, bulk allow. Related: `tests/api/server_config/addons_policy_test.py`
  (the four policy flags) and `tests/migrations/marketplace_access_test.py`.
- `capabilities_search_test.py`, `capability_proposals_test.py`,
  `capability_auto_install_test.py`, `capability_source_trust_test.py` —
  capability discovery (`docs/plans/capability_discovery_plan.md` §12): search
  ranking and visibility, the proposal state machine and its `[Cinna]`
  continuation, auto-install guards, trusted sources. Helpers live in
  `tests/utils/capabilities.py`; the env-side parity is
  `tests/unit/test_cinna_capabilities_parity.py`.
- `capability_knowledge_test.py`, `capability_agents_test.py` — phase 2
  (`docs/plans/capability_discovery_p2_plan.md` §12): knowledge and agent rows,
  `act` (`use_in_chat`, `delegate`, `install_agent`, agent `connect`) and their
  continuations. Knowledge articles go through the documented DB seam in
  `tests/utils/knowledge_article.py`, and `patched_query_embedding()` replaces
  the query embedding (no provider call; `fail=True` raises `EmbeddingError`).
  Delegate scenarios patch `InputTaskService.execute_task` so the task exists
  but its agent turn never starts.

## Conventions

- API-only, as `tests/README.md` requires. Catalog skills are published from a
  stubbed-environment agent (`tests/api/catalog/catalog_helpers.py`);
  marketplaces are synced against fixture repos (`tests/utils/llm_plugin.py`,
  `tests/utils/marketplace_skills.py`); git is never contacted.
- The opencinna index fetch is stubbed (`import_mcp_index` in
  `tests/utils/addons.py` patches `McpDirectoryService.fetch_index`); the
  network is never touched.
- `conftest.py` has the agent-environment stubs plus an autouse fixture that
  clears the directory's per-user index cache around each test. Tests never
  rely on its 60 s TTL: every write bumps `addons_directory_version`, which is
  part of the cache key, so a write changes the ETag at once.
- Capability installs and continuations run as collected background tasks.
  Drain them with `drain_with_stub()` (`tests/utils/capabilities.py`), never a
  bare `drain_tasks()`: a settled proposal posts a `[Cinna]` user message and
  starts the agent's next turn, which needs the agent-env connector stubbed.
  `recorded_proposal_events()` wraps `emit_event` rather than replacing it, so
  the STREAM_* handlers that start waiting installs still run.
