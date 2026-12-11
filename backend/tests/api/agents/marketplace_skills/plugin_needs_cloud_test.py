"""The "Finish setup" checklist of an agent's plugins (plugin-requirements-cloud §3).

``GET /agents/{id}/plugin-needs`` says, per plugin, what the owner still has to
do: choose or confirm the GitHub repositories the plugin names, sign in, let the
GitHub app in. ``PUT .../repositories/{role}`` records the owner's choice;
``POST .../allow-again`` re-opens the owner's sign-ins after somebody else used
the agent. GitHub is a fake (``tests/utils/fake_github.py``); the plugin comes
from a stubbed marketplace sync. ``mcp`` is always ``[]`` in this slice.

Scenarios:
  1. Every repository state, in the order of the plan's table, down to ``ready``
  2. GitHub that fails keeps the cached answer; only the owner's read asks GitHub
  3. Features off: no repository rows, no plugin; PUT still works; ``ready``
     ignores ``unsupported_host`` / ``unknown`` and ``closed_at`` needs a repository
  4. PUT's refusals, and a wrong or catalog link
  5. Allow again: owner 200, superuser 403, a live outsider run 409
  6. Update: needs are frozen at install, lazily for an old install, and an
     update that adds, widens or drops a repository is read against the binding
  7. A superuser who isn't the owner sees nothing identifying
  8. Deleting the agent takes the checklist with it
  9. The owner confirms only what was shown: PUT's ``access`` and install's list
 10. An orphaned or unsupported plugin is not on the checklist and can't be set
The bundle side (publish, clone, auto-update) is in
tests/api/agents/bundles/agents_bundles_plugin_needs_test.py.
"""
import uuid
from collections.abc import Iterator

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from app.services.agents import run_gate
from tests.utils.addons import get_agent_addons
from tests.utils.agent import create_agent_via_api
from tests.utils.ai_credential import create_random_ai_credential
from tests.utils.background_tasks import drain_tasks
from tests.utils.fake_github import (
    FakeGitHub,
    GitHubApi,
    age_coverage,
    edit_account,
    fake_github,
    github_json,
    reset_github_state,
    sign_in,
)
from tests.utils.fixtures import CREATE_SESSION_TARGETS_BASE, patched_create_sessions
from tests.utils.llm_plugin import (
    delete_marketplace,
    list_agent_plugins,
    make_link_pre_needs,
    upgrade_agent_plugin,
)
from tests.utils.plugin_needs import (
    CHOSEN_SHOP,
    CONFIRM_SPECS,
    DOCS,
    FIXED_DOCS,
    FIXED_SPECS,
    SHOP,
    SPECS,
    allow_again,
    checked,
    error,
    get_needs,
    install,
    needs_manifest,
    needs_url,
    only_plugin,
    put_repository,
    statuses,
    sync_needs_plugin,
)
from tests.utils.run_gate import close_gate
from tests.utils.skill_catalog import (
    install_skill,
    list_skill_catalog,
    make_agent_with_env,
    make_developer,
    publish_skill,
    write_skill,
)
from tests.utils.user import create_random_user_with_headers, promote_to_developer

INSTALL_URL = "https://github.com/apps/opencinna/installations/new"


@pytest.fixture
def github(db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    with (
        patched_create_sessions(db, CREATE_SESSION_TARGETS_BASE),
        fake_github(monkeypatch) as fake,
    ):
        yield fake


@pytest.fixture
def github_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "GITHUB_APP_CLIENT_ID", "")


def _owner_agent(
    client: TestClient, su: dict[str, str]
) -> tuple[dict, dict[str, str], str]:
    user, headers = create_random_user_with_headers(client)
    promote_to_developer(client, su, user["id"])
    create_random_ai_credential(client, headers, set_default=True)
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    return user, headers, agent["id"]


def _repos(*items: dict) -> dict:
    return needs_manifest(repositories=list(items))


def test_every_repository_state_down_to_ready(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    github: FakeGitHub,
) -> None:
    """
    1. Install unconfirmed: fixed, chosen and non-GitHub roles all ``needs_choice``
    2. Confirm the fixed one: signed out → ``needs_sign_in``; the other host is
       ``unsupported_host`` once confirmed and doesn't hold ``ready``
    3. Sign in, app not installed → ``needs_access`` with the install link
    4. Choose the chosen one (public read repo → ``ready`` without the app)
    5. Install the app → the write repo is ``ready``; ready is true
    6. GitHub ends the sign-in → ``needs_reconnect``
    """
    su = superuser_token_headers
    user, h, agent_id = _owner_agent(client, su)
    api = GitHubApi(client, h, github)
    _, plugin = sync_needs_plugin(
        client, su, "needs-walk", _repos(FIXED_SPECS, CHOSEN_SHOP, FIXED_DOCS)
    )
    install(client, h, agent_id, plugin["id"])

    # ── Phase 1: nothing confirmed ────────────────────────────────────
    payload = get_needs(client, h, agent_id)
    assert payload["github"] == {
        "enabled": True, "state": "signed_out", "login": None, "closed_at": None,
    }
    item = only_plugin(payload)
    link_id = item["link_id"]
    assert item["title"] and item["plugin"].startswith("needs-walk@")
    assert item["ready"] is False
    assert item["credentials"] == [] and item["mcp"] == []
    assert statuses(payload) == {
        "specs": "needs_choice", "shop": "needs_choice", "docs": "unsupported_host",
    }
    rows = {r["role"]: r for r in item["repositories"]}
    assert rows["specs"]["fixed"] is True and rows["specs"]["access"] == "write"
    assert rows["specs"]["description"] == "Specs"
    assert rows["shop"] == {
        **rows["shop"], "fixed": False, "url": None, "owner": "acme", "access": "read",
    }

    # ── Phase 2: confirm; signed out ──────────────────────────────────
    r = put_repository(client, h, agent_id, link_id, "specs", SPECS.upper().replace("HTTPS", "https"))
    assert r.status_code == 200, r.text
    assert {x["role"]: x["status"] for x in r.json()["repositories"]}["specs"] == "needs_sign_in"
    r = put_repository(client, h, agent_id, link_id, "docs", DOCS)
    assert {x["role"]: x["status"] for x in r.json()["repositories"]}["docs"] == "unsupported_host"
    assert statuses(get_needs(client, h, agent_id)) == {
        "specs": "needs_sign_in", "shop": "needs_choice", "docs": "unsupported_host",
    }

    # ── Phase 3: signed in, app not installed ─────────────────────────
    sign_in(db, api)
    payload = get_needs(client, h, agent_id)
    assert payload["github"]["state"] == "connected"
    assert payload["github"]["login"] == "octo"
    specs = next(x for x in only_plugin(payload)["repositories"] if x["role"] == "specs")
    assert (specs["status"], specs["install_url"]) == ("needs_access", INSTALL_URL)
    assert specs["url"] == SPECS and specs["owner"] == "acme"

    # ── Phase 4: a public repository is readable without the app ──────
    github.public_repositories.add("acme/shop")
    r = put_repository(client, h, agent_id, link_id, "shop", SHOP)
    assert r.status_code == 200, r.text
    assert {x["role"]: x["status"] for x in r.json()["repositories"]}["shop"] == "ready"

    # ── Phase 5: the app is let in ────────────────────────────────────
    github.install("acme", repositories=["specs"])
    age_coverage(db, user["id"])
    payload = get_needs(client, h, agent_id)
    assert statuses(payload) == {"specs": "ready", "shop": "ready", "docs": "unsupported_host"}
    assert only_plugin(payload)["ready"] is True

    # ── Phase 6: the sign-in is over ──────────────────────────────────
    edit_account(db, user["id"], state="revoked")
    payload = get_needs(client, h, agent_id)
    assert payload["github"]["state"] == "reconnect"
    assert statuses(payload)["specs"] == "needs_reconnect"
    assert only_plugin(payload)["ready"] is False


def _by_role(item: dict) -> dict[str, dict]:
    return {r["role"]: r for r in item["repositories"]}


def test_github_that_fails_keeps_the_cached_answer_and_only_the_owner_asks_it(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    github: FakeGitHub,
) -> None:
    """
    1. Nothing confirmed: the owner's read never calls GitHub
    2. Confirmed and covered → ``ready``
    3. GitHub is unreachable on the next read → still ``ready`` (cached), 200
    4. A superuser who isn't the owner reads without GitHub being asked
    """
    su = superuser_token_headers
    user, h, agent_id = _owner_agent(client, su)
    api = GitHubApi(client, h, github)
    _, plugin = sync_needs_plugin(client, su, "needs-cache", _repos(FIXED_SPECS))
    install(client, h, agent_id, plugin["id"])
    sign_in(db, api)
    github.install("acme", repositories=["specs"])
    link_id = only_plugin(get_needs(client, h, agent_id))["link_id"]

    # ── Phase 1: unconfirmed → GitHub is not asked ────────────────────
    calls = github.count()
    age_coverage(db, user["id"])
    assert statuses(get_needs(client, h, agent_id)) == {"specs": "needs_choice"}
    assert github.count() == calls

    # ── Phase 2: confirmed → read once, ready ─────────────────────────
    r = put_repository(client, h, agent_id, link_id, "specs", SPECS)
    assert r.status_code == 200, r.text
    assert statuses(get_needs(client, h, agent_id)) == {"specs": "ready"}

    # ── Phase 3: GitHub fails → the cached answer stands ──────────────
    github.reply("installations", httpx.ConnectError("down"))
    age_coverage(db, user["id"])
    before = github.count("installations")
    payload = get_needs(client, h, agent_id)
    assert github.count("installations") == before + 1
    assert statuses(payload) == {"specs": "ready"}
    assert payload["github"]["state"] == "connected"

    github.reply("installations", github_json({"message": "boom"}, 502))
    reset_github_state()
    age_coverage(db, user["id"])
    assert statuses(get_needs(client, h, agent_id)) == {"specs": "ready"}

    # ── Phase 4: a superuser's read never asks GitHub ─────────────────
    reset_github_state()
    age_coverage(db, user["id"])
    calls = github.count()
    r = checked(client.get(needs_url(agent_id), headers=su))
    assert r.status_code == 200, r.text
    assert github.count() == calls


def test_features_off_list_no_rows_and_ready_ignores_what_the_user_cannot_clear(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    1. GitHub off: a plugin with only repositories isn't listed; one with a
       credential slot is, with ``repositories: []``; PUT still binds (200);
       the addons list keeps its ``credential_issues``
    2. GitHub on: ``unsupported_host`` (also unconfirmed) and ``unknown``
       (installations unreadable) never make ``ready`` false
    3. ``closed_at`` is null while no plugin wants a sign-in, set once one does
    """
    su = superuser_token_headers
    user, h, agent_id = _owner_agent(client, su)
    cred = {"slot": "github.com/acme", "type": "api_token", "description": "Token"}
    _, only_repos = sync_needs_plugin(client, su, "needs-r", _repos(FIXED_SPECS))
    _, with_cred = sync_needs_plugin(
        client, su, "needs-c", needs_manifest(repositories=[FIXED_SPECS], credentials=[cred])
    )
    _, cred_only = sync_needs_plugin(
        client, su, "needs-o", needs_manifest(credentials=[cred])
    )
    install(client, h, agent_id, only_repos["id"])
    install(client, h, agent_id, with_cred["id"])

    # ── Phase 1: GitHub off ───────────────────────────────────────────
    monkeypatch.setattr(settings, "GITHUB_APP_CLIENT_ID", "")
    payload = get_needs(client, h, agent_id)
    assert payload["github"] == {
        "enabled": False, "state": "signed_out", "login": None, "closed_at": None,
    }
    item = only_plugin(payload)
    assert item["plugin"].startswith("needs-c@")
    assert item["repositories"] == [] and item["mcp"] == []
    assert item["credentials"] and item["ready"] is False
    link_id = item["link_id"]
    r = put_repository(client, h, agent_id, link_id, "specs", SPECS, "write")
    assert r.status_code == 200, r.text
    assert r.json()["repositories"] == []
    addons = get_agent_addons(client, h, agent_id)
    row = next(x for x in addons["addons"] if x["name"] == "needs-c")
    assert row["credential_issues"], row

    # ── Phase 2: GitHub on, nothing the user can clear ────────────────
    with (
        patched_create_sessions(db, CREATE_SESSION_TARGETS_BASE),
        fake_github(monkeypatch) as github,
    ):
        api = GitHubApi(client, h, github)
        sign_in(db, api)
        github.reply("installations", github_json({"message": "boom"}, 502))
        r = put_repository(client, h, agent_id, link_id, "specs", SPECS, "write")
        assert r.status_code == 200, r.text
        assert r.json()["repositories"][0]["status"] == "unknown"
        # Without the credential issue, ``unknown`` alone leaves it ready.
        payload = get_needs(client, h, agent_id)
        item = next(x for x in payload["plugins"] if x["link_id"] == link_id)
        assert statuses({"plugins": [item]}) == {"specs": "unknown"}
        assert item["ready"] is False  # its credential slot is still open

        _, docs_only = sync_needs_plugin(client, su, "needs-d", _repos(FIXED_DOCS))
        install(client, h, agent_id, docs_only["id"])
        payload = get_needs(client, h, agent_id)
        d = next(x for x in payload["plugins"] if x["plugin"].startswith("needs-d@"))
        # Not on GitHub: nothing to confirm, so nothing to wait for either.
        assert d["repositories"][0]["status"] == "unsupported_host"
        assert d["ready"] is True
        r = put_repository(client, h, agent_id, d["link_id"], "docs", DOCS)
        assert r.json()["repositories"][0]["status"] == "unsupported_host"
        assert r.json()["ready"] is True

        # ── Phase 3: closed_at ────────────────────────────────────────
        close_gate(agent_id)
        assert get_needs(client, h, agent_id)["github"]["closed_at"] is not None

    # An agent whose plugin wants no repository: marked, but closed_at stays null.
    _, h2, agent2 = _owner_agent(client, su)
    install(client, h2, agent2, cred_only["id"])
    close_gate(agent2)
    payload = get_needs(client, h2, agent2)
    assert only_plugin(payload)["credentials"]
    assert payload["github"]["closed_at"] is None


@pytest.mark.usefixtures("github")
def test_put_repository_refusals_clearing_and_wrong_links(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    1. Bad urls → 422 invalid_url; another repository for a fixed role → 422
       fixed_repository; an undeclared role → 404 unknown_role
    2. A made-up link, another agent's link and a catalog skill's link → 404
       plugin_not_found; a stranger can't reach the agent at all
    3. ``null`` clears a choice and takes a confirmation back
    4. A superuser who isn't the owner → 403 owner_only
    5. A switched-off plugin leaves the checklist, yet its repository can be set
    """
    su = superuser_token_headers
    _, h, agent_id = _owner_agent(client, su)
    _, plugin = sync_needs_plugin(
        client, su, "needs-put", _repos(FIXED_SPECS, CHOSEN_SHOP)
    )
    install(client, h, agent_id, plugin["id"])
    link_id = only_plugin(get_needs(client, h, agent_id))["link_id"]

    def put(role: str, url: str | None, *, link: str = link_id, who=h) -> httpx.Response:
        return put_repository(client, who, agent_id, link, role, url)

    # ── Phase 1: the body ─────────────────────────────────────────────
    for bad in ("not a url", "http://github.com/acme/shop", "https://github.com/acme",
                "https://user:pw@github.com/acme/shop", "https://gitlab.example.com/acme/shop"):
        r = put("shop", bad)
        assert error(r) == (422, "invalid_url"), (bad, r.text)
        assert r.json()["detail"]["message"] == (
            "Enter a GitHub repository, like https://github.com/owner/repo."
        )
    r = put("specs", SHOP)
    assert error(r) == (422, "fixed_repository")
    assert r.json()["detail"]["message"] == "The plugin sets this repository itself."
    r = put("nope", SHOP)
    assert error(r) == (404, "unknown_role")
    assert r.json()["detail"]["message"] == (
        "This plugin doesn't ask for a repository named 'nope'."
    )
    assert statuses(get_needs(client, h, agent_id)) == {
        "specs": "needs_choice", "shop": "needs_choice",
    }

    # ── Phase 2: wrong links ──────────────────────────────────────────
    assert error(put("shop", SHOP, link=str(uuid.uuid4()))) == (404, "plugin_not_found")
    other_agent = create_agent_via_api(client, h)["id"]
    drain_tasks()
    install(client, h, other_agent, plugin["id"])
    other_link = only_plugin(get_needs(client, h, other_agent))["link_id"]
    assert error(put("shop", SHOP, link=other_link)) == (404, "plugin_not_found")

    dev, dev_h = make_developer(client, su)
    dev_agent, dev_env = make_agent_with_env(client, dev_h, "needs-skill-src")
    write_skill(dev_env, "needs-skill", description="A skill.")
    publish_skill(client, dev_h, dev_agent, "needs-skill", visibility="public")
    package_uuid = list_skill_catalog(client, dev_h)[0]["id"]
    install_skill(client, h, agent_id, package_uuid)
    skill_link = next(
        row["id"] for row in list_agent_plugins(client, h, agent_id)
        if row["id"] != link_id
    )
    assert error(put("shop", SHOP, link=skill_link)) == (404, "plugin_not_found")

    _, stranger = create_random_user_with_headers(client)
    r = put("shop", SHOP, who=stranger)
    assert r.status_code in (403, 404), r.text
    assert statuses(get_needs(client, h, agent_id)) == {
        "specs": "needs_choice", "shop": "needs_choice",
    }

    # ── Phase 3: confirm, choose, clear ───────────────────────────────
    r = put("specs", SPECS)
    assert _by_role(r.json())["specs"]["status"] == "needs_sign_in"
    r = put("shop", SHOP + ".git/")
    body = _by_role(r.json())
    assert body["shop"]["status"] == "needs_sign_in"
    assert (body["shop"]["url"], body["shop"]["owner"]) == (SHOP, "acme")
    assert _by_role(put("shop", None).json())["shop"]["status"] == "needs_choice"
    assert _by_role(put("specs", None).json())["specs"]["status"] == "needs_choice"

    # ── Phase 4: only the owner ───────────────────────────────────────
    r = put("shop", SHOP, who=su)
    assert error(r) == (403, "owner_only")
    assert r.json()["detail"]["message"] == "Only the agent's owner can do this."
    assert statuses(get_needs(client, h, agent_id))["shop"] == "needs_choice"

    # ── Phase 5: switched off ─────────────────────────────────────────
    r = client.put(
        f"{settings.API_V1_STR}/llm-plugins/agents/{agent_id}/plugins/{link_id}",
        headers=h, json={"disabled": True},
    )
    assert r.status_code == 200, r.text
    assert get_needs(client, h, agent_id)["plugins"] == []
    r = put("shop", SHOP)
    assert r.status_code == 200, r.text
    assert _by_role(r.json())["shop"]["status"] == "needs_sign_in"


@pytest.mark.usefixtures("github")
def test_allow_again_owner_superuser_and_a_live_outsider_run(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    1. Somebody else used the agent → ``closed_at`` is set
    2. A superuser who isn't the owner, and a stranger, can't allow it again
    3. While the outsider run is live the owner gets 409 run_live and it stays closed
    4. After it, the owner's call answers the whole checklist with ``closed_at`` null
    """
    su = superuser_token_headers
    _, h, agent_id = _owner_agent(client, su)
    _, plugin = sync_needs_plugin(client, su, "needs-gate", _repos(FIXED_SPECS))
    install(client, h, agent_id, plugin["id"])
    assert get_needs(client, h, agent_id)["github"]["closed_at"] is None

    # ── Phase 1 ───────────────────────────────────────────────────────
    close_gate(agent_id)
    assert get_needs(client, h, agent_id)["github"]["closed_at"] is not None

    # ── Phase 2 ───────────────────────────────────────────────────────
    r = allow_again(client, su, agent_id)
    assert error(r) == (403, "owner_only")
    _, stranger = create_random_user_with_headers(client)
    assert allow_again(client, stranger, agent_id).status_code in (403, 404)
    assert get_needs(client, h, agent_id)["github"]["closed_at"] is not None

    # ── Phase 3 ───────────────────────────────────────────────────────
    with run_gate.someone_else_run(uuid.UUID(agent_id)):
        r = allow_again(client, h, agent_id)
        assert error(r) == (409, "run_live")
        assert r.json()["detail"]["message"] == (
            "Someone else is still using this agent. Try again when that has finished."
        )
        assert get_needs(client, h, agent_id)["github"]["closed_at"] is not None

    # ── Phase 4 ───────────────────────────────────────────────────────
    r = allow_again(client, h, agent_id)
    assert r.status_code == 200, r.text
    assert r.json()["github"]["closed_at"] is None
    assert only_plugin(r.json())["plugin"].startswith("needs-gate@")
    assert get_needs(client, h, agent_id)["github"]["closed_at"] is None


@pytest.mark.usefixtures("github")
def test_needs_are_frozen_at_install_and_an_update_is_read_against_the_binding(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    1. Install with confirmation: the fixed read repo is confirmed; the chosen
       one is bound by PUT
    2. A new marketplace version is synced: nothing changes until Update
    3. Update to a version that widens read → write, adds a fixed repo and drops
       the chosen one → widened and new are ``needs_choice``, the dropped role is
       gone (PUT → unknown_role)
    4. Update to a version that narrows write → read again and brings the chosen
       role back: the kept bindings count again (read covers read), with no PUT
    """
    su = superuser_token_headers
    _, h, agent_id = _owner_agent(client, su)
    read_specs = {**FIXED_SPECS, "access": "read"}
    market, plugin = sync_needs_plugin(
        client, su, "needs-upd", _repos(read_specs, CHOSEN_SHOP), commit="c0ffee000001"
    )
    install(
        client, h, agent_id, plugin["id"],
        confirm=[{**CONFIRM_SPECS, "access": "read"}],
    )
    item = only_plugin(get_needs(client, h, agent_id))
    link_id = item["link_id"]
    assert {k: v["status"] for k, v in _by_role(item).items()} == {
        "specs": "needs_sign_in", "shop": "needs_choice",
    }
    assert put_repository(client, h, agent_id, link_id, "shop", SHOP).status_code == 200

    # ── Phase 2: a new version is out, the install is frozen ──────────
    wiki = {"role": "wiki", "url": "https://github.com/acme/wiki"}
    write_specs = {**FIXED_SPECS, "access": "write"}
    sync_needs_plugin(
        client, su, "needs-upd", _repos(write_specs, wiki), market=market, commit="c0ffee000002"
    )
    assert statuses(get_needs(client, h, agent_id)) == {
        "specs": "needs_sign_in", "shop": "needs_sign_in",
    }

    # ── Phase 3: Update ───────────────────────────────────────────────
    upgrade_agent_plugin(client, h, agent_id, link_id)
    payload = get_needs(client, h, agent_id)
    assert statuses(payload) == {"specs": "needs_choice", "wiki": "needs_choice"}
    assert _by_role(only_plugin(payload))["specs"]["access"] == "write"
    assert error(put_repository(client, h, agent_id, link_id, "shop", SHOP)) == (
        404, "unknown_role",
    )

    # ── Phase 4: narrowed, and the dropped role is back ───────────────
    sync_needs_plugin(
        client, su, "needs-upd", _repos(read_specs, CHOSEN_SHOP), market=market,
        commit="c0ffee000003",
    )
    upgrade_agent_plugin(client, h, agent_id, link_id)
    assert statuses(get_needs(client, h, agent_id)) == {
        "specs": "needs_sign_in", "shop": "needs_sign_in",
    }


@pytest.mark.usefixtures("github")
def test_an_install_from_before_needs_reads_them_off_the_row_only_for_the_same_bytes(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
) -> None:
    """
    1. An install without frozen needs whose bytes still match the marketplace
       row freezes the row's needs on the first read
    2. One whose marketplace row has moved on has no needs, until Update
    """
    su = superuser_token_headers
    _, h, agent_id = _owner_agent(client, su)
    market, plugin = sync_needs_plugin(client, su, "needs-lazy", _repos(CHOSEN_SHOP))
    install(client, h, agent_id, plugin["id"])
    link_id = list_agent_plugins(client, h, agent_id)[0]["id"]

    # ── Phase 1: same bytes ───────────────────────────────────────────
    make_link_pre_needs(db, link_id)
    assert statuses(get_needs(client, h, agent_id)) == {"shop": "needs_choice"}

    # ── Phase 2: the row moved on, the install didn't ─────────────────
    make_link_pre_needs(db, link_id)
    sync_needs_plugin(
        client, su, "needs-lazy", _repos(CHOSEN_SHOP, FIXED_SPECS), market=market,
        commit="c0ffee000002",
    )
    assert get_needs(client, h, agent_id)["plugins"] == []
    upgrade_agent_plugin(client, h, agent_id, link_id)
    assert statuses(get_needs(client, h, agent_id)) == {
        "shop": "needs_choice", "specs": "needs_choice",
    }


def test_a_superuser_who_is_not_the_owner_sees_nothing_identifying(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    github: FakeGitHub,
) -> None:
    """
    1. The owner signs in and confirms a covered repository → ready
    2. A superuser reads: no login, no url, owner or install link, status unknown
    3. The owner's own read is unchanged
    """
    su = superuser_token_headers
    user, h, agent_id = _owner_agent(client, su)
    api = GitHubApi(client, h, github)
    _, plugin = sync_needs_plugin(client, su, "needs-red", _repos(FIXED_SPECS, CHOSEN_SHOP))
    install(client, h, agent_id, plugin["id"], confirm=True)
    sign_in(db, api)
    github.install("acme", repositories=["specs"])
    link_id = only_plugin(get_needs(client, h, agent_id))["link_id"]
    put_repository(client, h, agent_id, link_id, "shop", SHOP)
    owner_view = get_needs(client, h, agent_id)
    assert owner_view["github"]["login"] == "octo"

    payload = get_needs(client, su, agent_id)
    assert payload["github"]["login"] is None
    assert payload["github"]["state"] == "connected"
    item = only_plugin(payload)
    assert {r["role"] for r in item["repositories"]} == {"specs", "shop"}
    for repo in item["repositories"]:
        assert repo["url"] is None and repo["owner"] is None
        assert repo["install_url"] is None
        assert repo["status"] == "unknown"
    assert "octo" not in str(payload) and "acme" not in str(payload)

    assert get_needs(client, h, agent_id) == owner_view


def test_deleting_the_agent_or_its_owner_takes_the_checklist_with_it(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    github: FakeGitHub,
) -> None:
    """
    1. An agent with a bound repository is deleted → its checklist is 404
    2. The owner, signed in to GitHub and with another such agent, is deleted by
       a superuser → 200, and the agent is gone
    """
    su = superuser_token_headers
    user, h, agent_id = _owner_agent(client, su)
    api = GitHubApi(client, h, github)
    _, plugin = sync_needs_plugin(client, su, "needs-del", _repos(FIXED_SPECS))
    install(client, h, agent_id, plugin["id"], confirm=True)
    sign_in(db, api)
    second = create_agent_via_api(client, h)["id"]
    drain_tasks()
    install(client, h, second, plugin["id"], confirm=True)
    assert statuses(get_needs(client, h, agent_id)) == {"specs": "needs_access"}

    r = client.delete(f"{settings.API_V1_STR}/agents/{agent_id}", headers=h)
    assert r.status_code == 200, r.text
    assert checked(client.get(needs_url(agent_id), headers=h)).status_code == 404

    assert statuses(get_needs(client, h, second)) == {"specs": "needs_access"}
    r = client.delete(f"{settings.API_V1_STR}/users/{user['id']}", headers=su)
    assert r.status_code == 200, r.text
    assert client.get(needs_url(second), headers=su).status_code == 404


@pytest.mark.usefixtures("github")
def test_the_owner_confirms_only_what_was_shown_them(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    1. PUT with a url and no ``access`` → 422; a wrong ``access`` → 409 ``changed``
       and nothing stored; ``null`` needs none
    2. Install: a confirmation that differs in access binds nothing; one that
       matches (any letter case of the url) binds that role only; a chosen role
       and a role the plugin doesn't have are ignored
    3. The plugin widens a chosen repository to write, the owner Updates and
       confirms what they saw (read) → 409 ``changed``; what they see now → 200
    """
    su = superuser_token_headers
    _, h, agent_id = _owner_agent(client, su)
    market, plugin = sync_needs_plugin(
        client, su, "needs-shown", _repos(FIXED_SPECS, CHOSEN_SHOP), commit="c0ffee000001"
    )
    install(client, h, agent_id, plugin["id"])
    link_id = only_plugin(get_needs(client, h, agent_id))["link_id"]

    # ── Phase 1: PUT ──────────────────────────────────────────────────
    r = put_repository(client, h, agent_id, link_id, "specs", SPECS, access=None)
    assert r.status_code == 422, r.text
    r = put_repository(client, h, agent_id, link_id, "specs", SPECS, access="read")
    assert error(r) == (409, "changed")
    assert r.json()["detail"]["message"] == (
        "The plugin changed what it asks for. Check it and try again."
    )
    assert statuses(get_needs(client, h, agent_id))["specs"] == "needs_choice"
    r = put_repository(client, h, agent_id, link_id, "specs", SPECS, access="write")
    assert r.status_code == 200, r.text
    r = put_repository(client, h, agent_id, link_id, "specs", None, access=None)
    assert _by_role(r.json())["specs"]["status"] == "needs_choice"

    # ── Phase 2: install ──────────────────────────────────────────────
    shown = {"role": "specs", "url": SPECS, "access": "write"}

    def installed(confirm: list[dict]) -> dict[str, str]:
        agent = create_agent_via_api(client, h)["id"]
        drain_tasks()
        install(client, h, agent, plugin["id"], confirm=confirm)
        return statuses(get_needs(client, h, agent))

    assert installed([{**shown, "access": "read"}])["specs"] == "needs_choice"
    assert installed([{**shown, "url": SPECS + "-other"}])["specs"] == "needs_choice"
    both = installed([
        {**shown, "url": SPECS.replace("acme", "ACME") + ".git"},
        {"role": "shop", "url": SHOP, "access": "read"},
        {"role": "nope", "url": SPECS, "access": "write"},
    ])
    assert both == {"specs": "needs_sign_in", "shop": "needs_choice"}

    # ── Phase 3: the plugin changed under the owner ───────────────────
    assert put_repository(client, h, agent_id, link_id, "shop", SHOP).status_code == 200
    wide = {**CHOSEN_SHOP, "access": "write"}
    sync_needs_plugin(
        client, su, "needs-shown", _repos(FIXED_SPECS, wide), market=market,
        commit="c0ffee000002",
    )
    upgrade_agent_plugin(client, h, agent_id, link_id)
    r = put_repository(client, h, agent_id, link_id, "shop", SHOP, access="read")
    assert error(r) == (409, "changed")
    assert statuses(get_needs(client, h, agent_id))["shop"] == "needs_choice"
    r = put_repository(client, h, agent_id, link_id, "shop", SHOP, access="write")
    assert r.status_code == 200, r.text


@pytest.mark.usefixtures("github")
def test_an_orphaned_or_unsupported_plugin_is_not_on_the_checklist(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    1. A plugin the platform can't install any more (the entry turned
       unsupported) leaves the checklist, and PUT answers 404 for it
    2. So does one whose marketplace was deleted (``plugin_id`` NULL)
    """
    su = superuser_token_headers
    _, h, agent_id = _owner_agent(client, su)
    market, plugin = sync_needs_plugin(client, su, "needs-gone", _repos(CHOSEN_SHOP))
    other_market, other = sync_needs_plugin(client, su, "needs-other", _repos(FIXED_SPECS))
    install(client, h, agent_id, plugin["id"])
    install(client, h, agent_id, other["id"])
    payload = get_needs(client, h, agent_id)
    links = {p["plugin"].split("@")[0]: p["link_id"] for p in payload["plugins"]}
    assert set(links) == {"needs-gone", "needs-other"}

    # ── Phase 1: unsupported ──────────────────────────────────────────
    sync_needs_plugin(
        client, su, "needs-gone", needs_manifest(), market=market, commit="c0ffee000002",
        entry={"name": "needs-gone", "source": {"source": "npm", "package": "x"}},
    )
    payload = get_needs(client, h, agent_id)
    assert [p["plugin"].split("@")[0] for p in payload["plugins"]] == ["needs-other"]
    r = put_repository(client, h, agent_id, links["needs-gone"], "shop", SHOP, "read")
    assert error(r) == (404, "plugin_not_found")

    # ── Phase 2: the marketplace is deleted ───────────────────────────
    delete_marketplace(client, su, other_market["id"])
    assert get_needs(client, h, agent_id)["plugins"] == []
    r = put_repository(client, h, agent_id, links["needs-other"], "specs", SPECS, "write")
    assert error(r) == (404, "plugin_not_found")
