"""Plugin needs travel with a bundle; the publisher's choices don't
(plugin-requirements-cloud §3.2).

  1. Publish: ``plugin_specs`` carry ``needs`` for a plugin that declares any and
     omit the key for one that doesn't; the publisher's bindings never travel
  2. Install by another user: the clone sees the checklist unconfirmed, on its
     own GitHub account, and confirming there leaves the publisher's agent alone
  3. Apply-update: the clone's bindings stay, new repositories are
     ``needs_choice``, and a dropped one leaves the checklist
GitHub is a fake; the plugins come from a stubbed marketplace sync. The scheduler
path shares ``plugin_sync.merge`` with apply-update and isn't driven separately.
"""
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.utils.agent import create_agent_via_api
from tests.utils.ai_credential import create_random_ai_credential
from tests.utils.background_tasks import drain_tasks
from tests.utils.bundle import (
    apply_install_update,
    install_bundle,
    publish_bundle_and_make_public,
    publish_bundle_revision,
)
from tests.utils.environment import list_environments
from tests.utils.fake_github import FakeGitHub, GitHubApi, fake_github, sign_in
from tests.utils.fixtures import CREATE_SESSION_TARGETS_BASE, patched_create_sessions
from tests.utils.llm_plugin import upgrade_agent_plugin
from tests.utils.plugin_needs import (
    CHOSEN_SHOP,
    FIXED_SPECS,
    SHOP,
    SPECS,
    get_needs,
    install,
    needs_manifest,
    only_plugin,
    put_repository,
    statuses,
    sync_needs_plugin,
)
from tests.utils.user import create_random_user_with_headers, promote_to_developer


@pytest.fixture
def github(db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    with (
        patched_create_sessions(db, CREATE_SESSION_TARGETS_BASE),
        fake_github(monkeypatch) as fake,
    ):
        yield fake


def _stage_plugin_files(client, headers, agent_id: str, plugin: dict) -> None:
    """The files a container install leaves, which publish insists on."""
    env_id = list_environments(client, headers, agent_id)["data"][0]["id"]
    folder = (
        Path(settings.ENV_INSTANCES_DIR) / env_id / "app" / "workspace" / "plugins"
        / plugin["marketplace_name"] / plugin["name"]
    )
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plugin.json").write_text(f'{{"name": "{plugin["name"]}"}}')


def test_publish_carries_needs_not_bindings_and_the_clone_confirms_its_own(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    github: FakeGitHub,
) -> None:
    """
    1. The publisher installs a plugin with needs (confirmed, one chosen repo
       bound) and one without; publishes
    2. ``plugin_specs``: ``needs`` on the first only, no bindings anywhere
    3. Another user installs the bundle: the checklist is there, nothing
       confirmed, no login; the publisher's agent keeps its bindings
    4. The clone confirms and signs in with its own GitHub account
    5. The publisher updates the plugin (a repository added, one dropped) and
       publishes; the clone applies it: its confirmation stays, the new
       repository is ``needs_choice``, the dropped one is gone
    """
    su = superuser_token_headers
    pub, h = create_random_user_with_headers(client)
    promote_to_developer(client, su, pub["id"])
    create_random_ai_credential(client, h, set_default=True)
    agent_id = create_agent_via_api(client, h)["id"]
    drain_tasks()

    market, plugin = sync_needs_plugin(
        client, su, "needs-bundle", needs_manifest(repositories=[FIXED_SPECS, CHOSEN_SHOP])
    )
    _, plain = sync_needs_plugin(client, su, "needs-plain", needs_manifest())
    install(client, h, agent_id, plugin["id"], confirm=True)
    install(client, h, agent_id, plain["id"])
    for p in (plugin, plain):
        _stage_plugin_files(client, h, agent_id, p)
    link_id = next(
        x["link_id"] for x in get_needs(client, h, agent_id)["plugins"]
        if x["plugin"].startswith("needs-bundle@")
    )
    assert put_repository(client, h, agent_id, link_id, "shop", SHOP).status_code == 200

    # ── Phase 1–2: publish ────────────────────────────────────────────
    revision = publish_bundle_and_make_public(client, h, agent_id)
    specs = {s["plugin_name"]: s for s in revision["plugin_specs"]}
    assert set(specs) == {"needs-bundle", "needs-plain"}
    assert "needs" not in specs["needs-plain"]
    needs = specs["needs-bundle"]["needs"]
    assert [r["role"] for r in needs["repositories"]] == ["specs", "shop"]
    assert needs["repositories"][0]["url"] == SPECS and needs["mcp"] == []
    assert SHOP not in str(revision["plugin_specs"])
    assert "repo_bindings" not in str(revision) and "binding" not in str(revision)
    fresh = client.get(f"{settings.API_V1_STR}/agents/{agent_id}", headers=h).json()
    bundle_id = fresh["bundle_id"]

    # ── Phase 3: the clone ────────────────────────────────────────────
    clone_user, ch = create_random_user_with_headers(client)
    create_random_ai_credential(client, ch, set_default=True)
    clone = install_bundle(client, ch, bundle_id)
    clone_id = clone["id"]
    payload = get_needs(client, ch, clone_id)
    assert payload["github"]["login"] is None and payload["github"]["state"] == "signed_out"
    item = only_plugin(payload)
    assert item["plugin"].startswith("needs-bundle@") and item["ready"] is False
    assert statuses(payload) == {"specs": "needs_choice", "shop": "needs_choice"}
    assert statuses(get_needs(client, h, agent_id)) == {
        "specs": "needs_sign_in", "shop": "needs_sign_in",
    }

    # ── Phase 4: the clone's own confirmation and sign-in ─────────────
    clone_link = item["link_id"]
    assert put_repository(client, ch, clone_id, clone_link, "specs", SPECS).status_code == 200
    sign_in(db, GitHubApi(client, ch, github))
    payload = get_needs(client, ch, clone_id)
    assert payload["github"]["login"] == "octo"
    assert statuses(payload) == {"specs": "needs_access", "shop": "needs_choice"}

    # ── Phase 5: apply-update ─────────────────────────────────────────
    wiki = {"role": "wiki", "url": "https://github.com/acme/wiki"}
    sync_needs_plugin(
        client, su, "needs-bundle", needs_manifest(repositories=[FIXED_SPECS, wiki]),
        market=market, commit="c0ffee000002",
    )
    upgrade_agent_plugin(client, h, agent_id, link_id)
    revision = publish_bundle_revision(client, h, agent_id)
    assert [
        r["role"] for s in revision["plugin_specs"] if "needs" in s
        for r in s["needs"]["repositories"]
    ] == ["specs", "wiki"]
    apply_install_update(client, ch, clone_id)
    payload = get_needs(client, ch, clone_id)
    assert statuses(payload) == {"specs": "needs_access", "wiki": "needs_choice"}
