"""What an agent's container is told about GitHub (plugin-requirements-cloud §4.3, §4.4).

Two messages carry it, and env-core acts on nothing else:

  - the plugin manifest (``github`` flag): on iff GitHub is on and a switched-on
    plugin declares a repository; env-core links ``gh`` and writes the git
    section only then, and removes them on ``false``
  - the chat payload (``session_state["plugin_repos"]``): the repositories for
    ``CINNA_REPOS_FILE``; empty while somebody else runs the agent, and
    ``{"enabled": false}`` when there is nothing to tell

Neither has an endpoint, so both are read where the container receives them: the
environment adapter's ``set_plugins`` and the agent-env connector's
``stream_chat`` (``gate_probe`` stubs every way into a container).

Scenarios:
  1. The manifest flag: true with a repository-declaring plugin; false without
     one, with the plugin switched off, with GitHub off (``GITHUB_APP_CLIENT_ID``
     empty), and true again when switched back on
  2. The owner's turn carries the repositories as they stand (paths, status,
     commit identity); what is still to be chosen has no url
  3. Somebody else's turn gets ``enabled`` and no repositories, and no identity
  4. No declaring plugin, or GitHub off → ``{"enabled": false}``
"""
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.utils.background_tasks import drain_tasks
from tests.utils.fake_github import (
    CLIENT_ID,
    FakeGitHub,
    GitHubApi,
    age_coverage,
    fake_github,
    sign_in,
)
from tests.utils.fixtures import CREATE_SESSION_TARGETS_BASE, patched_create_sessions
from tests.utils.guest_share import create_guest_share, guest_headers
from tests.utils.llm_plugin import capturing_plugin_manifest
from tests.utils.plugin_needs import (
    CHOSEN_SHOP,
    FIXED_SPECS,
    SPECS,
    get_needs,
    install,
    needs_manifest,
    only_plugin,
    put_repository,
    sync_needs_plugin,
)
from tests.utils.run_gate import gate_probe, reset_leases
from tests.utils.session import create_session_via_api
from tests.utils.skill_catalog import make_agent_with_env, make_developer

API = settings.API_V1_STR


@pytest.fixture(autouse=True)
def leases_are_ours() -> Iterator[None]:
    reset_leases()
    yield
    reset_leases()


@pytest.fixture
def github(db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    with (
        patched_create_sessions(db, CREATE_SESSION_TARGETS_BASE),
        fake_github(monkeypatch) as fake,
    ):
        yield fake


class World:
    def __init__(
        self, client: TestClient, db: Session, su: dict[str, str], github: FakeGitHub,
        lifecycle,
    ) -> None:
        self.client, self.db, self.su, self.github = client, db, su, github
        self.lifecycle = lifecycle
        self.owner, self.headers = make_developer(client, su)
        self.agent_id, _ = make_agent_with_env(client, self.headers, "turn-agent")

    def install(self, name: str, manifest: dict, **kwargs) -> tuple[dict, list[dict]]:
        """Install a plugin; ``(link row of the checklist or {}, manifests pushed)``."""
        _, plugin = sync_needs_plugin(self.client, self.su, name, manifest)
        with capturing_plugin_manifest(self.lifecycle) as pushed:
            install(self.client, self.headers, self.agent_id, plugin["id"], **kwargs)
        return plugin, pushed

    def links(self) -> list[dict]:
        return get_needs(self.client, self.headers, self.agent_id)["plugins"]

    def switch(self, link_id: str, *, disabled: bool) -> list[dict]:
        with capturing_plugin_manifest(self.lifecycle) as pushed:
            r = self.client.put(
                f"{API}/llm-plugins/agents/{self.agent_id}/plugins/{link_id}",
                headers=self.headers,
                json={"disabled": disabled},
            )
        assert r.status_code == 200, r.text
        return pushed

    def say(self, session_id: str, headers: dict[str, str] | None = None) -> None:
        r = self.client.post(
            f"{API}/sessions/{session_id}/messages/stream",
            headers=headers or self.headers,
            json={"content": "hello"},
        )
        assert r.status_code == 200, r.text
        drain_tasks()


@pytest.fixture
def world(
    client: TestClient,
    db: Session,
    superuser_token_headers: dict[str, str],
    github: FakeGitHub,
    patch_environment_adapter,
) -> World:
    return World(client, db, superuser_token_headers, github, patch_environment_adapter)


def _plugin_repos(probe, index: int = -1) -> dict:
    payload = probe.connector.stream_calls[index]["payload"]
    return payload["session_state"]["plugin_repos"]


# ── 1. The manifest flag ────────────────────────────────────────────────────


def test_manifest_github_flag_follows_a_declaring_switched_on_plugin_and_the_server(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    1. A plugin with no repository → ``github`` is false
    2. A plugin declaring one → true
    3. Switched off → false; on again → true
    4. ``GITHUB_APP_CLIENT_ID`` empty reads as off → false, with the plugin on
    5. The flag is a real boolean in every push
    """
    w = world
    _, pushed = w.install("plain", needs_manifest(credentials=[]))
    assert pushed and pushed[-1]["github"] is False

    plugin, pushed = w.install("repo-needing", needs_manifest(repositories=[FIXED_SPECS]))
    assert pushed and pushed[-1]["github"] is True
    link = next(p for p in w.links() if p["plugin"].startswith("repo-needing@"))["link_id"]

    assert w.switch(link, disabled=True)[-1]["github"] is False
    assert w.switch(link, disabled=False)[-1]["github"] is True

    monkeypatch.setattr(settings, "GITHUB_APP_CLIENT_ID", "")
    assert w.switch(link, disabled=True)[-1]["github"] is False
    pushed = w.switch(link, disabled=False)
    assert pushed[-1]["github"] is False, "GitHub off: env-core must not link gh"
    assert all(isinstance(m["github"], bool) for m in pushed)

    monkeypatch.setattr(settings, "GITHUB_APP_CLIENT_ID", CLIENT_ID)
    assert w.switch(link, disabled=False)[-1]["github"] is True


# ── 2. The owner's turn ─────────────────────────────────────────────────────


def test_the_owners_turn_carries_the_repositories_as_they_stand(world: World) -> None:
    """
    1. Fixed, confirmed repository and a role the owner has not chosen: the first
       has its path, access and status; the second has no url, owner, name or path
    2. Signed out → no identity; signed in → the owner's GitHub name and noreply email
    """
    w = world
    w.install("turn-plugin", needs_manifest(repositories=[FIXED_SPECS, CHOSEN_SHOP]))
    item = only_plugin(get_needs(w.client, w.headers, w.agent_id))
    r = put_repository(w.client, w.headers, w.agent_id, item["link_id"], "specs", SPECS)
    assert r.status_code == 200, r.text
    session_id = create_session_via_api(w.client, w.headers, w.agent_id)["id"]

    with gate_probe(w.db, w.agent_id) as probe:
        w.say(session_id)
        state = _plugin_repos(probe)
        assert state["enabled"] is True
        assert state["git_identity"] is None
        rows = {r["role"]: r for r in state["repositories"]}
        assert set(rows) == {"specs", "shop"}
        assert rows["specs"]["plugin"].startswith("turn-plugin@")
        assert {k: rows["specs"][k] for k in ("url", "owner", "name", "access", "path")} == {
            "url": SPECS,
            "owner": "acme",
            "name": "specs",
            "access": "write",
            "path": "app-data/repos/acme__specs",
        }
        assert rows["specs"]["status"] == "needs_sign_in"
        assert "cloned" not in rows["specs"], "env-core adds it from the disk"
        assert {k: rows["shop"][k] for k in ("url", "owner", "name", "path")} == {
            "url": None, "owner": None, "name": None, "path": None,
        }
        assert rows["shop"]["access"] == "read" and rows["shop"]["status"] == "needs_choice"

        api = GitHubApi(w.client, w.headers, w.github)
        sign_in(w.db, api)
        w.github.install("acme", repositories=["specs"])
        age_coverage(w.db, w.owner["id"], 120)
        get_needs(w.client, w.headers, w.agent_id)  # the owner's read learns the app is in
        w.say(session_id)
        state = _plugin_repos(probe)
        assert state["git_identity"] == {
            "name": "Octo Cat",
            "email": state["git_identity"]["email"],
        }
        assert state["git_identity"]["email"].endswith("+octo@users.noreply.github.com")
        assert {r["role"]: r["status"] for r in state["repositories"]}["specs"] == "ready"
        # Nothing secret rides along.
        assert w.github.access_token not in str(probe.connector.stream_calls[-1]["payload"])


# ── 3. Somebody else's turn ─────────────────────────────────────────────────


def test_somebody_elses_turn_is_told_enabled_with_no_repositories(world: World) -> None:
    """The file is one per container: while a guest runs the agent it names none,
    and carries no commit identity either; the owner's next turn is told as before."""
    w = world
    w.install("turn-plugin", needs_manifest(repositories=[FIXED_SPECS]))
    api = GitHubApi(w.client, w.headers, w.github)
    sign_in(w.db, api)
    share = create_guest_share(w.client, w.headers, w.agent_id)
    guest = guest_headers(w.client, share["token"], security_code=share["security_code"])
    guest_session = create_session_via_api(
        w.client, guest, w.agent_id, guest_share_id=share["id"]
    )["id"]

    with gate_probe(w.db, w.agent_id) as probe:
        w.say(guest_session, guest)
        assert _plugin_repos(probe) == {
            "enabled": True, "git_identity": None, "repositories": [],
        }
        # The guest's lease is gone with the run: the owner's turn is told again.
        owner_session = create_session_via_api(w.client, w.headers, w.agent_id)["id"]
        w.say(owner_session)
        owner_state = _plugin_repos(probe)
        assert owner_state["enabled"] is True
        assert [r["role"] for r in owner_state["repositories"]] == ["specs"]
        assert owner_state["git_identity"] is not None


# ── 4. Nothing to tell ──────────────────────────────────────────────────────


def test_no_declaring_plugin_or_github_off_is_told_disabled(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    1. No plugin at all → ``{"enabled": false}``
    2. A plugin that declares no repository → still disabled
    3. A plugin that does, GitHub on → enabled
    4. ``GITHUB_APP_CLIENT_ID`` empty → disabled again, so env-core removes the file
    5. A plugin switched off → disabled
    """
    w = world
    session_id = create_session_via_api(w.client, w.headers, w.agent_id)["id"]
    with gate_probe(w.db, w.agent_id) as probe:
        w.say(session_id)
        assert _plugin_repos(probe) == {"enabled": False}

        w.install("plain", needs_manifest(credentials=[]))
        w.say(session_id)
        assert _plugin_repos(probe) == {"enabled": False}

        w.install("repo-needing", needs_manifest(repositories=[FIXED_SPECS]))
        w.say(session_id)
        assert _plugin_repos(probe)["enabled"] is True

        monkeypatch.setattr(settings, "GITHUB_APP_CLIENT_ID", "")
        w.say(session_id)
        assert _plugin_repos(probe) == {"enabled": False}

        monkeypatch.setattr(settings, "GITHUB_APP_CLIENT_ID", CLIENT_ID)
        link = next(p for p in w.links() if p["plugin"].startswith("repo-needing@"))["link_id"]
        w.switch(link, disabled=True)
        w.say(session_id)
        assert _plugin_repos(probe) == {"enabled": False}
