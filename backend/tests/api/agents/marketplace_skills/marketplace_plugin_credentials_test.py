"""Marketplace sync keeps a plugin's credential declarations (T4).

Plan: docs/plans/plugin_credential_slots_plan.md §2. A plugin declares slots in
``.cinna-plugin/plugin.json`` (``{"schema": 1, "credentials": [...]}``) and in
its skills' ``SKILL.md`` ``credentials:`` blocks. The analyser stores all of
them on ``components.credentials`` (plugin first, not deduped) with
``has_cinna_manifest`` and ``warnings``; an invalid manifest never fails the
entry. Git is stubbed (``sync_marketplace(populate=...)``); everything is read
through ``GET /llm-plugins/marketplaces/{id}/entries``.

Scenarios:
  1. One claude sync, one entry per case: manifest only, skill only, both with
     a duplicate, invalid JSON, ``schema: 2``, missing ``schema``, invalid
     skill block, no declarations.
  2. Re-sync with the manifest removed clears the plugin's slots.
  3. A skills-format entry carries its SKILL.md slots.
  4. An external entry analysed before this feature (no ``credentials`` key,
     sha unchanged) is re-queued by one sync and gains its slots.
  5. Plugin requirements (docs/plans/plugin-requirements.md §3.1, T2): an
     external row with a Cinna manifest but without ``repositories`` / ``mcp``
     is re-fetched by one sync (pinned sha and ref-tracking), then not again;
     a row without a Cinna manifest is never re-fetched for it.
"""
import json
import uuid

from fastapi.testclient import TestClient
from sqlmodel import Session

from tests.utils.llm_plugin import (
    claude_repo,
    create_marketplace,
    entries_by_name,
    list_marketplace_entries,
    make_components_pre_feature,
    make_components_pre_needs,
    stubbed_plugin_fetch,
    sync_marketplace,
)
from tests.utils.marketplace_skills import new_skills_marketplace

ODOO = "https://do.example.com"
#: Served slot keys an undeclared (non-api_token or plain) slot carries as null.
NO_SLOT_EXTRAS = {"auth": None, "fields": None}
GITHUB = "github.com/acme"


def _local_entry(name: str) -> dict:
    return {"name": name, "description": f"{name} plugin", "source": f"./plugins/{name}"}


def _cinna(*credentials: dict, schema=1) -> str:
    body: dict = {"credentials": list(credentials)}
    if schema is not None:
        body["schema"] = schema
    return json.dumps(body)


def _skill_md(name: str, credentials: list[dict] | None = None, raw_block: str | None = None) -> str:
    front = f"name: {name}\ndescription: Does {name} things.\n"
    if raw_block is not None:
        front += raw_block
    elif credentials:
        front += "credentials:\n"
        for c in credentials:
            front += f"  - slot: {c['slot']}\n    type: {c['type']}\n"
            if c.get("description"):
                front += f"    description: {c['description']}\n"
    return f"---\n{front}---\n\n# {name}\n\nStep one.\n"


def _rows(client, headers, mid) -> dict[str, dict]:
    return entries_by_name(list_marketplace_entries(client, headers, mid, limit=500))


def _codes(row: dict) -> list[str]:
    return [w["code"] for w in row["components"]["warnings"]]


def test_sync_keeps_plugin_and_skill_credential_declarations(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. Sync a claude marketplace with eight local entries (one per case)
    2. manifest-only / skill-only / both: slots stored with their sources,
       the duplicate kept twice (plugin first), has_cinna_manifest set
    3. invalid JSON / missing schema → cinna_manifest_invalid; schema 2 →
       cinna_manifest_schema_unsupported; all declare nothing, stay ready
    4. invalid skill block → skill_credentials_invalid, the skill still listed
    5. Re-sync with the manifest file removed → its slots are gone
    """
    su = superuser_token_headers
    odoo = {"slot": ODOO, "type": "oauth2_app", "description": "Renamed OAuth app"}
    gh = {"slot": GITHUB, "type": "api_token", "description": "GitHub token"}
    cmd = "# go\n"
    files = {
        # manifest only
        "plugins/mani/.cinna-plugin/plugin.json": _cinna(odoo, {**gh, "extra_key": 1}),
        "plugins/mani/commands/go.md": cmd,
        # skill only
        "plugins/skonly/skills/sales/SKILL.md": _skill_md("sales", [odoo]),
        # both, with a duplicate (the skill repeats the manifest's slot)
        "plugins/both/.cinna-plugin/plugin.json": _cinna(odoo),
        "plugins/both/skills/report/SKILL.md": _skill_md(
            "report", [{**odoo, "description": "From the skill"}, gh]
        ),
        # invalid manifest JSON
        "plugins/badjson/.cinna-plugin/plugin.json": "{not json",
        "plugins/badjson/commands/go.md": cmd,
        # newer schema
        "plugins/schema2/.cinna-plugin/plugin.json": _cinna(odoo, schema=2),
        "plugins/schema2/commands/go.md": cmd,
        # missing schema
        "plugins/noschema/.cinna-plugin/plugin.json": _cinna(odoo, schema=None),
        "plugins/noschema/commands/go.md": cmd,
        # invalid skill credentials block (slot with a space)
        "plugins/badskill/skills/broken/SKILL.md": _skill_md(
            "broken", raw_block="credentials:\n  - slot: not a uri\n    type: api_token\n"
        ),
        # nothing declared
        "plugins/plain/commands/go.md": cmd,
    }
    names = ["mani", "skonly", "both", "badjson", "schema2", "noschema", "badskill", "plain"]
    market = create_marketplace(
        client, su, url=f"https://github.com/example/creds-{uuid.uuid4().hex[:8]}.git"
    )

    # ── Phase 1: sync ─────────────────────────────────────────────────
    with stubbed_plugin_fetch({}):
        synced = sync_marketplace(
            client, su, market["id"],
            populate=claude_repo([_local_entry(n) for n in names], files),
            commit_hash="c0ffee000001",
        )
    assert synced["status"] == "connected", synced
    rows = _rows(client, su, market["id"])
    for name in names:
        assert rows[name]["snapshot_status"] == "ready", (name, rows[name])
        assert rows[name]["snapshot_reason"] is None, name

    # ── Phase 2: valid declarations ───────────────────────────────────
    mani = rows["mani"]["components"]
    assert mani["has_cinna_manifest"] is True
    assert mani["warnings"] == []
    assert mani["credentials"] == [
        {"slot": ODOO, "type": "oauth2_app", "description": "Renamed OAuth app", "source": "plugin", **NO_SLOT_EXTRAS},
        {"slot": GITHUB, "type": "api_token", "description": "GitHub token", "source": "plugin", **NO_SLOT_EXTRAS},
    ]

    skonly = rows["skonly"]["components"]
    assert skonly["has_cinna_manifest"] is False
    assert skonly["warnings"] == []
    assert [s["name"] for s in skonly["skills"]] == ["sales"]
    assert skonly["credentials"] == [
        {"slot": ODOO, "type": "oauth2_app", "description": "Renamed OAuth app", "source": "skill:sales", **NO_SLOT_EXTRAS},
    ]

    both = rows["both"]["components"]
    assert both["has_cinna_manifest"] is True
    assert both["credentials"] == [
        {"slot": ODOO, "type": "oauth2_app", "description": "Renamed OAuth app", "source": "plugin", **NO_SLOT_EXTRAS},
        {"slot": ODOO, "type": "oauth2_app", "description": "From the skill", "source": "skill:report", **NO_SLOT_EXTRAS},
        {"slot": GITHUB, "type": "api_token", "description": "GitHub token", "source": "skill:report", **NO_SLOT_EXTRAS},
    ]

    # ── Phase 3: invalid manifests declare nothing ────────────────────
    for name, code in (
        ("badjson", "cinna_manifest_invalid"),
        ("noschema", "cinna_manifest_invalid"),
        ("schema2", "cinna_manifest_schema_unsupported"),
    ):
        comps = rows[name]["components"]
        assert comps["credentials"] == [], name
        assert comps["has_cinna_manifest"] is True, name
        assert _codes(rows[name]) == [code], (name, comps["warnings"])
        assert comps["warnings"][0]["message"], name
        assert comps["commands"] == ["go"], name

    # ── Phase 4: invalid skill block keeps the skill ──────────────────
    badskill = rows["badskill"]["components"]
    assert [s["name"] for s in badskill["skills"]] == ["broken"]
    assert badskill["credentials"] == []
    assert _codes(rows["badskill"]) == ["skill_credentials_invalid"]
    assert "broken" in badskill["warnings"][0]["message"]

    plain = rows["plain"]["components"]
    assert plain["credentials"] == [] and plain["warnings"] == []
    assert plain["has_cinna_manifest"] is False

    # ── Phase 5: re-sync without the manifest clears the slots ────────
    files_v2 = {k: v for k, v in files.items() if k != "plugins/mani/.cinna-plugin/plugin.json"}
    with stubbed_plugin_fetch({}):
        sync_marketplace(
            client, su, market["id"],
            populate=claude_repo([_local_entry(n) for n in names], files_v2),
            commit_hash="c0ffee000002",
        )
    rows = _rows(client, su, market["id"])
    assert rows["mani"]["components"]["credentials"] == []
    assert rows["mani"]["components"]["has_cinna_manifest"] is False
    assert rows["both"]["components"]["credentials"][0]["source"] == "plugin"


def test_skills_format_entry_carries_its_skill_slots(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. A skills-format marketplace: one skill declaring two slots, one without
    2. The declaring entry's components carry both slots with source skill:<name>,
       has_cinna_manifest false and no warnings; the other carries none
    """
    su = superuser_token_headers

    def populate(root):
        for name, creds in (
            ("odoo-sales", [
                {"slot": ODOO, "type": "oauth2_app", "description": "Odoo"},
                {"slot": GITHUB, "type": "api_token"},
            ]),
            ("plain", None),
        ):
            folder = root / "skills" / name
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_text(_skill_md(name, creds), encoding="utf-8")

    market = new_skills_marketplace(client, su, populate)
    rows = _rows(client, su, market["id"])

    sales = rows["odoo-sales"]["components"]
    assert sales["credentials"] == [
        {"slot": ODOO, "type": "oauth2_app", "description": "Odoo", "source": "skill:odoo-sales", **NO_SLOT_EXTRAS},
        {"slot": GITHUB, "type": "api_token", "description": None, "source": "skill:odoo-sales", **NO_SLOT_EXTRAS},
    ]
    assert sales["has_cinna_manifest"] is False
    assert sales["warnings"] == []
    assert rows["plain"]["components"]["credentials"] == []


def test_pre_feature_external_entry_gains_its_slots_after_one_sync(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    1. An external entry (pinned sha) whose tree has a Cinna manifest syncs ready
       with its slots; a re-sync with the same sha does not fetch again
    2. Its components are rewritten to the pre-feature shape (DB seam)
    3. One sync re-queues it despite the unchanged sha; the inline worker pass
       fetches it again and restores credentials / has_cinna_manifest / warnings
    """
    su = superuser_token_headers
    ext_url = f"https://github.com/acme/ext-{uuid.uuid4().hex[:8]}.git"
    sha = "1" * 40
    entry = {
        "name": "ext",
        "description": "ext plugin",
        "source": {"source": "url", "url": ext_url, "sha": sha},
    }
    tree = {
        "commands/go.md": "# go\n",
        ".cinna-plugin/plugin.json": _cinna({"slot": ODOO, "type": "oauth2_app"}),
    }
    market = create_marketplace(
        client, su, url=f"https://github.com/example/pre-{uuid.uuid4().hex[:8]}.git"
    )
    expected = [{"slot": ODOO, "type": "oauth2_app", "description": None, "source": "plugin", **NO_SLOT_EXTRAS}]

    # ── Phase 1: first sync + an unchanged re-sync ────────────────────
    with stubbed_plugin_fetch({ext_url: tree}) as fetch:
        sync_marketplace(client, su, market["id"], populate=claude_repo([entry]))
        row = _rows(client, su, market["id"])["ext"]
        assert row["snapshot_status"] == "ready", row
        assert row["components"]["credentials"] == expected
        assert len(fetch.fetch_calls) == 1
        sync_marketplace(client, su, market["id"], populate=claude_repo([entry]))
        assert len(fetch.fetch_calls) == 1

    # ── Phase 2: pre-feature components ───────────────────────────────
    make_components_pre_feature(db, row["id"])
    comps = _rows(client, su, market["id"])["ext"]["components"]
    assert "credentials" not in comps or comps["credentials"] in (None, [])

    # ── Phase 3: one sync re-analyses it ──────────────────────────────
    with stubbed_plugin_fetch({ext_url: tree}) as fetch:
        sync_marketplace(client, su, market["id"], populate=claude_repo([entry]))
        assert len(fetch.fetch_calls) == 1
    row = _rows(client, su, market["id"])["ext"]
    assert row["snapshot_status"] == "ready"
    assert row["components"]["credentials"] == expected
    assert row["components"]["has_cinna_manifest"] is True
    assert row["components"]["warnings"] == []


def test_manifest_credentials_null_warns_and_absent_key_is_valid(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    su = superuser_token_headers
    cmd = "# go\n"
    files = {
        "plugins/nullcreds/.cinna-plugin/plugin.json": json.dumps(
            {"schema": 1, "credentials": None}
        ),
        "plugins/nullcreds/commands/go.md": cmd,
        "plugins/nokey/.cinna-plugin/plugin.json": json.dumps({"schema": 1}),
        "plugins/nokey/commands/go.md": cmd,
    }
    market = create_marketplace(
        client, su, url=f"https://github.com/example/null-{uuid.uuid4().hex[:8]}.git"
    )

    with stubbed_plugin_fetch({}):
        sync_marketplace(
            client, su, market["id"],
            populate=claude_repo([_local_entry("nullcreds"), _local_entry("nokey")], files),
        )
    rows = _rows(client, su, market["id"])

    assert rows["nullcreds"]["components"]["credentials"] == []
    assert rows["nullcreds"]["components"]["has_cinna_manifest"] is True
    assert _codes(rows["nullcreds"]) == ["cinna_manifest_invalid"]
    assert rows["nokey"]["components"]["credentials"] == []
    assert rows["nokey"]["components"]["has_cinna_manifest"] is True
    assert _codes(rows["nokey"]) == []


def _needs_manifest() -> str:
    return json.dumps(
        {
            "schema": 1,
            "repositories": [{"role": "specs", "url": "https://github.com/acme/specs"}],
        }
    )


def _external_entry(url: str, **source) -> dict:
    return {
        "name": "ext",
        "description": "ext plugin",
        "source": {"source": "url", "url": url, **source},
    }


def test_row_without_the_needs_keys_is_reanalysed_once_when_it_has_a_cinna_manifest(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    Pinned sha, Cinna manifest declaring a repository:
      1. First sync fetches once and stores the repository need; an unchanged
         re-sync does not fetch
      2. The row is rewritten without repositories / mcp (DB seam; credentials,
         has_cinna_manifest and warnings stay)
      3. One sync fetches it again and the need is back
      4. The next sync does not fetch again
    """
    su = superuser_token_headers
    ext_url = f"https://github.com/acme/needs-{uuid.uuid4().hex[:8]}.git"
    entry = _external_entry(ext_url, sha="2" * 40)
    tree = {"commands/go.md": "# go\n", ".cinna-plugin/plugin.json": _needs_manifest()}
    market = create_marketplace(
        client, su, url=f"https://github.com/example/needs-{uuid.uuid4().hex[:8]}.git"
    )
    expected = [
        {"role": "specs", "url": "https://github.com/acme/specs", "owner": None,
         "access": "read", "description": None}
    ]

    # ── Phase 1: first sync, unchanged re-sync ────────────────────────
    with stubbed_plugin_fetch({ext_url: tree}) as fetch:
        sync_marketplace(client, su, market["id"], populate=claude_repo([entry]))
        row = _rows(client, su, market["id"])["ext"]
        assert row["snapshot_status"] == "ready", row
        assert row["components"]["repositories"] == expected
        assert row["components"]["mcp"] == []
        sha_before = row["archive_sha256"]
        assert sha_before
        assert len(fetch.fetch_calls) == 1
        sync_marketplace(client, su, market["id"], populate=claude_repo([entry]))
        assert len(fetch.fetch_calls) == 1

    # ── Phase 2: pre-needs components ─────────────────────────────────
    make_components_pre_needs(db, row["id"])
    comps = _rows(client, su, market["id"])["ext"]["components"]
    assert comps["has_cinna_manifest"] is True
    assert comps["repositories"] == [] and comps["mcp"] == []  # model defaults

    # ── Phase 3: one sync re-fetches it ───────────────────────────────
    with stubbed_plugin_fetch({ext_url: tree}) as fetch:
        sync_marketplace(client, su, market["id"], populate=claude_repo([entry]))
        assert len(fetch.fetch_calls) == 1
        row = _rows(client, su, market["id"])["ext"]
        assert row["snapshot_status"] == "ready"
        assert row["components"]["repositories"] == expected
        assert row["archive_sha256"] == sha_before

        # ── Phase 4: and not again ────────────────────────────────────
        sync_marketplace(client, su, market["id"], populate=claude_repo([entry]))
        assert len(fetch.fetch_calls) == 1


def test_row_without_a_cinna_manifest_is_not_refetched_for_the_needs_keys(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """A tree with no .cinna-plugin/plugin.json has nothing to re-read: no fetch."""
    su = superuser_token_headers
    ext_url = f"https://github.com/acme/plain-{uuid.uuid4().hex[:8]}.git"
    entry = _external_entry(ext_url, sha="3" * 40)
    tree = {"commands/go.md": "# go\n"}
    market = create_marketplace(
        client, su, url=f"https://github.com/example/plain-{uuid.uuid4().hex[:8]}.git"
    )

    with stubbed_plugin_fetch({ext_url: tree}) as fetch:
        sync_marketplace(client, su, market["id"], populate=claude_repo([entry]))
        row = _rows(client, su, market["id"])["ext"]
        assert row["snapshot_status"] == "ready", row
        assert row["components"]["has_cinna_manifest"] is False
        assert len(fetch.fetch_calls) == 1

        make_components_pre_needs(db, row["id"])
        sync_marketplace(client, su, market["id"], populate=claude_repo([entry]))
        assert len(fetch.fetch_calls) == 1
        again = _rows(client, su, market["id"])["ext"]
        assert again["snapshot_status"] == "ready"
        assert again["components"]["repositories"] == []


def test_ref_tracking_row_without_the_needs_keys_is_refetched_once(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    Ref-tracking entry (no sha): the same remote commit is normally "unchanged"
    (ls-remote only). A row lacking the needs keys is fetched once, then settles.
    """
    su = superuser_token_headers
    ext_url = f"https://github.com/acme/track-{uuid.uuid4().hex[:8]}.git"
    entry = _external_entry(ext_url, ref="main")
    tree = {"commands/go.md": "# go\n", ".cinna-plugin/plugin.json": _needs_manifest()}
    market = create_marketplace(
        client, su, url=f"https://github.com/example/track-{uuid.uuid4().hex[:8]}.git"
    )

    with stubbed_plugin_fetch({ext_url: tree}, commits_by_url={ext_url: "a" * 40}) as fetch:
        sync_marketplace(client, su, market["id"], populate=claude_repo([entry]))
        row = _rows(client, su, market["id"])["ext"]
        assert row["snapshot_status"] == "ready", row
        assert len(row["components"]["repositories"]) == 1
        assert len(fetch.fetch_calls) == 1
        sync_marketplace(client, su, market["id"], populate=claude_repo([entry]))
        assert len(fetch.fetch_calls) == 1  # unchanged commit: no fetch

        make_components_pre_needs(db, row["id"])
        sync_marketplace(client, su, market["id"], populate=claude_repo([entry]))
        assert len(fetch.fetch_calls) == 2
        row = _rows(client, su, market["id"])["ext"]
        assert row["snapshot_status"] == "ready"
        assert len(row["components"]["repositories"]) == 1

        sync_marketplace(client, su, market["id"], populate=claude_repo([entry]))
        assert len(fetch.fetch_calls) == 2
