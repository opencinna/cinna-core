"""Agent Details for a cloud catalog agent: ``GET /catalog/items/{uuid}/details``.

Plan ``docs/plans/agent_details_plan.md`` §8 (V1–V4); contract C1–C4.

Scenarios:
  1. V1 — generated summary of a published cloud bundle: C4 sections in order,
     empty sections left out, no workflow / refiner / router / schedule prompt
     text, credential label keys only (no secret), ``revision_number`` = the
     latest, ``content == generated.content``.
  2. V2 — a custom ``docs/AGENT_DETAILS.md`` and then ``.html`` in the
     publisher workspace, published → ``source=custom``; HTML carries the CSP
     meta as the first child of ``<head>``; ``generated`` still present; a
     ``revision_number`` pin returns the older version's document.
  3. V3 — precedence and limits through publish: both files → html +
     ``both_present`` and the matching ``publish_notices`` sentence; an
     over-cap html beside a markdown file → md + ``too_large``; an over-cap
     html alone → generated; non-UTF-8 → ``invalid_encoding``; whitespace-only
     → absent, no warning, no notice.
  4. V4 — access: a ``use`` grantee reads the same body (same ETag) as the
     publisher; a user without ``use``, an unknown uuid, an unknown revision and
     a skill item all answer a byte-identical 404; ``revision_number=0`` → 422.
  5. ETag: header == body ``etag``, ``Cache-Control: private, no-cache``; a
     matching ``If-None-Match`` (alone or in a comma list) → 304 with an empty
     body; a stale tag → 200; a new publish moves the ETag.
"""

import uuid

from fastapi.testclient import TestClient

from app.core.config import settings
from tests.api.catalog.catalog_helpers import (
    make_person,
    publish_skill_package,
    put_item_grants,
    set_bundle_visibility,
    user_grant,
)
from tests.utils.agent import update_agent
from tests.utils.background_tasks import drain_tasks
from tests.utils.bundle import (
    create_bundle_credential,
    link_bundle_credential_to_agent,
    publish_bundle_revision,
)
from tests.utils.schedule import create_schedule
from tests.utils.skill_catalog import make_agent_with_env, workspace_root, write_skill

API = settings.API_V1_STR

CSP = (
    '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
    "style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; "
    "form-action 'none'\">"
)
VIEWPORT = '<meta name="viewport" content="width=device-width, initial-scale=1">'
CAP = 1_048_576
NOT_FOUND = {"detail": "Catalog item not found"}

HTML_PATH = "docs/AGENT_DETAILS.html"
MD_PATH = "docs/AGENT_DETAILS.md"

# Sentinels that must never appear in any Details answer.
WORKFLOW_SENTINEL = "SENTINEL-WORKFLOW-7f3a"
REFINER_SENTINEL = "SENTINEL-REFINER-91bc"
ROUTER_SENTINEL = "SENTINEL-ROUTER-44de"
SCHEDULE_SENTINEL = "SENTINEL-SCHEDULE-PROMPT-0a1b"
SCHEDULE_DESC_SENTINEL = "SENTINEL-SCHEDULE-DESC-2c3d"
CREDENTIAL_SECRET = "test-token-value"


# ── Helpers ──────────────────────────────────────────────────────────────


def _details(
    client: TestClient,
    headers: dict[str, str],
    item_uuid: str,
    *,
    revision_number: int | None = None,
    if_none_match: str | None = None,
    expected_status: int = 200,
):
    params = {} if revision_number is None else {"revision_number": revision_number}
    h = dict(headers)
    if if_none_match is not None:
        h["If-None-Match"] = if_none_match
    r = client.get(f"{API}/catalog/items/{item_uuid}/details", headers=h, params=params)
    assert r.status_code == expected_status, (
        f"details: expected {expected_status}, got {r.status_code}: {r.text}"
    )
    return r


def _write(env_id: str, rel: str, content: bytes | str) -> None:
    path = workspace_root(env_id) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())


def _remove(env_id: str, *rels: str) -> None:
    for rel in rels:
        (workspace_root(env_id) / rel).unlink(missing_ok=True)


def _publish(
    client: TestClient, headers: dict[str, str], agent_id: str, notes: str
) -> dict:
    return publish_bundle_revision(client, headers, agent_id, notes=notes)


def _bundle_uuid(client: TestClient, headers: dict[str, str], agent_id: str) -> str:
    r = client.get(f"{API}/agents/{agent_id}", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["bundle_uuid"], r.json()
    return r.json()["bundle_uuid"]


def _headings(markdown: str) -> list[str]:
    return [line for line in markdown.splitlines() if line.startswith("## ")]


def _assert_shape(body: dict) -> None:
    assert set(body) == {
        "source",
        "format",
        "content",
        "generated",
        "warnings",
        "revision_number",
        "etag",
    }
    assert body["generated"]["format"] == "markdown"
    assert body["generated"]["content"]
    assert body["etag"].startswith('"sha256-') and body["etag"].endswith('"')


# ── Scenario 1: generated summary ────────────────────────────────────────


def test_generated_summary_of_a_published_cloud_bundle(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    V1:
      1. A publisher agent with description, entrypoint, example prompts,
         workflow / refiner / router prompts, a schedule with a prompt, a
         linked credential, a skill and a CLI_COMMANDS.yaml.
      2. Publish with release notes → details: generated markdown, sections in
         C4 order, empty ones left out, revision_number = 1.
      3. None of the prompt sentinels nor the credential secret appear.
    """
    owner = make_person(client, superuser_token_headers)
    agent_id, env_id = make_agent_with_env(client, owner.headers, "Invoice helper")

    # ── Phase 1: the agent's facts ───────────────────────────────────
    update_agent(
        client,
        owner.headers,
        agent_id,
        description="Answers questions about invoices.",
        entrypoint_prompt="Upload an invoice and ask me about it.",
        example_prompts=["What is due this week?", "Summarise March"],
        workflow_prompt=f"You are secret. {WORKFLOW_SENTINEL}",
        refiner_prompt=f"Refine. {REFINER_SENTINEL}",
        router_trigger_prompt=f"Route. {ROUTER_SENTINEL}",
    )
    drain_tasks()
    create_schedule(
        client,
        owner.headers,
        agent_id,
        name="Morning digest",
        cron_string="0 8 * * *",
        timezone="UTC",
        description=SCHEDULE_DESC_SENTINEL,
        prompt=f"Run the digest. {SCHEDULE_SENTINEL}",
    )
    cred = create_bundle_credential(client, owner.headers, name="Billing API")
    link_bundle_credential_to_agent(client, owner.headers, agent_id, cred["id"])
    write_skill(env_id, "pdf-report", description="Writes PDF reports.")
    _write(
        env_id,
        "docs/CLI_COMMANDS.yaml",
        "commands:\n  - name: check\n    command: echo ok\n    description: Monthly data check\n",
    )

    # ── Phase 2: publish → generated summary ────────────────────────
    revision = _publish(client, owner.headers, agent_id, "First public version.")
    assert revision["publish_notices"] == [] or all(
        "AGENT_DETAILS" not in n for n in revision["publish_notices"]
    )
    item_uuid = _bundle_uuid(client, owner.headers, agent_id)

    r = _details(client, owner.headers, item_uuid)
    body = r.json()
    _assert_shape(body)
    assert body["source"] == "generated"
    assert body["format"] == "markdown"
    assert body["warnings"] == []
    assert body["revision_number"] == 1
    assert body["content"] == body["generated"]["content"]

    md = body["content"]
    assert _headings(md) == [
        "## About",
        "## How to start",
        "## Things you can ask",
        "## Commands",
        "## Runs on its own",
        "## Skills and plugins",
        "## Connects to",
        "## What's new",
    ], md
    assert "Answers questions about invoices." in md
    assert "> Upload an invoice and ask me about it." in md
    assert "- What is due this week?" in md
    assert "`/run:check`: Monthly data check" in md
    assert "**Morning digest**: Daily at 08:00 UTC" in md
    assert "**pdf-report**: Writes PDF reports." in md
    assert "**Billing API** (api_token): you provide" in md
    assert "First public version." in md

    # ── Phase 3: nothing private leaks ──────────────────────────────
    for sentinel in (
        WORKFLOW_SENTINEL,
        REFINER_SENTINEL,
        ROUTER_SENTINEL,
        SCHEDULE_SENTINEL,
        SCHEDULE_DESC_SENTINEL,
        CREDENTIAL_SECRET,
        "api_token_template",
        "Authorization: Bearer",
    ):
        assert sentinel not in r.text, f"{sentinel!r} leaked into Details"


# ── Scenario 2: custom files and version pin ─────────────────────────────


def test_custom_markdown_then_html_and_a_version_pin(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    V2:
      1. docs/AGENT_DETAILS.md in the workspace, publish → source=custom,
         markdown unchanged, generated still present, revision 1.
      2. Replace it with an HTML page (no viewport, a meta refresh), publish →
         html with the CSP meta first in <head>, the viewport added and the
         refresh tag removed, revision 2; the ETag header is the body etag.
      3. revision_number=1 still returns the markdown document.
    """
    owner = make_person(client, superuser_token_headers)
    agent_id, env_id = make_agent_with_env(client, owner.headers, "Custom pages")
    update_agent(client, owner.headers, agent_id, description="Has its own page.")

    # ── Phase 1: markdown ───────────────────────────────────────────
    md_text = "# Our agent\n\n<b>raw html stays as written</b>\n\n- [ ] task\n"
    _write(env_id, MD_PATH, md_text)
    revision = _publish(client, owner.headers, agent_id, "v1")
    assert revision["publish_notices"] == []
    item_uuid = _bundle_uuid(client, owner.headers, agent_id)

    v1 = _details(client, owner.headers, item_uuid).json()
    _assert_shape(v1)
    assert (v1["source"], v1["format"]) == ("custom", "markdown")
    assert v1["content"] == md_text
    assert v1["warnings"] == []
    assert v1["revision_number"] == 1
    assert "## About" in v1["generated"]["content"]
    assert "Has its own page." in v1["generated"]["content"]

    # ── Phase 2: html replaces it ───────────────────────────────────
    _remove(env_id, MD_PATH)
    refresh = '<meta HTTP-EQUIV="Refresh" content="0; url=https://example.com">'
    page = (
        "<!doctype html><html><head><title>Ours</title>"
        + refresh
        + "</head><body><p>Hi</p></body></html>"
    )
    _write(env_id, HTML_PATH, page)
    revision = _publish(client, owner.headers, agent_id, "v2")
    assert revision["publish_notices"] == []

    v2_response = _details(client, owner.headers, item_uuid)
    v2 = v2_response.json()
    assert v2_response.headers["etag"] == v2["etag"]
    assert (v2["source"], v2["format"]) == ("custom", "html")
    assert v2["revision_number"] == 2
    assert v2["warnings"] == []
    assert v2["content"] == (
        "<!doctype html><html><head>"
        + CSP
        + VIEWPORT
        + "<title>Ours</title></head><body><p>Hi</p></body></html>"
    )
    assert v2["generated"]["content"].startswith("## About")

    # ── Phase 3: the pin returns the older version's document ───────
    pinned = _details(client, owner.headers, item_uuid, revision_number=1).json()
    assert pinned == v1
    latest = _details(client, owner.headers, item_uuid, revision_number=2).json()
    assert latest == v2


# ── Scenario 3: precedence and limits through publish ────────────────────


def test_precedence_limits_and_publish_notices(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    V3, one publish per case on the same agent:
      1. both files → html + both_present; the notice names both files.
      2. over-cap html + fine md → md + [both_present, too_large]; the notice
         says people see the markdown file.
      3. over-cap html alone → generated + [too_large]; notice: generated summary.
      4. non-UTF-8 md alone → generated + [invalid_encoding]; notice.
      5. whitespace-only md alone → generated, no warning, no notice.
    """
    owner = make_person(client, superuser_token_headers)
    agent_id, env_id = make_agent_with_env(client, owner.headers, "Precedence")
    update_agent(client, owner.headers, agent_id, description="Precedence agent.")
    html = "<html><head><meta name=viewport content='width=device-width'></head><body>H</body></html>"

    # ── Phase 1: both present ───────────────────────────────────────
    _write(env_id, HTML_PATH, html)
    _write(env_id, MD_PATH, "# M\n")
    revision = _publish(client, owner.headers, agent_id, "both")
    assert revision["publish_notices"] == [
        "Both docs/AGENT_DETAILS.html and docs/AGENT_DETAILS.md exist. People see "
        "the HTML page; the markdown file is ignored."
    ]
    item_uuid = _bundle_uuid(client, owner.headers, agent_id)
    body = _details(client, owner.headers, item_uuid).json()
    assert (body["source"], body["format"]) == ("custom", "html")
    assert body["warnings"] == ["both_present"]
    # Existing viewport kept, not duplicated; CSP first in <head>.
    assert body["content"] == html.replace("<head>", "<head>" + CSP, 1)
    assert body["content"].count("viewport") == 1

    # ── Phase 2: over-cap html beside a fine md ─────────────────────
    _write(env_id, HTML_PATH, "<html>" + "a" * CAP + "</html>")
    revision = _publish(client, owner.headers, agent_id, "big html")
    assert revision["publish_notices"] == [
        "docs/AGENT_DETAILS.html is larger than 1 MiB, so people see "
        "docs/AGENT_DETAILS.md instead."
    ]
    body = _details(client, owner.headers, item_uuid).json()
    assert (body["source"], body["format"], body["content"]) == (
        "custom",
        "markdown",
        "# M\n",
    )
    assert body["warnings"] == ["both_present", "too_large"]

    # ── Phase 3: over-cap html alone ────────────────────────────────
    _remove(env_id, MD_PATH)
    revision = _publish(client, owner.headers, agent_id, "big html alone")
    assert revision["publish_notices"] == [
        "docs/AGENT_DETAILS.html is larger than 1 MiB, so people see the "
        "generated summary instead."
    ]
    body = _details(client, owner.headers, item_uuid).json()
    assert (body["source"], body["format"]) == ("generated", "markdown")
    assert body["content"] == body["generated"]["content"]
    assert body["warnings"] == ["too_large"]

    # ── Phase 4: non-UTF-8 markdown alone ───────────────────────────
    _remove(env_id, HTML_PATH)
    _write(env_id, MD_PATH, b"# Bad \xff\xfe bytes\n")
    revision = _publish(client, owner.headers, agent_id, "bad bytes")
    assert revision["publish_notices"] == [
        "docs/AGENT_DETAILS.md is not valid UTF-8 text, so people see the "
        "generated summary instead."
    ]
    body = _details(client, owner.headers, item_uuid).json()
    assert body["source"] == "generated"
    assert body["warnings"] == ["invalid_encoding"]

    # ── Phase 5: whitespace-only = absent ───────────────────────────
    _write(env_id, MD_PATH, "   \n\t\n")
    revision = _publish(client, owner.headers, agent_id, "blank")
    assert revision["publish_notices"] == []
    body = _details(client, owner.headers, item_uuid).json()
    assert body["source"] == "generated"
    assert body["warnings"] == []
    assert body["revision_number"] == 5


# ── Scenario 4: access and 404 parity ────────────────────────────────────


def test_access_and_identical_not_found_bodies(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    V4:
      1. Publisher publishes a private bundle with a custom md.
      2. A stranger (no grant) → 404; a ``use`` grantee (visibility users) →
         200 with the publisher's exact body (ETag independent of caller).
      3. Unknown uuid, unknown revision (for the grantee and the publisher),
         a skill item → 404 with byte-identical bodies.
      4. revision_number=0 → 422.
    """
    owner = make_person(client, superuser_token_headers)
    stranger = make_person(client, superuser_token_headers, developer=False)
    grantee = make_person(client, superuser_token_headers, developer=False)
    agent_id, env_id = make_agent_with_env(client, owner.headers, "Access agent")
    _write(env_id, MD_PATH, "# Access\n")
    _publish(client, owner.headers, agent_id, "v1")
    item_uuid = _bundle_uuid(client, owner.headers, agent_id)

    # ── Phase 2: stranger vs grantee ────────────────────────────────
    owner_body = _details(client, owner.headers, item_uuid).json()
    no_access = _details(client, stranger.headers, item_uuid, expected_status=404)
    assert no_access.json() == NOT_FOUND

    set_bundle_visibility(client, owner.headers, item_uuid, visibility="users")
    put_item_grants(
        client,
        owner.headers,
        item_uuid,
        [user_grant(owner.id, "maintain"), user_grant(grantee.id, "use")],
    )
    granted = _details(client, grantee.headers, item_uuid)
    assert granted.json() == owner_body
    assert granted.headers["etag"] == owner_body["etag"]
    # Still nothing for the stranger.
    assert (
        _details(client, stranger.headers, item_uuid, expected_status=404).content
        == no_access.content
    )

    # ── Phase 3: every other refusal is the same 404 ────────────────
    skill = publish_skill_package(client, owner.headers, "access-skill")
    refusals = [
        _details(client, grantee.headers, str(uuid.uuid4()), expected_status=404),
        _details(
            client, grantee.headers, item_uuid, revision_number=99, expected_status=404
        ),
        _details(
            client, owner.headers, item_uuid, revision_number=2, expected_status=404
        ),
        _details(client, owner.headers, skill["package_uuid"], expected_status=404),
    ]
    for r in refusals:
        assert r.content == no_access.content, r.text

    # ── Phase 4: validation ─────────────────────────────────────────
    _details(client, owner.headers, item_uuid, revision_number=0, expected_status=422)

    # Unauthenticated callers never reach the item.
    r = client.get(f"{API}/catalog/items/{item_uuid}/details")
    assert r.status_code == 401


# ── Scenario 5: ETag and 304 ─────────────────────────────────────────────


def test_etag_header_and_conditional_get(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. ETag header == body etag; Cache-Control private, no-cache.
    2. matching If-None-Match → 304, empty body, same headers; a comma list
       holding it → 304; a stale tag → 200 with the body.
    3. A new publish with a changed file moves the ETag; the old tag → 200.
    """
    owner = make_person(client, superuser_token_headers)
    agent_id, env_id = make_agent_with_env(client, owner.headers, "Etag agent")
    _write(env_id, MD_PATH, "# One\n")
    _publish(client, owner.headers, agent_id, "v1")
    item_uuid = _bundle_uuid(client, owner.headers, agent_id)

    # ── Phase 1: headers ────────────────────────────────────────────
    r = _details(client, owner.headers, item_uuid)
    etag = r.json()["etag"]
    assert r.headers["etag"] == etag
    assert r.headers["cache-control"] == "private, no-cache"
    # Deterministic: asking again gives the same tag.
    assert _details(client, owner.headers, item_uuid).headers["etag"] == etag

    # ── Phase 2: conditional requests ───────────────────────────────
    nm = _details(
        client, owner.headers, item_uuid, if_none_match=etag, expected_status=304
    )
    assert nm.content == b""
    assert nm.headers["etag"] == etag
    assert nm.headers["cache-control"] == "private, no-cache"
    _details(
        client,
        owner.headers,
        item_uuid,
        if_none_match=f'"sha256-stale", {etag}',
        expected_status=304,
    )
    _details(
        client,
        owner.headers,
        item_uuid,
        if_none_match=f"W/{etag}",
        expected_status=304,
    )
    stale = _details(client, owner.headers, item_uuid, if_none_match='"sha256-stale"')
    assert stale.json()["etag"] == etag

    # ── Phase 3: a new version moves the tag ────────────────────────
    _write(env_id, MD_PATH, "# Two\n")
    _publish(client, owner.headers, agent_id, "v2")
    moved = _details(client, owner.headers, item_uuid, if_none_match=etag)
    assert moved.json()["content"] == "# Two\n"
    assert moved.json()["etag"] != etag
    # The pinned old version keeps its tag.
    _details(
        client,
        owner.headers,
        item_uuid,
        revision_number=1,
        if_none_match=etag,
        expected_status=304,
    )
