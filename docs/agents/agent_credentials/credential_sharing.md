# Credential Sharing

## Purpose

Enables users to share their credentials with other users, allowing recipients to use shared credentials in their agents without exposing the actual credential values (passwords, tokens, etc.). In the bundle/install system, credential sharing also covers two publisher-facing modes: full sharing (publisher's live credential passed to every installer) and template sharing (publisher ships non-private fields as defaults; the installer fills in the private ones).

## Core Concepts

- **Credential Share** - Association record granting a recipient read-only access to another user's credential
- **Shareable Credential** - A credential with `allow_sharing=true`, enabling the owner to share it directly
- **Template Credential** - A credential with `allow_template_sharing=true`; its non-private fields are copied as defaults for new installers, who must supply the private fields themselves
- **Share Recipient** - User who received a credential share; can link it to their own agents but cannot view credential values
- **Re-use inside bundles** - An owner switch (`allow_bundle_reuse`) on a shared **agent_api connection** that lets the people it is shared with embed it, as publisher-provided, in bundles and skills *they* publish. See [Re-use inside bundles](#re-use-inside-bundles-re-sharing)
- **Re-sharer** - A recipient who published a package that provides a connection they do not own; the installers of that package get shares whose `shared_by` is the re-sharer
- **Access Level** - Currently only `read` access; recipients can use but not modify or view sensitive data

## User Stories / Flows

### Sharing a Credential (direct / full sharing)

1. Credential owner enables sharing on a credential (`allow_sharing=true`)
2. Owner searches for the recipient by name or email in the inline user picker (the shared `UserAllowlistPicker`, same pill UX as MCP / identity / bundle-grant sharing) and selects them to share immediately; existing recipients appear as removable pills. The picker is backed by `GET /users/search`, a lightweight authenticated endpoint (id / email / full_name only) available to non-admin owners — not the admin-only `GET /users/`. Users the credential is already shared with are filtered out of the results.
3. Recipient sees credential in "Shared with Me" section of the Credentials page
4. Recipient can link shared credential to their agents via the Agent Credentials tab
5. Shared credential functions identically to owned credentials in agent environments

### Revoking Access

1. Owner revokes a specific share from the credential's sharing management panel
2. Alternatively, owner disables sharing entirely (`allow_sharing=false`)
3. Disabling sharing immediately revokes ALL existing shares (destructive, with confirmation). When the credential is publisher-provided (PBP) in published bundles, the disable-sharing dialog also surfaces the blast-radius data (same `GET /credentials/{id}/deletion-impact` cache as the delete dialog) so the publisher can see which bundles and installs will break before confirming.
4. Either way, revocation also **unlinks the credential from every agent the recipient owns** and re-syncs their running environments. A share is a right to use the credential, but the environment payload is built from `AgentCredentialLink` alone — leaving the link behind would keep a working secret inside the recipient's containers while the credential page said access was gone. The owner's own links are untouched.
5. **Owner removal is remembered.** `DELETE /credentials/{id}/shares/{share_id}` (any share source) records a row in `credential_share_revocation`. While it exists, `provision-local` answers `not_shareable` for that person and cloud bundle/skill installs treat the publisher credential as unavailable (`publisher_unavailable` / placeholder). Only the owner's direct re-share (`POST /credentials/{id}/shares`) clears it. Exception: if the person still holds a **group** share, `provision-local` answers `already_shared` (no row written) and a server install links through the group without writing a direct share; the link is dropped (placeholder on next provision) once the group path ends. Turning sharing off writes and clears no records; turning it on again lets `provision-local` share again for everyone except people removed one by one (known behaviour).
6. **A skill-installer share outlives the skill version.** A share created by `provision-local` (`skill_local_install`) stays while the credential allows sharing. It ends only when the owner turns sharing off or unshares that person. A later skill version that stops providing the credential does not revoke it. Core warns first (the unshare dialog and sharing-off confirm list the agents and skills, including skills on the person's own computer) but allows it.
7. Deleting a credential is **blast-radius-gated** (see Deletion Impact Gate below).

### Template Sharing (bundle context)

Template sharing is designed for bundle publishers who want to pre-configure part of a credential for every installer — for example, an Odoo credential where the server URL and database name are fixed for all users of the bundle, but each installer has their own `login` and `api_token`.

**Publisher setup:**

1. Publisher enables template sharing on a credential (`allow_template_sharing=true`)
2. Publisher marks specific `credential_data` field names as private via `template_private_fields` (e.g. `["login", "api_token"]` for an Odoo credential). Fields not in this list — such as `url` and `database_name` — are treated as the shared template payload
3. Publisher assigns this credential as `provided_by="template"` for the relevant bundle spec, either through the Credential provisioning panel on the Bundle tab or via inference (when `allow_sharing=false` and `allow_template_sharing=true`, inference yields `"template"`)
4. At publish time, `PublishService._template_payload_for` decrypts the credential, strips the private fields, and stores only the non-private values in `spec["template_data"]` within `required_credential_specs`. The `spec["template_private_fields"]` list is also stored so the install screen and runtime gate know which fields are missing

**Installer experience:**

1. The install screen labels the spec's accordion item with the field names the installer must supply (from `template_private_fields`)
2. On install, `InstallService._materialise_template_credential` creates a fresh `Credential` row owned by the installer:
   - `encrypted_data` is seeded from `template_data` (non-private values, pre-filled)
   - `is_placeholder=True` — the runtime gate keeps the install in `needs_setup` until private fields are supplied
   - `allow_sharing=False` and `allow_template_sharing=False` — the installer's copy is private; downstream re-sharing requires an explicit toggle
   - `template_private_fields` mirrored from the spec so the setup page can highlight empty fields
3. The installer is directed to `/agent/{id}/setup-credentials` — the setup page surfaces the credential via `GET /agents/{agent_id}/setup-credentials`, which returns `SetupCredentialSummary` items including:
   - `template_private_fields` — the list of fields to fill
   - `template_prefilled_data` — the non-private values already present, shown as read-only context
4. When the installer fills in the private fields via `PUT /agents/{agent_id}/setup-credentials/{credential_id}`, `CredentialsService.update_credential` runs a completeness check: if all required fields for the credential type now pass, `is_placeholder` is flipped to `False` (the same flip happens when the owner completes Google authorization for an OAuth placeholder in `handle_oauth_callback`). The runtime gate then re-runs; if the install is ready, `INSTALL_SETUP_COMPLETED` fires over WebSocket and the setup banner clears

**Secret files are never templated.** `file` is in `PublishService._TEMPLATE_FORCE_PRIVATE_TYPES` (and the frontend mirror): the whole `credential_data` is dropped, the installer uploads their own file, and only the name and notes travel. If linking an installer's own file credential (or a publisher one) would take the install over the 10 MiB per-agent secret-file total, the provisioner falls back to a placeholder instead of failing the install. See [Secret File Credentials](file_credentials.md).

**If the installer already owns a suitable credential:**

The installer can choose `mode="use_existing"` on the install form. `_setup_install_credentials` detects this and skips template materialisation — linking the existing credential directly. The credential may be owned, directly shared, or reachable through a user group share; a group-reachable one is linked rather than swapped for a placeholder.

## `service_uri` Slot ID and the Per-User Token Pattern

### What `service_uri` is

`service_uri` is a plaintext, non-secret **audience/slot identifier** stored on a `Credential` row. The publisher stamps the same `service_uri` value onto both the connection credential that all installers share and onto each per-user token credential they pre-share with individual installers. Because the credentials have different human names, the existing name-based matcher cannot link them automatically — `service_uri` solves this by giving the matcher a stable, name-independent slot to key on.

Format is an opaque publisher-chosen string. Convention is a URI-like discriminator, for example `agent-b://company-scope-token`. The value is never encrypted, never carries authority, and does not gate access — authority lives in the token value itself, validated server-side inside the producer agent.

**A catalog skill's credential slot is the same field.** A `SKILL.md` declares `credentials: [{slot, type}]`, and that `slot` **is** the `service_uri` the skill's scripts look the credential up by (`credentials.require_slot("<slot>")` in the container). A slot therefore behaves exactly like the publisher-stamped slot above: two skills declaring `erp-public-api` resolve to the same credential, and a user who has filled it once never fills it twice. See [Agent Skills](../agent_skills/agent_skills.md). For a skill, the slot is also **public** — it is the spec's name in an immutable revision every catalog viewer can read — which is another reason it must never carry a secret.

### Install-time Auto-Prefill Matcher — Full Precedence Order

`CredentialsService.find_match_for_spec` tries tiers in order and returns on the first hit:

| Tier | Name | What it matches | Notes |
|------|------|-----------------|-------|
| **0a** | `service_uri` — owned | Installer owns a credential where `type == spec.type AND service_uri == spec.service_uri` | Newest by `id desc` when multiple match |
| **0b** | `service_uri` — shared | A `CredentialShare` grants the installer access to a credential where `type == spec.type AND service_uri == spec.service_uri` | Newest by `id desc` when multiple match |
| **1** | Owned name + type | Case-insensitive `(lower(name), type)` match on owned credentials | |
| **2** | Shared name + type | Same match through `CredentialShare` | |
| **3** | Type-only fallback (PBU only) | Exactly one owned credential of the right type, any name | Not attempted for PBT specs |
| **PBT value anchor** | (PBT path) | Non-private field values equal `template_data` exactly | Runs after name tiers, only for PBT specs |

Tiers 0a and 0b short-circuit the entire chain — they win even over the PBT value-anchor check (OQ1 resolution). When `service_uri` is `NULL` or not set on the spec, Tiers 0a/0b are skipped entirely and the function is equivalent to pre-feature behavior (full backward compatibility, I5).

When two credentials collide at Tier 0a (an installer owns two credentials with the same `service_uri` and type), the most recently created one wins. The `service_uri` value should be unique per (user, slot) to avoid this.

**Tier 0 is also the only tier anything auto-links.** `CredentialsService.find_slot_match` is tiers 0a+0b extracted as their own callable, and it is what `CredentialProvisioner` uses when a catalog skill install resolves a slot: a slot hit is linked to the agent without asking, because the slot id is an exact statement of *which* credential is meant. The name and type-only tiers stay suggestion-only — they guess, and a guess belongs in a picker, not in a silent link. Placeholders are candidates for the slot tier on purpose: a placeholder an earlier install created for that slot is reused rather than duplicated.

### Two-Credential Bundle Pattern

A bundle that exposes a producer agent's per-user-scoped API ships **two** credentials:

1. **Connection credential** (`agent_api` type, `provided_by="publisher"` / PBP) — the narrowed proxy URL and a single shared token that all installers use. The publisher enables `allow_sharing=True`, and the bundle delivers it to every installer via the existing PBP flow. All installer traffic routes through the publisher's single producer environment. This credential carries **no** per-user authority.

2. **Per-user second token** (`api_token` type, `provided_by="user"` / PBU) — carries the specific company or scope the publisher has granted to that installer. The publisher pre-creates one per installer, stamps the same `service_uri` as the connection credential, and shares it to the correct user before the user installs. At install time the Tier 0b matcher finds the shared token and auto-suggests it — the experience is "install and it just works." Authority is validated server-side inside the producer agent; the platform proxy enforces `policy.yaml` method/rate constraints at the edge.

Revoking a user's access = revoking the `CredentialShare` for that user's second token. The connection credential's share is independent and is not affected. When a user has no second token (none pre-shared, or the share was revoked), the runtime gate leaves the install in `needs_setup` — no token, no access.

### Share-Before-Install Ordering Constraint

Auto-prefill runs **at install time** — the matcher queries the installer's accessible credentials at the moment `POST /catalog/{bundle_id}/install` is called. This means per-user credentials must be shared with the installer **before** they install the bundle. If the token is shared after the install, the install has already run the matcher and created a `needs_setup` placeholder for that spec. The user must then link the now-shared token manually from the agent's **Credentials tab** — there is no automatic re-match in the current implementation.

Recommended publisher workflow:
1. Pre-create each per-user second token with the correct `service_uri`.
2. Share each token to the intended installer's email via the Credential Sharing UI.
3. Only after sharing, notify the user to install the bundle (or publish/grant catalog access).

If a token is shared late, the fallback is: user opens the Credentials tab on the installed agent, finds the placeholder row marked "Setup needed", and uses the credential picker to switch it to the pre-shared token.

## Business Rules

### Sharing Modes Summary

| Mode | Flag(s) | `provided_by` | Installer receives |
|------|---------|---------------|-------------------|
| User provides | `allow_sharing=false`, `allow_template_sharing=false` | `"user"` | Empty placeholder to fill in |
| Full sharing | `allow_sharing=true` | `"publisher"` | Publisher's live credential via `CredentialShare` |
| Template sharing | `allow_template_sharing=true` | `"template"` | Fresh credential pre-filled with non-private fields; installer fills in private fields |
| Re-use by a recipient | owner's `allow_sharing` + `allow_bundle_reuse`, publisher holds a share | `"publisher"` (set by the re-sharer) | The owner's live connection via a `CredentialShare` made by the re-sharer (see below) |

A credential you do not own is **never** template-provided: only the owner may hand out a template, because its non-private values are copied into the revision. `provided_by="template"` on someone else's credential is rejected at publish.

The two flags can both be `true` simultaneously. `provided_by` resolution at publish time:

1. Publisher's per-spec override in `Agent.publish_settings.credential_overrides[<name>].provided_by` if present (`"user"`, `"publisher"`, or `"template"`)
2. Inference fallback: `allow_sharing=True` and the publisher may provide it (owns it, or [re-use applies](#re-use-inside-bundles-re-sharing)) → `"publisher"`; else `allow_template_sharing=True` → `"template"`; else `"user"`

Validation (enforced by `PublishService._validate_publisher_provides` before snapshot is written):
- A spec resolved as `"publisher"` requires `allow_sharing=True` on the underlying `Credential` row, and the publisher must own it or satisfy the re-use predicate; otherwise publish fails naming the owner ("... is owned by X and they have not allowed re-use inside bundles. Choose 'User provides', or ask X to allow re-use." / "... cannot be re-used inside bundles. Choose 'User provides'.")
- A spec resolved as `"template"` requires `allow_template_sharing=True` on the underlying `Credential` row

### Re-use inside bundles (re-sharing)

Scenario: S owns an agent API connection C and shares it with team admin T. With **Allow re-use inside bundles** on, T may embed C as "Embedded (shared)" in T's bundle or skill; T's team members who install it get C automatically while C stays owned, and revocable, by S.

**Who and what.** Only the owner toggles it (the Sharing card, after sharing is on). Only **agent_api connections** qualify (`BUNDLE_REUSABLE_TYPES`); issued/external keys and orphaned rows never do. Turning it on requires `allow_sharing`.

**Trust predicate** (`publisher_may_provide`, evaluated live at publish, install, update, preview and in the skill publish candidates): the publisher owns the credential, **or** sharing is on, re-use is on, the type qualifies and the publisher still holds an **owner-rooted** share (a direct share or a group share from the owner). A publisher who loses the right falls through to `publisher_unavailable` on the next install or update, exactly as when an owner turns sharing off.

**One level only.** Owner, re-sharer, installer. Someone who received the credential through a re-share has no owner-rooted share, so they cannot re-share it again.

**Provenance.** A share created while installing a re-sharer's package has `shared_by_user_id = <re-sharer>` (first-writer-wins is unchanged: an existing owner share is kept). The owner's share list shows those rows as "via <re-sharer> · Bundle|Skill <name>"; that name is computed on read (the bundle or skill package published by the re-sharer that the recipient installed and that links the credential), not stored.

**Release cascade.**
- Whenever a re-sharer loses their owner-rooted path (direct revoke, sharing off, group share revoked, member removed, group deleted) they lose the re-shares they made, and the people who held only those re-shares lose the credential: links are removed and environments re-synced. Recipients with another path keep theirs.
- The owner turning re-use off releases **all** re-shares; the re-sharers keep their own access.
- Turning **sharing off clears** `allow_bundle_reuse`; turning sharing back on does not restore it.
- Deleting a re-sharer's account releases their recipients (`shared_by_user_id` is `ON DELETE CASCADE`).
- Releasing writes no revocation row, so a later install or update re-adds the share once the right is back.
- A consumer **bundle install** that loses a publisher-provided credential this way (released re-share or an owner revoke) gets a placeholder for that slot, like an install-time degrade, instead of silently having nothing. Publisher working copies, skills and non-bundle agents are unaffected.
- **Bundle updates re-provision.** Applying a bundle update (manual or automatic) re-checks the trust predicate and revocations for the new revision: answered slots are kept, a placeholder is upgraded when the publisher may now provide it, otherwise one `publisher_unavailable` placeholder and the update reports `degraded`. Recovery after a lost share needs a new revision (apply-update is a no-op on the latest one). Git-source updates do not provision yet. See [Agent Bundles](../agent_bundles/agent_bundles.md#applying-an-update-install-owner).

**Revoking.** The owner removes any share (blocks every path). A re-sharer may remove the shares they made (`GET /credentials/{id}/reshares`, `DELETE .../shares/{share_id}`); that revocation blocks re-adding only **through that re-sharer**. An owner revocation overwrites a re-sharer's. The revoke route answers 404 (not found or wrong credential) and 403 (neither owner nor the share's re-sharer).

**Known limitation.** There is one revocation row per credential and user, so when a *second* re-sharer revokes a person who already has a revocation row from a first re-sharer, the second revocation is dropped and an install of the second re-sharer's package may share the credential again.

**What users see.**
- Owner, Sharing card: the **Allow re-use inside bundles** switch (confirm when people already hold re-shares), a Forward-glyph marker with tooltip on re-shared pills, and one extra sentence on the disable-sharing confirm; the usage lists show an origin badge (publisher) on other people's bundles and skills, without a link to them. The delete-credential dialog lists them the same way.
- Recipient, shared credential view: a "Re-use in bundles" fact ("Allowed" or "Not allowed by <owner>") in the credential information card, and a **Shared through your bundles** card (≤ 5 rows, hover "Remove access", Show all sheet) that appears once they have re-shared it.
- Publisher, Credential provisioning panel (agent's Bundle tab): "Embedded (shared)" is enabled only when the server says the publisher may provide it, with a muted reason otherwise, and a "Publishing will fail" warning when a stale explicit choice can no longer be published. The panel also shows before the first publish: choices are saved now and applied at the first publish.

### `provided_by` is frozen at publish — republish to change it

`provided_by` is snapshotted into the revision's `required_credential_specs` at publish time and is **immutable** for that revision. Installers read the snapshot verbatim. The Bundle tab's credential-provisioning panel, by contrast, recomputes `provided_by` **live** from the credential's current `allow_sharing` / override — so the instant the publisher toggles sharing, the panel shows the new mode even though no new revision exists yet.

This is the expected source of a publish-vs-live divergence: a publisher who enables sharing (or changes the override) **after** the last publish sees the panel say "Embedded (shared)" while installers still receive the previously published `"user"` spec. The platform surfaces this gap rather than silently mutating the revision: `GET /agents/{agent_id}/bundle-credential-drift` (publisher-install owner-only, 404 leak-safe) returns a per-credential `live_provided_by` vs `snapshot_provided_by` diff, and the provisioning panel renders an amber **"republish to apply"** hint on each drifted row. Republishing writes a fresh snapshot and clears the drift. Because the drift computation reuses the same `resolve_provided_by` (live) and `parse_credential_spec` (snapshot) as publish/install, the hint can never disagree with what installers actually receive.

`agent_api` connection credentials are the common trigger for this, because the "Connect Agent API" helper always creates them with `allow_sharing=False` and the publisher enables sharing afterwards. They can be `"publisher"` (PBP) or `"user"`, but never `"template"` — a connection has no user-fillable private fields, and the provisioning panel omits the Template option for `agent_api`.

### Direct Sharing States

| State | Description | Transitions |
|-------|-------------|-------------|
| `allow_sharing=false` | Credential cannot be directly shared | Enable sharing |
| `allow_sharing=true` | Credential can be shared with users | Share with user, Disable sharing |
| Shared | CredentialShare record exists for a recipient | Revoke share |

### Deletion Impact Gate

Deleting a service credential now goes through a graduated blast-radius check. Before performing the delete the service calls `get_deletion_impact`, which classifies the operation into one of three tiers:

| Tier | Condition | Outcome |
|------|-----------|---------|
| **0** (self-only) | No `CredentialShare` rows and no Tier 2 impact | Delete proceeds. UI lists affected own agents. |
| **1** (direct shares) | At least one `CredentialShare` exists and no Tier 2 impact | Delete proceeds with a warning: "N users will lose access immediately." |
| **2** (PBP in a published bundle or catalog skill, active installs) | Credential is publisher-provided in a published bundle AND has at least one active foreign install, **or** publisher-provided in one of the owner's published catalog skills AND at least one foreign agent links it and holds an install of that package | Non-forced `DELETE` returns **HTTP 409** with the structured `CredentialDeletionImpact` payload. The owner can pass `?force=true` to override. The UI shows affected bundles, skills and install counts, and a "Force delete & break installs" button. On force-delete, bundle requirements can become `publisher_broken` in `InstallReadinessGate`; a still-declared skill slot becomes an Addons `credential_missing` warning and does not by itself block the agent. |

Important scoping: `active_install_count` in the impact payload is restricted to installs of the PBP bundle(s). Direct-share recipients who have linked the same `Credential` row to their own agents are counted in `direct_share_count` (Tier 1), not `active_install_count`, so the two tiers cannot over-count each other.

PBT (template) installs materialise an independent copy of the credential owned by the installer — they are unaffected by deletion of the publisher's original row and do not count toward Tier 2.

**Catalog skills count the same way, with their own two fields.** `skill_pbp_usages` lists the owner's published skill packages whose frozen revision specs name this credential as publisher-provided (with the revision numbers), and `active_skill_install_count` counts the **distinct foreign agents** that link the credential *and* hold a catalog install of one of those **packages**. The install scoping matters for the same reason as the bundle half: a direct-share recipient who linked the credential is not an installer. Without this, deleting the connection behind a public skill would silently break every install of it — which is exactly the failure the gate exists to prevent. The delete dialog and the disable-sharing confirm both list the skills. Counting installs per package rather than per providing revision is deliberate: upgrading re-pins the link and provisions what a revision *added*, never releasing what it dropped, so an installer who moved on to a revision where the slot became user-provided still holds the share and the link — and still breaks when the credential goes.

**Bundle membership disclosure (all tiers / all modes).** In addition to the Tier-2 PBP block, `CredentialDeletionImpact` carries a `bundle_usages` field that lists every bundle whose publisher install links the credential, regardless of provisioning mode (`publisher`, `template`, or `user`). This field is purely informational — it does not affect the tier classification or block logic. The delete dialog always shows a "Used in bundles" section when `bundle_usages` is non-empty, so a credential that is template-provided (PBT) or user-provided (PBU) in a bundle, or publisher-provided with zero active installs, is now disclosed to the owner even when the deletion would otherwise proceed without a block. The `bundle_pbp_usages` field remains the subset that exclusively drives the Tier-2 block and install-count accounting.

**Local skill installs (Desktop).** `CredentialDeletionImpact` also carries `local_install_share_count`, `active_local_skill_install_count` and `local_install_skill_usages`. Delete is Tier 2 (409 unless `force`) when active local skill installs exist. The delete dialog adds a sentence naming them.

AI credentials (LLM provider keys) follow the same 409 / force pattern but have only **Tier 0** and **Tier 2**. Tier 2 for AI credentials means the credential is referenced by a published bundle as a publisher-provided AI credential (`publisher_ai_credential_conversation_id` / `publisher_ai_credential_building_id`). There is no Tier 1 (no direct AI credential shares). A forced delete nulls the FK via `ON DELETE SET NULL`, degrading the bundle back to "user provides". The force button reads "Force delete & degrade bundles".

### Constraints

- Cannot share credentials with `allow_sharing=false`
- Cannot share with yourself
- Cannot create duplicate shares (same credential + same user)
- Cannot share with non-existent users
- Disabling `allow_sharing` immediately revokes ALL existing shares
- Deleting a credential cascades to delete all shares (after passing the blast-radius gate described above)
- Private fields (from `template_private_fields`) are never stored in the bundle revision JSON; `PublishService._template_payload_for` strips them before writing `template_data` to the manifest

### Access Model

- **Owner** - Full control: view/edit/delete credential, manage shares, see credential values
- **Recipient (full share)** - Read-only: view metadata, link to own agents, use in environments; cannot see values, edit, or delete
- **Recipient (template share)** - Owns their own credential row pre-seeded with non-private values; can fill in their private fields and modify their copy; publisher's actual private values are never exposed
- Credential values (`encrypted_data`) are never exposed to share recipients in either mode
- Revoking a direct share immediately removes the recipient's access, unlinks the credential from their agents and re-syncs those environments, so the value leaves their containers too; template materialised rows are independent copies and are unaffected by the publisher revoking template sharing after install
- A recipient whose share is restored must re-link the credential on their agents' Credentials tab — the link is not remembered across a revocation. For catalog skills, uninstalling and installing again also runs provisioning; installing an already-installed package is refused, and upgrading does not repair an unchanged slot because it provisions only newly added slots.

### Role Gating

- The Sharing card on the credential detail page (sharing toggle, share dialog, shares list) is hidden for `agent-user` accounts — they don't share their credentials with anyone. The card is rendered only for `agent-developer` and `admin` owners. See [User Roles](../../application/user_roles/user_roles.md) for the role model.

## Credentials Page: Filter Tabs and Category Assignment

The `/credentials` page is a table (the manage-list pattern, `DataTable`) organised by a segmented control with per-section counts: **My Credentials** (default), **Automatic Credentials**, **Bundle Credentials**, and **Issued Credentials**. The last is not a credential category: it is the issuer's view of the access tokens you issued for your agents, described in [Issued Credentials](#issued-credentials-issued) below. The old stacked "My Credentials / Automatic Credentials / Shared with Me" sections are replaced by this single control.

The table has two content columns plus a row menu (Copy ID; Delete on owned rows): Name (type glyph, name, key-status badge, OAuth state badge (Not connected / Reconnect required / App disabled; none when connected), incomplete and bundle icons) and a right-aligned badge cluster — a type badge, a share count and an agent count. Each count badge opens a popover (on hover, click, keyboard or tap) that loads its details lazily: shares from `GET /credentials/{id}/shares`, agents from the deletion-impact `affected_own_agents` on owned rows ("Used by N of your agents" on rows shared with you; a shared row's share badge shows the owner). Each list shows 5 names, then "and N more". Below 1024 px only the type badge shows. The column header row is visually hidden (kept for screen readers). Clicking a row opens `/credential/$id`. A search box filters by name, notes, type and owner; paging is client-side at 30 rows per page; loading, error, empty and no-match states are shown in place of the table. The owned list is fetched in full (all pages), no longer capped at 100.

Tab membership is driven by a server-computed `category` field (`"mine"` | `"automatic"` | `"bundle"`) returned on every `CredentialPublic` and `SharedCredentialPublic` response. The frontend filters the merged owned+shared list purely on this field — no client-side re-derivation.

### Issued Credentials (`#issued`)

The section lists every access token you issued for your agents, one row each, never the token value. Three kinds: **API keys** (Agent REST API keys given to *other* people; a key issued to yourself is your own credential and is left out; see [Agent REST API — Issued Keys](../agent_api/agent_api.md#issued-keys)), **A2A tokens** (see [A2A Access Tokens](../../application/a2a_integration/a2a_access_tokens/a2a_access_tokens.md)) and **ACP tokens** (see [ACP Integration](../../application/acp_integration/acp_integration.md)).

- **Columns of meaning.** Kind, label, agent, holder (a person for an API key; "External client" for A2A and ACP tokens, "Deleted user" if the account is gone), a normalized status, created, expires and last used. Rows are ordered by agent name (removed agents last), kind, holder, newest first.
- **Status** is one vocabulary across the kinds: active, paused, expired, revoked, agent removed. The last three are ended and hidden by default. An ACP token reads *paused* when its connector is inactive or the connection would currently be rejected (agent or owner inactive, or a building-mode connector whose owner is no longer a developer). A2A tokens and ACP tokens cascade away with their agent, so only API keys can show *agent removed*.
- **Filters menu.** Two radio groups: **Show** (Live only / With ended) and **Type** (All types / API keys / A2A tokens / ACP tokens). The workspace filter applies to the agent's workspace; rows whose agent was deleted drop out while it is active.
- **Row actions.** Each row has a ⋯ row actions menu (`RowActionsMenu`, like the other credential rows): **Open in agent** (only when the row has an agent; opens its integrations tab), **Copy ID** (always), then a separator and a destructive **Revoke API key** / **Revoke A2A token** / **Revoke ACP token** (live rows with an agent only; confirmed). A spinner replaces the menu while a revoke runs. Revoke calls each kind's existing revoke route, so permissions are unchanged.

### Categorization rules

The single source of truth is `CredentialsService.classify_credential_category(*, is_owned, credential_type, share_source, mcp_auth_mode=None)`:

| Credential | Rule | Tab |
|-----------|------|-----|
| Owned, type `agent_api`, `AgentApiToken.kind != "external"` (a **connection**, or legacy/no bound token) | Auto-created by "Connect Agent API" → automatic | **Automatic Credentials** |
| Owned, type `agent_api`, `AgentApiToken.kind == "external"` | **Issued key** (owned by its recipient) → mine | **My Credentials** |
| Owned, type `mcp_provider`, `mcp_auth_mode == "agent2agent"` | Auto-managed pair → automatic | **Automatic Credentials** |
| Owned, type `mcp_provider`, external (`none` / `fixed_token` / `oauth_dcr` / NULL) | Manually managed → mine | **My Credentials** |
| Owned, any other type | | **My Credentials** |
| Shared (received), `share.source == "bundle_install"` | Bundle-installed → bundle | **Bundle Credentials** |
| Shared (received), `share.source in ("skill_install", "skill_local_install")` | Shared **for** the installer by adding a catalog skill, not by any hand action → automatic | **Automatic Credentials** |
| Shared (received), `share.source ∈ {"direct", NULL}` | NULL is read as "direct" | **My Credentials** |

A received share is categorised by its **provenance alone**, never by its type. The `skill_install` row is the one deliberate exception to "shared credentials are never automatic": nobody asked for it, the install created it, and it sits with the other connection records the platform made on the user's behalf — the same place a user goes looking for "things my agents got by themselves".

`agent_api` **connection** credentials and **agent2agent** `mcp_provider` credentials are always owned (a shared `agent_api` connection still belongs to the recipient as an owned credential after connect); they appear under Automatic Credentials regardless of whether they are shared further. An **external** `mcp_provider` server, and an `agent_api` **issued key**, are manually/hand-issued credentials and appear under My Credentials instead — the same automatic-vs-manual split applied to two different credential types. The `mcp_auth_mode` discriminator is a cheap non-secret column on `Credential` (mirrored out of the encrypted blob); the `agent_api` split instead requires one batched lookup of the bound `AgentApiToken.kind` (`AgentApiTokenService.get_kinds_by_credential`) since `kind` lives on a separate table, not on `Credential` itself. Either way the classifier never decrypts `credential_data` to decide the tab.

**Connection scopes travel with the shared connection.** A shareable `agent_api` connection can carry scopes its producer's owner picked; every holder (direct or group recipient, bundle installer, the owner's own agents) calls with the caller's grant plus those scopes. Recipients see them read-only in a **Connection scopes** card, from `agent_api_connection_scopes` on `SharedCredentialPublic` / `CredentialPublic`; `GET /credentials/{id}/agent-api-connection` stays owner-only. Only the producer owner (or a superuser) changes them, and a recipient who tries gets `403 not_owner`. A broad scope on a shared connection widens access for everyone who holds it, installers included. See [Agent REST API, Connection scopes](../agent_api/agent_api.md#connection-scopes).

An `agent_api` **issued key** is **owned by the person it was issued to, never by the issuer, and is never shareable**: `allow_sharing` is forced `False` at creation (and rejected on any later attempt via `assert_sharing_allowed`) — sharing an identity-bound key would mean "here, act as user X"; cross-user access to a producer is given by issuing that person their own key (plus the `agent_api_access_grant` scope grant), not by credential sharing. An issued key syncs into `credentials.json` only for environments whose agent owner is its recipient (`CredentialsService._shape_agent_api_keys_for_env`); a non-active key ships token-less with `unavailable_reason` / `key_status`. The producer owner's `agent_api` **connection** Sharing card shows a hint naming both paths: share the connection (with bundle re-use allowed) so other people's agents and published bundles can call the producer, or give one person a key from the producer's "Give API access" card for their own code. See [Agent REST API — Issued Keys](../agent_api/agent_api.md#issued-keys) for the full model.

### URL hash navigation

The active tab is reflected in the URL hash: `#my`, `#automatic`, `#bundle`, or `#issued`. Absent or unknown hash defaults to My Credentials. Changing tabs updates the hash; back/forward navigation restores the tab.

## `CredentialShare.source` Provenance Marker

A nullable `source` column (`varchar(20)`) on the `credential_shares` table records **how** a share was created:

| Value | Meaning |
|-------|---------|
| `"direct"` | Created by the owner explicitly sharing with a specific user |
| `"bundle_install"` | Created automatically when an installer installed a bundle that provides this credential (PBP flow). `shared_by` is the bundle's publisher: the owner, or a re-sharer |
| `"skill_install"` | Created automatically when an installer added a catalog **skill** whose revision provides this credential |
| `"skill_local_install"` | Created by `POST /skills/packages/{uuid}/revisions/{n}/provision-local` when a catalog skill is installed on a Desktop (no agent, no link). Category **automatic**; the one automatic source Desktop may copy. An existing `skill_install` share is promoted to it (the single exception to first-writer-wins); a `bundle_install` share is never touched |
| `NULL` | Legacy row (pre-feature); read as `"direct"` everywhere |

The value is **stamped at creation time, never updated after the fact**. Two code paths stamp it:

- `CredentialShareService.share_credential(...)` — the direct-sharing path — stamps `source="direct"`.
- `CredentialProvisioner._share_and_link_publisher_credential(...)` — the one install-time writer for both bundles and skills — stamps the share source its policy carries (`"bundle_install"` or `"skill_install"`) on **insert only** (see first-writer-wins below).

**First-writer-wins re-install rule:** if a `CredentialShare` row already exists (because the owner previously shared the credential directly with this user, OR because the bundle was already installed), the insert is skipped and the existing `source` is never overwritten. This means:
- A pre-existing `source="direct"` share survives a later bundle install unchanged → the credential stays in **My Credentials** for that recipient.
- A pre-existing `source="bundle_install"` row is unaffected by a subsequent direct share (the unique constraint prevents a second row; the owner would need to revoke the bundle share first).

**Publisher workflow implication:** the publisher maintains a **single who-can-install list** (the `CredentialShare` table). Installing the bundle auto-adds the installer to that list with `source="bundle_install"`. There is no separate "directly shared" list to maintain — the provenance marker is the only difference between the two kinds of share.

## Architecture Overview

```
Direct / Full Sharing:
Owner enables sharing → Shares credential by recipient email
         │
         └→ CredentialShare record created (source="direct")
                    │
                    ├→ Recipient sees credential in "My Credentials" tab
                    ├→ Recipient links shared credential to their agents
                    └→ Agent environments receive shared credential data (same as owned)

Owner revokes share → CredentialShare record deleted → recipient's AgentCredentialLink rows deleted → their running envs re-synced without it

Bundle Install (PBP):
Installer installs bundle with publisher-provided credential
         │
         └→ _try_link_publisher_credential (insert path only)
                    │
                    └→ CredentialShare created (source="bundle_install")  [idempotent]
                                │
                                └→ Recipient sees credential in "Bundle Credentials" tab

Template Sharing (bundle context):
Publisher sets allow_template_sharing=true + marks private fields
         │
         └→ Publish → template_data (non-private) written to revision spec
                    │
                    └→ Install → _materialise_template_credential
                                  │
                                  ├→ Fresh Credential row (installer-owned, is_placeholder=True)
                                  ├→ encrypted_data seeded from template_data
                                  └→ Installer fills private fields on setup page
                                            │
                                            └→ is_placeholder flips False when complete
                                               → INSTALL_SETUP_COMPLETED event
```

## Integration Points

- [Agent Credentials](agent_credentials.md) - Shared and template-materialised credentials link to agents and sync to environments identically to owned credentials
- [Agent REST API](../agent_api/agent_api.md#re-sharing-a-connection-through-a-bundle) - Connections are the only re-usable type; re-use is how a team admin hands a producer's connection to a team
- [User Groups](../../application/user_groups/user_groups.md) - A group loss (share revoked, member removed, group deleted) also releases the re-shares the lost member made
- [Agent Bundles & Installs](../agent_bundles/agent_bundles.md) - `required_credential_specs` in a bundle revision drives install-time credential handling for all three modes (`provided_by`: `"user"`, `"publisher"`, `"template"`); template specs carry `template_data` and `template_private_fields`
- [User Workspaces](../../application/user_workspaces/user_workspaces.md) - Credentials exist within workspace context
- [Desktop Credential Delivery](../../application/desktop_credentials/desktop_credentials.md) - A recipient's Desktop can only copy a shared credential once the owner has separately turned on local-use consent (`allow_local_use`); the switch is shown only for locally-compatible credential types

## Sharing with a Group

An owner can share a credential with a [user group](../../application/user_groups/user_groups.md) instead of (or besides) individual people.

1. In the credential's sharing section the owner picks a group (the picker's groups mode, backed by `GET /user-groups/search`). The share row is a `credential_group_share`, a separate table from `credential_shares`.
2. Every current and future member can link the credential to their agents, read-only, exactly like a direct recipient. Recipient lists mark such users "via group"; the owner's list shows group rows with the member count.
3. The credential must still allow sharing (`allow_sharing`); sharing off removes group shares as it removes direct ones.

Rules:

- **Access is lost only when no share path remains.** On revoking a group share, removing a member or deleting a group, links are deleted and environments re-synced only for users with no remaining path (owner, direct share, any other group share). This also fixes revoking a direct share while a group still covers the user.
- **Group shares write no revocation records.** `credential_share_revocation`, the provisioner, provision-local, the D15 claim rule and `CredentialShare.source` stay per-person and never see group shares; a group share is always the owner's explicit, direct-like share.
- **Desktop:** a group share counts as a direct share for local copy; it still needs `allow_local_use`, and a copied value is not recalled.
- **Superuser** can revoke any single group share from the group page.
- Owned credentials report `group_share_count` next to `share_count`.

## Changelog

- 2026-11-17: shared `agent_api` connections carry owner-chosen connection scopes that every holder's calls hold; recipients see them read-only (`agent_api_connection_scopes`).

- 2026-11-17: the account CLI credential list (`GET /cli/account/credentials`) also lists credentials shared with you, directly or through a group, read-only (update/delete answer 403 `not_owner`; linking to your own agent works). See [Account CLI Workspace](../../application/cinna_cli_integration/account_cli_workspace.md).
- 2026-11-17: **Issued Credentials** section (`#issued`) on `/credentials`, listing API keys, A2A tokens and ACP tokens you issued (`GET /credentials/issued`); the New credential picker offers a shareable "Agent API connection" whose credential page is where sharing and re-use are turned on.
- 2026-11-12: **Allow re-use inside bundles** (`allow_bundle_reuse`, agent_api connections): a recipient can provide a shared connection from their own bundle or skill; re-share provenance, release cascade, re-sharer revoke; a credential you do not own is never template-provided.

- Credentials can be shared with user groups (`credential_group_share`); unlink narrows to users without any remaining path.

- Owner removal of a share is recorded in `credential_share_revocation`; a skill-installer share persists across skill versions; share and deletion-impact payloads list agent and local-skill usages; delete is Tier 2 for active local skill installs.
- `/credentials` list moved from a card grid to a searchable, paged table with a counted segmented section control; editing happens on the credential page (`/credential/$id`).
- 2026-11-12: bundle updates re-run credential provisioning; a released re-share or owner revoke leaves a bundle install with a placeholder for the lost slot.
