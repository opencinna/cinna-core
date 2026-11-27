"""Agent Details for a live agent: ``GET /agents/{id}/details`` (plan §8, V6).

Contract C2/C3: an own agent or publisher install answers live data
(``revision_number`` null) with its custom file from the env cache, filled on
env activation and on a ``WORKSPACE_FILES_CHANGED`` naming the path, served
while the env is off. An installed bundle reads its custom file from the
installed revision's snapshot, never from the installer's workspace.

The env is the ``EnvironmentTestAdapter`` stub, routed per test at one
instance whose ``workspace_files`` the test controls (instance attribute: the
class-level dict would leak into later tests). The cache's 30 s rate limiter
is process-global and reset around each test.

Scenarios:
  1. Live cache lifecycle: filled on activation; a watcher signal naming the
     file forces past the rate limit; one not naming it does not; an adapter
     error keeps the previous copy; a stopped env still serves it; deleting
     the files clears it. No prompt or schedule prompt text leaks.
  2. Installed bundle: snapshot custom file + installed revision number; the
     installer's own workspace file is ignored; the publisher install stays live.
  4. Refresh (POST /details/refresh): fresh read past the rate limit, 404 for
     non-owners, stopped env / adapter error serve the cache.
  3. Access: non-owner and unknown id → identical 404; superuser → 200;
     ETag header == body etag, 304 on If-None-Match.

Unit tests for the cache service live in ``tests/unit/test_agent_details_cache.py``.
"""
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter
from tests.utils.agent import create_agent_via_api, get_agent, update_agent
from tests.utils.agent_details import (
    clear_agent_details_rate_limit,
    get_agent_details,
    refresh_agent_details,
)
from tests.utils.background_tasks import drain_tasks
from tests.utils.bundle import install_bundle, make_bundle_public, make_user_and_headers
from tests.utils.environment import set_environment_auth_token, stop_environment
from tests.utils.schedule import create_schedule
from tests.utils.skill_catalog import make_developer, workspace_root

API = settings.API_V1_STR
HTML_PATH = "docs/AGENT_DETAILS.html"
MD_PATH = "docs/AGENT_DETAILS.md"
CSP = (
    '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
    "style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; "
    "form-action 'none'\">"
)
VIEWPORT = '<meta name="viewport" content="width=device-width, initial-scale=1">'
NOT_FOUND = {"detail": "Agent not found"}

WORKFLOW_SENTINEL = "SENTINEL-LIVE-WORKFLOW-1a2b"
SCHEDULE_SENTINEL = "SENTINEL-LIVE-SCHEDULE-3c4d"


@pytest.fixture(autouse=True)
def _reset_details_rate_limit():
    clear_agent_details_rate_limit()
    yield
    clear_agent_details_rate_limit()


def _route_adapter(lifecycle_manager, files: dict[str, bytes] | None = None) -> EnvironmentTestAdapter:
    adapter = EnvironmentTestAdapter()
    adapter.workspace_files = dict(files or {})
    lifecycle_manager.get_adapter = lambda env: adapter
    return adapter


def _signal(client: TestClient, db: Session, env_id: str, changed: list[str]) -> None:
    """The env-core watcher's callback, authenticated as the environment."""
    token = set_environment_auth_token(db, env_id)
    r = client.post(
        f"{API}/environments/{env_id}/workspace-files-changed",
        headers={"Authorization": f"Bearer {token}", "X-Agent-Env-Id": str(env_id)},
        json={"changed_files": changed},
    )
    assert r.status_code == 200, r.text
    drain_tasks()


# ── Scenario 1: the live cache ───────────────────────────────────────────


def test_own_agent_live_cache_lifecycle(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
    db: Session,
) -> None:
    """
      1. The workspace already has AGENT_DETAILS.md when the agent is created →
         activation fills the cache: source=custom, revision_number null.
      2. The md changes; a signal naming another file is rate-limited → old copy.
      3. A signal naming the md forces the read → new copy.
      4. An HTML page appears and is named → html (normalised) + both_present.
      5. The adapter fails on a forced read → the previous copy stays.
      6. The env is stopped → the cached copy is still served.
      7. Both files deleted and named → generated, no warnings.
    """
    _, headers = make_developer(client, superuser_token_headers)
    adapter = _route_adapter(patch_environment_adapter, {MD_PATH: b"# First\n"})

    # ── Phase 1: activation fills the cache ─────────────────────────
    agent = create_agent_via_api(client, headers, name="Live details")
    drain_tasks()
    agent_id = agent["id"]
    env_id = get_agent(client, headers, agent_id)["active_environment_id"]
    update_agent(
        client,
        headers,
        agent_id,
        description="A live agent.",
        workflow_prompt=f"Secret. {WORKFLOW_SENTINEL}",
    )
    create_schedule(
        client, headers, agent_id, name="Hourly", cron_string="15 * * * *",
        timezone="UTC", prompt=f"Do it. {SCHEDULE_SENTINEL}", enabled=False,
    )

    r = get_agent_details(client, headers, agent_id)
    body = r.json()
    assert (body["source"], body["format"], body["content"]) == (
        "custom",
        "markdown",
        "# First\n",
    )
    assert body["revision_number"] is None
    assert body["warnings"] == []
    gen = body["generated"]["content"]
    assert "## About\n\nA live agent." in gen
    assert "**Hourly** (paused): Every hour at :15 UTC" in gen
    assert "## What's new" not in gen, "live answers never carry release notes"
    assert WORKFLOW_SENTINEL not in r.text and SCHEDULE_SENTINEL not in r.text

    # ── Phase 2: an unrelated signal stays rate-limited ─────────────
    adapter.workspace_files[MD_PATH] = b"# Second\n"
    _signal(client, db, env_id, ["docs/CLI_COMMANDS.yaml"])
    assert get_agent_details(client, headers, agent_id).json()["content"] == "# First\n"

    # ── Phase 3: naming the file forces the read ────────────────────
    _signal(client, db, env_id, [MD_PATH])
    assert get_agent_details(client, headers, agent_id).json()["content"] == "# Second\n"

    # ── Phase 4: an HTML page beside it wins ────────────────────────
    adapter.workspace_files[HTML_PATH] = b"<html><body>Live</body></html>"
    _signal(client, db, env_id, [HTML_PATH])
    body = get_agent_details(client, headers, agent_id).json()
    assert (body["source"], body["format"]) == ("custom", "html")
    assert body["warnings"] == ["both_present"]
    assert body["content"] == (
        "<html><head>" + CSP + VIEWPORT + "</head><body>Live</body></html>"
    )
    html_body = body

    # ── Phase 5: an adapter error keeps the previous copy ───────────
    real_fetch = adapter.fetch_workspace_item_with_meta

    async def _broken(path: str):  # noqa: ARG001 — adapter signature
        raise RuntimeError("env unreachable")

    adapter.fetch_workspace_item_with_meta = _broken
    _signal(client, db, env_id, [HTML_PATH])
    assert get_agent_details(client, headers, agent_id).json() == html_body
    adapter.fetch_workspace_item_with_meta = real_fetch

    # ── Phase 6: a stopped env still serves the cached copy ─────────
    stop_environment(client, headers, env_id)
    assert get_agent_details(client, headers, agent_id).json() == html_body

    # ── Phase 7: deleting both files clears the cache ───────────────
    adapter.workspace_files.clear()
    _signal(client, db, env_id, [HTML_PATH, MD_PATH])
    body = get_agent_details(client, headers, agent_id).json()
    assert (body["source"], body["format"]) == ("generated", "markdown")
    assert body["content"] == body["generated"]["content"]
    assert body["warnings"] == []


def test_oversized_live_file_falls_back_with_a_warning(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """A live file over 1 MiB is not served: generated + ``too_large``, the
    warning coming from the cache (the publisher preview shows it)."""
    _, headers = make_developer(client, superuser_token_headers)
    _route_adapter(patch_environment_adapter, {HTML_PATH: b"a" * (1_048_576 + 1)})
    agent = create_agent_via_api(client, headers, name="Too big")
    drain_tasks()
    body = get_agent_details(client, headers, agent["id"]).json()
    assert body["source"] == "generated"
    assert body["warnings"] == ["too_large"]


# ── Scenario 2: installed bundle vs publisher install ────────────────────


def test_installed_bundle_reads_its_installed_revision(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
    db: Session,
) -> None:
    """
      1. Publisher writes AGENT_DETAILS.md into its host workspace, publishes.
      2. The env stub serves a different md (the "live workspace" of every env).
      3. Installer installs → its details are the snapshot's md with the
         installed revision number, even after a forced watcher read.
      4. The publisher install answers live: revision_number null, env copy.
    """
    _, pub_headers = make_developer(client, superuser_token_headers)
    _, inst_headers = make_user_and_headers(client)
    _route_adapter(patch_environment_adapter, {MD_PATH: b"# Live workspace copy\n"})

    # ── Phase 1: publish with a snapshot file ───────────────────────
    agent = create_agent_via_api(client, pub_headers, name="Published details")
    drain_tasks()
    pub_env = get_agent(client, pub_headers, agent["id"])["active_environment_id"]
    docs = workspace_root(pub_env) / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "AGENT_DETAILS.md").write_text("# Published page\n")
    r = client.post(
        f"{API}/agents/{agent['id']}/publish", headers=pub_headers, json={}
    )
    assert r.status_code == 200, r.text
    drain_tasks()
    bundle_uuid = get_agent(client, pub_headers, agent["id"])["bundle_uuid"]
    make_bundle_public(client, pub_headers, bundle_uuid)
    bundle_id = client.get(f"{API}/bundles/{bundle_uuid}", headers=pub_headers).json()[
        "bundle_id"
    ]

    # ── Phase 3: the install reads the snapshot ─────────────────────
    installed = install_bundle(client, inst_headers, bundle_id)
    inst_env = get_agent(client, inst_headers, installed["id"])["active_environment_id"]
    body = get_agent_details(client, inst_headers, installed["id"]).json()
    assert (body["source"], body["content"]) == ("custom", "# Published page\n")
    assert body["revision_number"] == 1
    _signal(client, db, inst_env, [MD_PATH])
    assert get_agent_details(client, inst_headers, installed["id"]).json() == body

    # ── Phase 4: the publisher install is live ──────────────────────
    _signal(client, db, pub_env, [MD_PATH])
    live = get_agent_details(client, pub_headers, agent["id"]).json()
    assert live["revision_number"] is None
    assert live["content"] == "# Live workspace copy\n"


# ── Scenario 3: access, ETag ─────────────────────────────────────────────


def test_access_and_conditional_get(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
      1. Owner → 200 with ETag == body etag and Cache-Control private, no-cache.
      2. If-None-Match matching → 304 empty; stale → 200.
      3. Another user → 404 "Agent not found"; an unknown id → the same body.
      4. A superuser → 200 with the owner's exact body.
    """
    _, owner = make_developer(client, superuser_token_headers)
    _, other = make_developer(client, superuser_token_headers)
    _route_adapter(patch_environment_adapter)
    agent = create_agent_via_api(client, owner, name="Guarded")
    drain_tasks()
    agent_id = agent["id"]

    # ── Phase 1–2: ETag ─────────────────────────────────────────────
    r = get_agent_details(client, owner, agent_id)
    etag = r.json()["etag"]
    assert r.headers["etag"] == etag
    assert r.headers["cache-control"] == "private, no-cache"
    nm = get_agent_details(client, owner, agent_id, if_none_match=etag, expected_status=304)
    assert nm.content == b""
    assert nm.headers["etag"] == etag
    get_agent_details(
        client, owner, agent_id, if_none_match=f'W/"x", {etag}', expected_status=304
    )
    assert get_agent_details(client, owner, agent_id, if_none_match='"old"').json()["etag"] == etag

    # ── Phase 3: non-owner and unknown are the same 404 ─────────────
    denied = get_agent_details(client, other, agent_id, expected_status=404)
    assert denied.json() == NOT_FOUND
    unknown = get_agent_details(client, owner, str(uuid.uuid4()), expected_status=404)
    assert unknown.content == denied.content

    # ── Phase 4: superuser ──────────────────────────────────────────
    su = get_agent_details(client, superuser_token_headers, agent_id)
    assert su.json() == r.json()


# ── Scenario 4: the owner's explicit refresh ─────────────────────────────

REFRESH_KEYS = {
    "source", "format", "content", "generated", "warnings", "revision_number", "etag",
}


def test_refresh_reads_the_running_env_past_the_rate_limit(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
      1. Activation cached the first file; the env file then changes.
      2. GET still serves the old copy; POST /details/refresh returns the new
         one (past the 30 s limit), with ETag + Cache-Control and no extra keys.
      3. A following GET serves the refreshed copy.
    """
    _, headers = make_developer(client, superuser_token_headers)
    adapter = _route_adapter(patch_environment_adapter, {MD_PATH: b"# First\n"})
    agent = create_agent_via_api(client, headers, name="Refreshable")
    drain_tasks()
    agent_id = agent["id"]
    assert get_agent_details(client, headers, agent_id).json()["content"] == "# First\n"

    adapter.workspace_files[MD_PATH] = b"# Fresh\n"
    assert get_agent_details(client, headers, agent_id).json()["content"] == "# First\n"

    r = refresh_agent_details(client, headers, agent_id)
    body = r.json()
    assert set(body) == REFRESH_KEYS
    assert (body["source"], body["format"], body["content"]) == (
        "custom", "markdown", "# Fresh\n",
    )
    assert body["revision_number"] is None
    assert r.headers["etag"] == body["etag"]
    assert r.headers["cache-control"] == "private, no-cache"
    assert get_agent_details(client, headers, agent_id).json() == body


def test_refresh_ignores_if_none_match(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """Refresh never answers 304, even with the current ETag."""
    _, headers = make_developer(client, superuser_token_headers)
    _route_adapter(patch_environment_adapter, {MD_PATH: b"# Same\n"})
    agent = create_agent_via_api(client, headers, name="No 304")
    drain_tasks()
    etag = get_agent_details(client, headers, agent["id"]).json()["etag"]
    h = {**headers, "If-None-Match": etag}
    r = client.post(f"{API}/agents/{agent['id']}/details/refresh", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["etag"] == etag


def test_refresh_is_404_for_a_non_owner_and_unknown_id(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """Non-owner and unknown id → the same 404; a superuser → 200."""
    _, owner = make_developer(client, superuser_token_headers)
    _, other = make_developer(client, superuser_token_headers)
    _route_adapter(patch_environment_adapter)
    agent = create_agent_via_api(client, owner, name="Guarded refresh")
    drain_tasks()
    agent_id = agent["id"]

    denied = refresh_agent_details(client, other, agent_id, expected_status=404)
    assert denied.json() == NOT_FOUND
    unknown = refresh_agent_details(client, owner, str(uuid.uuid4()), expected_status=404)
    assert unknown.content == denied.content
    owner_body = refresh_agent_details(client, owner, agent_id).json()
    assert refresh_agent_details(
        client, superuser_token_headers, agent_id
    ).json() == owner_body


def test_refresh_on_a_stopped_env_serves_the_cache_without_starting_it(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """A stopped env is not read and not started: the cached copy answers."""
    _, headers = make_developer(client, superuser_token_headers)
    adapter = _route_adapter(patch_environment_adapter, {MD_PATH: b"# Cached\n"})
    agent = create_agent_via_api(client, headers, name="Stopped refresh")
    drain_tasks()
    agent_id = agent["id"]
    env_id = get_agent(client, headers, agent_id)["active_environment_id"]
    cached = get_agent_details(client, headers, agent_id).json()
    stop_environment(client, headers, env_id)

    adapter.workspace_files[MD_PATH] = b"# Changed while stopped\n"
    body = refresh_agent_details(client, headers, agent_id).json()
    assert body == cached
    assert get_agent(client, headers, agent_id)["active_environment_id"] == env_id
    envs = client.get(f"{API}/agents/{agent_id}/environments", headers=headers)
    if envs.status_code == 200:
        data = envs.json()
        items = data["data"] if isinstance(data, dict) else data
        assert all(e["status"] != "running" for e in items if e["id"] == env_id)


def test_refresh_adapter_error_and_timeout_serve_the_cache(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """An adapter error answers 200 with the cached copy (timeout: unit test)."""
    _, headers = make_developer(client, superuser_token_headers)
    adapter = _route_adapter(patch_environment_adapter, {MD_PATH: b"# Kept\n"})
    agent = create_agent_via_api(client, headers, name="Flaky refresh")
    drain_tasks()
    agent_id = agent["id"]
    cached = get_agent_details(client, headers, agent_id).json()
    async def _broken(path: str):  # noqa: ARG001 — adapter signature
        raise RuntimeError("env unreachable")

    adapter.fetch_workspace_item_with_meta = _broken
    assert refresh_agent_details(client, headers, agent_id).json() == cached
