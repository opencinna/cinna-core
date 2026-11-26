# Catalog tests

Covers the one catalog of agents and skills (`docs/plans/catalog_unification_plan.md`,
phases C1–C5): the access model shared by agent bundles and skill packages, and
`/api/v1/catalog/items/...`.

## API-only

Everything goes through HTTP, as `tests/README.md` requires. Items are published
from real (stubbed-environment) agents: bundles through `POST /agents/{id}/publish`,
skill packages from a skill folder seeded in the agent's host-side workspace
(`tests/utils/skill_catalog.write_skill`). Grants are set with
`PUT /catalog/items/{uuid}/grants`; who sees what is read back from
`GET /catalog/`, `GET /bundles/{uuid}`, `GET /skills/catalog` and
`GET /skills/packages/{uuid}`.

The migration that converted the old grant rows is tested separately in
`tests/migrations/catalog_access_grants_test.py` (scratch DB, raw SQL seeds).

## Fixtures (`conftest.py`)

- Agent-environment stubs, as in `tests/api/agents/` and `tests/api/library/`.
- `skill_storage` (autouse): `SKILL_STORAGE_DIR` → tmp tree.
- `socket_stub`: captures Socket.IO emits; `catalog.granted` lands in the
  `user_<id>` room of each newly reached user.

`catalog_helpers.py` holds the domain's HTTP helpers (`make_person`,
`make_non_admin_superuser`, `publish_agent_bundle`, `publish_skill_package`,
`put_item_grants`, `user_grant` / `role_grant`, ...). Move them to
`tests/utils/catalog.py` once another domain needs them.

## Real git, honestly (from C2)

Desktop agents (C2) are bundles whose content store is a git repo. Those tests
run a real `git` subprocess against the app through
`tests/utils/git_http_bridge.py`: the bridge forwards each request (raw/chunked
body, headers) to the `TestClient`, git env comes from `GitClient`
(`tests/utils/catalog.py`: token via `http.extraHeader`, no prompt, no
credential helper, no global config). The git route's authorize step and
`DesktopAgentRevisions._record_push` open their own `Session(engine)` by
design; `conftest.py` patches both to a non-closing proxy of the test session
(`patch_git_path_sessions`, autouse) and points `GIT_STORAGE_DIR` at a tmp dir
(`git_storage`). A pushed tree must carry the agent's bound manifest id:
`write_agent_tree(path, manifest_id=item["desktop"]["manifest_id"])`.
`bind_cloud_install_seam` inserts an `AgentGitSource` row directly (Rule-1
exemption: cloud checkouts of core repos now answer `desktop_only`).

## Files (one scenario file per phase topic)

C1 — one access model:
- `catalog_access_test.py` — visibility × grant level × role matrix for bundles
  and skills, role grants (`admin` role ⇢ superuser), publish needs `edit`.
- `catalog_grants_test.py` — `GET/PUT /catalog/items/{uuid}/grants` gates,
  validation, full replace, `catalog.granted`, audit, and the old
  `/bundles/*/grants` and `/skills/packages/*/grants` routes.

C2 — desktop agents are bundles:
- `catalog_desktop_git_test.py` — real git round trip (v0+v2, Version N per
  push, notes = commit messages), non-ff/delete, auth + token kinds, access
  matrix over the wire, grants over real git, gzip body, `catalog.updated` +
  audit (moved from `tests/api/library/`).
- `catalog_desktop_push_policy_test.py` — one push per refusal sentence,
  including a changed manifest id.
- `catalog_desktop_agents_test.py` — `POST /catalog/desktop-agents`: create,
  validation, slug / manifest-id conflicts, minted `bundle_id`, grants.
- `catalog_desktop_only_guards_test.py` — every cloud path answers 409
  `desktop_only` for a desktop agent; old lists show cloud bundles only.
- `catalog_items_test.py` — `GET/PATCH/DELETE /catalog/items[/{uuid}]`:
  listing rules (P3/P4, `scope=all`), detail with revisions, management gates,
  delete guards ("1 person uses this…" / "N people use this…").
- `catalog_desktop_revisions_test.py` — each accepted share becomes a revision
  (notes, manifest projection, credential specs, skills summary).
- `catalog_desktop_user_delete_test.py` — deleting a desktop agent's creator
  (self or by a superuser) leaves the agent ownerless and managed by superusers.

C3 — unified listing, local installs, events:
- `catalog_local_installs_test.py` — `POST/DELETE /catalog/items/{uuid}/local-installs`:
  gate, validation, upsert (one row, version moves), per-device / per-host
  rows, idempotent own-rows-only delete, `cloud_only` 409, superuser gate,
  U7 (a skill reached through a usable desktop agent's latest pin), and the
  delete guard counting other people's local installs (agent and skill).
- `catalog_listing_matrix_test.py` — `GET /catalog/items` visibility × grants
  × roles across cloud bundle, desktop agent and skill; P4 with a role
  `edit` grant; `install_count` / `my_installs` across cloud + local
  (publisher excluded; `/skills/catalog` count agrees).
- `catalog_events_test.py` — `catalog.updated` audience per publish kind
  (cloud bundle, skill, desktop push): grant readers + cloud installers;
  local installers only while they still have access; no public fan-out.

C4 — skills from a desktop:
- `catalog_skill_upload_publish_test.py` — `POST /skills/packages/publish-preview`
  and multipart `POST /skills/packages/publish` (archives built in memory with
  `tarfile`): first publish by a plain user, version write-back visible in the
  downloaded archive (hash == `X-Content-SHA256`), credential slots →
  `provided_by='user'`, republish needs `edit` (`package_exists`,
  `skill_name_mismatch`, `use` 403), additive grants, `catalog.updated` /
  `catalog.granted`, content refusals, oversize (413 / 400) and every
  unsafe-archive shape.
- `catalog_skill_comaintainers_test.py` — co-maintainers (core C1): an editor
  shares from the latest base (base + `published_by` recorded), a stale base is
  409 `stale_base` with nothing written, no base is unchecked; two concurrent
  shares from one base (held at the publish lock's door by patching
  `_publish_lock_for`) → exactly one wins; a first share beside an editable
  same-name package is 409 `editable_package_exists` (invisible packages never
  named, `use` only → own package, `new_package: true`); preview `stale` /
  `editable_packages`; agent path records its base; listing
  `latest.content_hash` == the tree hash of the unpacked archive (agents `null`).
- `catalog_skill_download_via_agent_test.py` — U7 end to end over real git:
  `download`/`content`/`files` of a private skill open to a `use` holder of a
  desktop agent whose latest version pins that exact revision; other
  revisions, a removed pin and lost agent access answer 404; the skill's
  catalog item never opens this way.

Skill links:
- `catalog_skill_link_lookup_test.py` — `GET /skills/packages/by-package-id/{package_id}`:
  found (same body as the uuid route), not visible == missing (404
  `package_not_found`, same body), public opens it to a stranger, 401
  unauthenticated, 422 malformed, a well-formed `_` id 404s.

C5 — skill credentials for local installs:
- `catalog_skill_provision_local_test.py` — desktop publish with
  `meta.publisher_credentials` freezes `publisher` / `template` / `user`
  specs (unlisted slots stay `user`, bad choices 422
  `invalid_publisher_credential`, preview candidates);
  `POST .../revisions/{n}/provision-local` outcomes matrix, idempotency,
  404s, U7 caller, the share reaching `/external/credentials` (and nobody
  else's Desktop), consent withdrawn after publish; edge cases (pre-existing
  direct / `skill_install` / `bundle_install` share, editor republish) in
  separate `test_edge_*` tests.
- `catalog_skill_credential_revocation_test.py` — an owner's unshare
  (`DELETE /credentials/{id}/shares/{share_id}`) is final: provision-local
  answers `not_shareable` until the owner shares again (T4.8 (ii)); sharing
  off/on keeps individual revocations; a later version that stops providing
  the credential keeps the share; the owner's share list `agent_usages` /
  `local_skill_usages`; deletion impact's local-install counts and tier 2.
  Cloud installs after an unshare: `tests/api/agents/skill_credentials/` and
  `tests/api/agents/bundles_install/` (`*_revoked_share_test.py`).

User Groups (P2) — group principal on grants:
- `catalog_group_grants_test.py` — `{"group_id"}` principals on
  `PUT/GET /catalog/items/{uuid}/grants` (use/edit; `maintain` and unknown group
  422; name + `member_count`, people → groups → roles order); bundle, skill and
  desktop-agent members list / open / install / publish (`edit`) / git-read, a
  non-member gets 404, removal revokes at once while cloud installs stay; direct
  `use` + group `edit` = `edit`, revoking one keeps the other; `catalog.granted`
  reaches members. Groups are built with `tests/utils/user_group.py`.

Agent Details (`docs/plans/agent_details_plan.md` §8):
- `catalog_item_details_test.py` — `GET /catalog/items/{uuid}/details` for a
  cloud bundle: generated sections in C4 order with no prompt / schedule prompt
  / credential secret text; custom md/html from the publish snapshot (CSP
  normalisation); precedence and limits with the matching `publish_notices`
  sentences; `revision_number` pin; byte-identical 404s (no access, unknown
  uuid, unknown revision, skill); ETag / 304. Custom files are written into the
  publisher's host workspace (`tests/utils/skill_catalog.workspace_root`).
- `catalog_desktop_details_test.py` — a desktop version's Details read the
  full `cinna-agent.json` and `docs/` at its commit, over real git.
  Live-agent Details: `tests/api/agents/core/agents_details_test.py`.

Unit (no database): `tests/unit/test_push_policy_bound_manifest_id.py` (the
policy's bound manifest id), `tests/unit/test_desktop_bundle_id.py` (minting).

## Behaviour pinned here that is easy to get wrong

- A `use` grant counts only under `visibility='users'` while listed; `edit` and
  `maintain` count at any visibility and listing state.
- A delisted public item is never offered in a listing, superusers included;
  a superuser can still open it directly.
- The old per-kind grant lists show user grants without the publisher's own
  `maintain` row; co-maintainers appear with their `access`. Re-granting never
  downgrades.
- `catalog.updated` follows effective grants: a `use` grant is inert under
  `public`, so its holder stops hearing updates once an item goes public
  (public reach never fans out); `edit`/`maintain` holders and installers
  keep hearing them.
