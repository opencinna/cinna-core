"""Agent Details for a desktop agent version, over real git (plan §8, V5).

A desktop agent's version N is a commit in the core-hosted repo; Details read
the full ``cinna-agent.json`` and ``docs/`` blobs at that commit (contract
C3). Push helpers as in ``catalog_desktop_revisions_test.py``.

Scenario:
  1. Version 1 (no custom file): generated from the manifest — about,
     entrypoint (``docs/ENTRYPOINT_PROMPT.md``), example prompts, schedule
     name + cadence (never its prompt), MCP server names, webapp, handovers,
     release notes from the commit message; the workflow prompt never appears.
  2. Version 2 adds ``docs/AGENT_DETAILS.md`` → the latest is ``source=custom``
     at revision 2; ``revision_number=1`` still answers the generated summary.
  3. Version 3 adds an HTML page beside it → html, normalised, ``both_present``.
  4. A user without access → the catalog 404 body.
"""
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.api.catalog.catalog_helpers import make_person
from tests.utils.catalog import (
    GitClient,
    create_desktop_agent,
    get_item,
    manifest_id_of,
    repo_id_of,
    server_contract_version,
    write_agent_tree,
)

API = settings.API_V1_STR
CSP = (
    '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
    "style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; "
    "form-action 'none'\">"
)
VIEWPORT = '<meta name="viewport" content="width=device-width, initial-scale=1">'

SCHEDULE_PROMPT_SENTINEL = "SENTINEL-DESKTOP-SCHEDULE-5e6f"
WORKFLOW_SENTINEL = "SENTINEL-DESKTOP-WORKFLOW-8a9b"


def _manifest(item: dict) -> dict:
    major, minor, patch = server_contract_version()
    return {
        "id": manifest_id_of(item),
        "name": "Desktop Details Agent",
        "slug": item["name"],
        "description": "Reads the books on a laptop.",
        "contract_version": f"{major}.{minor}.{patch}",
        "example_prompts": ["Reconcile last month"],
        "schedules": [
            {
                "name": "Nightly reconcile",
                "cron_string": "30 2 * * *",
                "schedule_type": "static_prompt",
                "prompt": f"Reconcile everything. {SCHEDULE_PROMPT_SENTINEL}",
            },
            {
                "name": "Weekly audit",
                "cron_string": "0 3 * * 1",
                "schedule_type": "static_prompt",
                "prompt": "Audit.",
                "enabled": False,
            },
        ],
        "mcp_servers": [{"name": "ledger-mcp", "transport": "stdio", "command": "ledger"}],
        "features": {"webapp": True},
        "handovers": [{"target_slug": "accountant"}],
    }


def _token(person) -> str:
    return person.headers["Authorization"].removeprefix("Bearer ")


def _details(client, headers, item_uuid, *, revision_number=None, expected_status=200):
    params = {} if revision_number is None else {"revision_number": revision_number}
    r = client.get(
        f"{API}/catalog/items/{item_uuid}/details", headers=headers, params=params
    )
    assert r.status_code == expected_status, r.text
    return r


def test_desktop_versions_answer_their_own_commit(
    client: TestClient, superuser_token_headers: dict[str, str], bridge, tmp_path
) -> None:
    owner = make_person(client, superuser_token_headers)
    stranger = make_person(client, superuser_token_headers, developer=False)
    item = create_desktop_agent(client, owner.headers)
    git = GitClient(tmp_path, token=_token(owner))
    work = tmp_path / "work"
    assert git.clone(bridge.repo_url(repo_id_of(item)), work).ok

    # ── Phase 1: version 1, generated from the manifest ─────────────
    write_agent_tree(
        work,
        manifest=_manifest(item),
        files={
            "docs/ENTRYPOINT_PROMPT.md": "Tell me which month to reconcile.\n",
            "docs/WORKFLOW_PROMPT.md": f"Secret workflow. {WORKFLOW_SENTINEL}\n",
        },
    )
    git.commit_all(work, "First desktop share")
    assert git.push(work).ok
    assert get_item(client, owner.headers, item["uuid"])["latest"]["revision_number"] == 1

    v1 = _details(client, owner.headers, item["uuid"])
    body = v1.json()
    assert (body["source"], body["format"]) == ("generated", "markdown")
    assert body["revision_number"] == 1
    assert body["warnings"] == []
    assert body["content"] == body["generated"]["content"]
    md = body["content"]
    assert [line for line in md.splitlines() if line.startswith("## ")] == [
        "## About",
        "## How to start",
        "## Things you can ask",
        "## Runs on its own",
        "## Connects to",
        "## Also offers",
        "## What's new",
    ], md
    assert "> Tell me which month to reconcile." in md
    assert "- Reconcile last month" in md
    assert "**Nightly reconcile**: Daily at 02:30 UTC" in md
    assert "**Weekly audit** (paused):" in md
    assert "MCP server **ledger-mcp**" in md
    assert "- A web app" in md
    assert "- Hands over to: accountant" in md
    assert "First desktop share" in md
    assert SCHEDULE_PROMPT_SENTINEL not in v1.text
    assert WORKFLOW_SENTINEL not in v1.text
    assert v1.headers["etag"] == body["etag"]

    # ── Phase 2: version 2 carries a custom markdown page ───────────
    page = "# Desktop page\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
    (work / "docs" / "AGENT_DETAILS.md").write_text(page)
    git.commit_all(work, "Add a Details page")
    assert git.push(work).ok

    v2 = _details(client, owner.headers, item["uuid"]).json()
    assert (v2["source"], v2["format"], v2["content"]) == ("custom", "markdown", page)
    assert v2["revision_number"] == 2
    assert v2["warnings"] == []
    assert "## About" in v2["generated"]["content"]
    assert "Add a Details page" in v2["generated"]["content"]

    pinned = _details(client, owner.headers, item["uuid"], revision_number=1).json()
    assert pinned == body

    # ── Phase 3: version 3 adds an HTML page beside it ──────────────
    (work / "docs" / "AGENT_DETAILS.html").write_text("<html><body>D</body></html>")
    git.commit_all(work, "Add an HTML page")
    assert git.push(work).ok
    v3 = _details(client, owner.headers, item["uuid"]).json()
    assert (v3["source"], v3["format"]) == ("custom", "html")
    assert v3["warnings"] == ["both_present"]
    assert v3["revision_number"] == 3
    assert v3["content"] == (
        "<html><head>" + CSP + VIEWPORT + "</head><body>D</body></html>"
    )

    # ── Phase 4: no access → the catalog 404 body ───────────────────
    r = _details(client, stranger.headers, item["uuid"], expected_status=404)
    assert r.json() == {"detail": "Catalog item not found"}
    r = _details(client, owner.headers, item["uuid"], revision_number=4, expected_status=404)
    assert r.json() == {"detail": "Catalog item not found"}
