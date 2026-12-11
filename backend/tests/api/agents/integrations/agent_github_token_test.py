"""The GitHub token an agent's ``gh`` and ``git`` ask for (plugin-requirements-cloud §4.1).

``POST /agent/github/token`` is called from inside the agent's container with its
environment token. It hands out the owner's token only while the owner runs the
agent, only for a repository a plugin of the agent needs and the owner confirmed.
Every refusal is a sentence the ``gh`` wrapper prints as it is, so codes, messages
and the order of the checks are pinned exactly. GitHub is a fake
(``tests/utils/fake_github.py``); the owner's lease is taken the way a live run
takes it (``run_gate.owner_run``).

Scenarios:
  1. Every refusal of §4.1 in its order, each with everything after it also wrong,
     down to the token itself
  2. A confirmed read-only repository serves reads and never writes
  3. GitHub that can't be reached → 503 + Retry-After; a bad repository name → 422
  4. Somebody else starts while GitHub is asked: the answer is refused
  5. Whose token: another agent's env token, a mismatched env id, the legacy
     opaque token, no token at all
  6. Nothing secret in the log, and the audit line says what was decided
"""
import logging
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from app.models import AgentEnvironment
from app.services.agents import run_gate
from tests.utils.agent_env import create_env_with_token
from tests.utils.fake_github import (
    CLIENT_ID,
    FakeGitHub,
    GitHubApi,
    age_coverage,
    edit_account,
    expire_access,
    fake_github,
    github_json,
    sign_in,
)
from tests.utils.fixtures import CREATE_SESSION_TARGETS_BASE, patched_create_sessions
from tests.utils.plugin_needs import (
    CHOSEN_SHOP,
    FIXED_SPECS,
    SHOP,
    SPECS,
    allow_again,
    get_needs,
    install,
    needs_manifest,
    only_plugin,
    put_repository,
    sync_needs_plugin,
)
from tests.utils.run_gate import close_gate, live_leases, reset_leases
from tests.utils.skill_catalog import make_agent_with_env, make_developer

TOKEN_URL = f"{settings.API_V1_STR}/agent/github/token"
FINISH = "Ask the user to finish setup by the message box, then run this command again."

OFF = "GitHub isn't available on this Cinna."
SOMEONE_ELSE = (
    "Someone other than the owner has used this agent, so Cinna doesn't give it "
    "GitHub access. The owner can allow it again in the agent's Addons tab."
)
NO_OWNER_RUN = (
    "Cinna gives this agent GitHub access only while its owner is running it. "
    "Ask the owner to say continue in a chat."
)
ONE_AT_A_TIME = (
    "Cinna gives GitHub access one repository at a time. Name it with -R owner/repo."
)
NOT_CONNECTED = f"GitHub isn't connected. {FINISH}"
EXPIRED = f"The GitHub sign-in has expired. {FINISH}"
UNREACHABLE = "GitHub could not be reached. Try again in a moment."
BAD_NAME = "Cinna could not read that repository name."


def _undeclared(repo: str) -> str:
    return (
        f"No plugin of this agent needs {repo}, so Cinna doesn't give it access. "
        f"If it's public, read it with: git clone https://github.com/{repo}"
    )


def _unconfirmed(repo: str) -> str:
    return f"The owner hasn't confirmed {repo} for this agent yet. {FINISH}"


def _no_app(repo: str) -> str:
    return f"Cinna's GitHub app can't reach {repo} yet. {FINISH}"


READ_ONLY = {"role": "shop", "url": SHOP, "access": "read", "description": "Shop"}


@pytest.fixture(autouse=True)
def leases_are_ours(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Leases are process-global; each scenario gives its own back."""
    reset_leases()
    monkeypatch.setattr(
        run_gate, "_started_at", datetime.now(UTC) - timedelta(days=1)
    )
    yield
    left = live_leases()
    reset_leases()
    assert left == {}


@pytest.fixture
def github(db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    with (
        patched_create_sessions(db, CREATE_SESSION_TARGETS_BASE),
        fake_github(monkeypatch) as fake,
    ):
        yield fake


class World:
    """An owner whose agent has a plugin that needs ``acme/specs`` (write) and
    ``acme/shop`` (read), nothing confirmed, nobody signed in to GitHub."""

    def __init__(
        self,
        client: TestClient,
        db: Session,
        su: dict[str, str],
        github: FakeGitHub,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.client, self.db, self.su, self.github = client, db, su, github
        self.monkeypatch = monkeypatch
        self.owner, self.headers = make_developer(client, su)
        self.agent_id, _ = make_agent_with_env(client, self.headers, "gh-token-agent")
        _, plugin = sync_needs_plugin(
            client, su, "token-plugin", needs_manifest(repositories=[FIXED_SPECS, READ_ONLY])
        )
        install(client, self.headers, self.agent_id, plugin["id"])
        self.link_id = only_plugin(get_needs(client, self.headers, self.agent_id))["link_id"]
        self.api = GitHubApi(client, self.headers, github)
        _, self.env_headers = create_env_with_token(db, self.agent_id, self.owner["id"])

    def ask(
        self,
        repo: str | None,
        op: str = "read",
        headers: dict[str, str] | None = None,
        **extra,
    ) -> httpx.Response:
        r = self.client.post(
            TOKEN_URL,
            headers=headers or self.env_headers,
            json={"repo": repo, "op": op, **extra},
        )
        assert r.headers.get("cache-control") == "no-store", r.status_code
        if r.status_code != 200:
            self.github.assert_no_secret_in(r.text)
        return r

    def refused(
        self, repo: str | None, op: str = "read", *, owner_runs: bool = True
    ) -> tuple[int, str, str]:
        """``(status, code, message)`` of a refusal; the owner is running by default."""
        if owner_runs:
            with run_gate.owner_run(uuid.UUID(self.agent_id)):
                r = self.ask(repo, op)
        else:
            r = self.ask(repo, op)
        assert r.status_code != 200, r.text
        detail = r.json()["detail"]
        return r.status_code, detail["code"], detail["message"]

    def confirm(self, role: str, url: str, access: str | None = "auto") -> None:
        r = put_repository(self.client, self.headers, self.agent_id, self.link_id, role, url, access)
        assert r.status_code == 200, r.text

    def sign_in(self) -> None:
        sign_in(self.db, self.api)

    def open_gate(self) -> None:
        """After somebody else used the agent: the owner allows it again."""
        r = allow_again(self.client, self.headers, self.agent_id)
        assert r.status_code == 200, r.text

    def server_off(self) -> None:
        self.monkeypatch.setattr(settings, "GITHUB_APP_CLIENT_ID", "")

    def server_on(self) -> None:
        self.monkeypatch.setattr(settings, "GITHUB_APP_CLIENT_ID", CLIENT_ID)


@pytest.fixture
def world(
    client: TestClient,
    db: Session,
    superuser_token_headers: dict[str, str],
    github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> World:
    return World(client, db, superuser_token_headers, github, monkeypatch)


# ── 1. Every refusal, in order ──────────────────────────────────────────────


def test_every_refusal_of_the_plan_in_its_order_down_to_the_token(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """
    Each step fixes the one thing the previous answer named; everything after it
    is still wrong, so the next answer proves the order.

    1. GitHub off (and the gate closed, no repository named) → unavailable: off
    2. GitHub on → someone else has used the agent
    3. Allowed again, but the owner isn't running it → owner must be running
    4. Owner running, no repository named → one repository at a time
    5. A repository no plugin needs → undeclared, with the clone hint
    6. Write on a repository the plugin only reads → reading only
    7. Declared but unconfirmed → the owner hasn't confirmed it
    8. Confirmed, not signed in to GitHub → sign_in
    9. Signed in, the app can't reach it → install, naming the owner
    10. The app is let in → the token, login, name, email and expiry
    11. GitHub ends the sign-in → reconnect
    """
    w, github = world, world.github
    close_gate(w.agent_id)
    w.server_off()
    assert w.refused(None, owner_runs=False) == (403, "unavailable", OFF)

    # ── Phase 2 ───────────────────────────────────────────────────────
    w.server_on()
    assert w.refused(None, owner_runs=False) == (403, "unavailable", SOMEONE_ELSE)
    # A live owner run does not outrank it.
    assert w.refused(None) == (403, "unavailable", SOMEONE_ELSE)

    # ── Phase 3 ───────────────────────────────────────────────────────
    w.open_gate()
    assert w.refused(None, owner_runs=False) == (403, "unavailable", NO_OWNER_RUN)
    assert w.refused("acme/specs", "write", owner_runs=False) == (
        403, "unavailable", NO_OWNER_RUN,
    )

    # ── Phase 4 ───────────────────────────────────────────────────────
    assert w.refused(None) == (403, "not_declared", ONE_AT_A_TIME)

    # ── Phase 5 ───────────────────────────────────────────────────────
    assert w.refused("acme/other") == (403, "not_declared", _undeclared("acme/other"))
    assert w.refused("someone-else/specs", "write") == (
        403, "not_declared", _undeclared("someone-else/specs"),
    )

    # ── Phase 6 ───────────────────────────────────────────────────────
    assert w.refused("acme/shop", "write") == (
        403, "not_declared", "The plugin needs acme/shop for reading only.",
    )

    # ── Phase 7 ───────────────────────────────────────────────────────
    assert w.refused("acme/specs", "write") == (
        403, "not_declared", _unconfirmed("acme/specs"),
    )
    assert w.refused("acme/shop") == (403, "not_declared", _unconfirmed("acme/shop"))

    # ── Phase 8 ───────────────────────────────────────────────────────
    w.confirm("specs", SPECS)
    status, code, message = w.refused("acme/specs", "write")
    assert (status, code, message) == (409, "sign_in", NOT_CONNECTED)
    assert github.count() == 0, "GitHub is not asked of a user who is not signed in"

    # ── Phase 9 ───────────────────────────────────────────────────────
    w.sign_in()
    with run_gate.owner_run(uuid.UUID(w.agent_id)):
        r = w.ask("acme/specs", "write")
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == {
        "code": "install", "message": _no_app("acme/specs"), "owner": "acme",
    }
    assert "access_token" not in r.text

    # ── Phase 10 ──────────────────────────────────────────────────────
    github.install("acme", repositories=["specs"])
    age_coverage(w.db, w.owner["id"], 120)
    with caplog.at_level(logging.INFO), run_gate.owner_run(uuid.UUID(w.agent_id)):
        r = w.ask("acme/specs", "write")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token"] == github.access_token
    assert body["login"] == "octo"
    assert body["email"].endswith("+octo@users.noreply.github.com")
    assert body["name"]
    assert isinstance(body["expires_at"], int) and body["expires_at"] > int(
        datetime.now(UTC).timestamp()
    )
    assert set(body) == {"token", "login", "name", "email", "expires_at"}
    # The token lives only in that answer.
    assert github.access_token not in caplog.text
    assert "outcome=given" in caplog.text and "repo=acme/specs op=write" in caplog.text

    # ── Phase 11 ──────────────────────────────────────────────────────
    edit_account(w.db, w.owner["id"], state="revoked")
    assert w.refused("acme/specs", "write") == (409, "reconnect", EXPIRED)


def test_the_gate_is_checked_before_the_repository_and_everything_after_it(
    world: World,
) -> None:
    """A refused gate never says anything about repositories: no leak of which
    names a plugin declares to a run that isn't the owner's."""
    w = world
    w.confirm("specs", SPECS)
    for repo in (None, "acme/specs", "acme/unknown", "not a repo"):
        assert w.refused(repo, owner_runs=False) == (403, "unavailable", NO_OWNER_RUN)
    close_gate(w.agent_id)
    for repo in (None, "acme/specs", "acme/unknown", "not a repo"):
        assert w.refused(repo) == (403, "unavailable", SOMEONE_ELSE)
    # GitHub off outranks them all.
    w.server_off()
    for repo in (None, "acme/specs", "not a repo"):
        assert w.refused(repo) == (403, "unavailable", OFF)


# ── 2. What the owner confirmed ─────────────────────────────────────────────


def test_a_confirmed_read_only_repository_serves_reads_and_never_writes(world: World) -> None:
    """
    1. Confirmed read-only repository: a read goes on to GitHub (``sign_in`` here)
    2. A write is refused for reading only, however it was confirmed
    """
    w = world
    w.confirm("shop", SHOP)
    assert w.refused("acme/shop", "read")[:2] == (409, "sign_in")
    assert w.refused("acme/shop", "write") == (
        403, "not_declared", "The plugin needs acme/shop for reading only.",
    )


def test_the_repository_name_is_matched_as_the_plugin_wrote_it(world: World) -> None:
    """The sentence names exactly the validated repository the command gave."""
    w = world
    assert w.refused("ACME/Other.repo-1") == (
        403, "not_declared", _undeclared("ACME/Other.repo-1"),
    )
    w.confirm("specs", SPECS)
    # Case-insensitive on GitHub: still the plugin's repository.
    assert w.refused("Acme/Specs")[:2] == (409, "sign_in")


def test_a_repository_the_owner_chose_counts_once_chosen(
    world: World, superuser_token_headers: dict[str, str]
) -> None:
    """A role the plugin leaves to the owner needs nothing until the owner chooses."""
    w = world
    _, plugin = sync_needs_plugin(
        w.client, superuser_token_headers, "choosy", needs_manifest(repositories=[CHOSEN_SHOP])
    )
    install(w.client, w.headers, w.agent_id, plugin["id"])
    link = next(
        p["link_id"]
        for p in get_needs(w.client, w.headers, w.agent_id)["plugins"]
        if p["plugin"].startswith("choosy@")
    )
    assert w.refused("acme/mine") == (403, "not_declared", _undeclared("acme/mine"))
    r = put_repository(w.client, w.headers, w.agent_id, link, "shop", "https://github.com/acme/mine")
    assert r.status_code == 200, r.text
    assert w.refused("acme/mine")[:2] == (409, "sign_in")


# ── 3. GitHub that fails; a name that isn't one ─────────────────────────────


def test_github_that_cannot_be_reached_is_503_with_retry_after(world: World) -> None:
    """
    1. Confirmed, signed in, the access token about to expire, GitHub's refresh
       answers 503 → 503 ``unavailable`` + ``Retry-After: 5``
    2. GitHub answers again → the token (the sign-in was kept)
    """
    w, github = world, world.github
    w.confirm("specs", SPECS)
    w.sign_in()
    github.install("acme", repositories=["specs"])
    age_coverage(w.db, w.owner["id"], 120)
    get_needs(w.client, w.headers, w.agent_id)  # the owner's read learns the app is in
    expire_access(w.db, w.owner["id"], minutes_left=1)
    github.reply("refresh", github_json({"error": "oops"}, 503))

    with run_gate.owner_run(uuid.UUID(w.agent_id)):
        r = w.ask("acme/specs")
    assert r.status_code == 503, r.text
    assert r.headers["retry-after"] == "5"
    assert r.json()["detail"] == {"code": "unavailable", "message": UNREACHABLE}

    with run_gate.owner_run(uuid.UUID(w.agent_id)):
        r = w.ask("acme/specs")
    assert r.status_code == 200, r.text
    assert r.json()["token"] == github.access_token


@pytest.mark.parametrize(
    "repo",
    ["", "acme", "acme/", "/specs", "a/b/c", "acme/spe cs", "https://github.com/acme/specs",
     "acme/specs\n", "../..", "./.", "x" * 300 + "/y"],
)
def test_a_name_that_is_not_a_repository_is_422_with_nothing_echoed(
    world: World, repo: str
) -> None:
    """422 ``invalid_request``, and the bad value is not in the sentence."""
    w = world
    status, code, message = w.refused(repo)
    assert (status, code, message) == (422, "invalid_request", BAD_NAME)


def test_a_body_without_an_op_or_with_a_wrong_one_is_rejected_by_validation(
    world: World,
) -> None:
    """``op`` is read or write; anything else never reaches the decision."""
    w = world
    with run_gate.owner_run(uuid.UUID(w.agent_id)):
        for body in ({"repo": "acme/specs"}, {"repo": "acme/specs", "op": "admin"}):
            r = w.client.post(TOKEN_URL, headers=w.env_headers, json=body)
            assert r.status_code == 422, r.text
            assert "token" not in r.json()


# ── 4. Somebody else starts while GitHub is asked ───────────────────────────


def test_somebody_else_starting_while_github_is_asked_gets_no_token(world: World) -> None:
    """The gate is checked again right before answering: a run of someone else
    that starts (and is marked) during the GitHub call closes the answer."""
    w, github = world, world.github
    w.confirm("specs", SPECS)
    w.sign_in()
    github.install("acme", repositories=["specs"])
    age_coverage(w.db, w.owner["id"], 120)
    github.during("installations", lambda: close_gate(w.agent_id))

    with run_gate.owner_run(uuid.UUID(w.agent_id)):
        r = w.ask("acme/specs")
    assert github.count("installations") >= 1
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == {"code": "unavailable", "message": SOMEONE_ELSE}
    assert github.access_token not in r.text
    # …and it stays closed for the owner.
    assert w.refused("acme/specs") == (403, "unavailable", SOMEONE_ELSE)


def test_the_declaration_changing_while_github_is_asked_gets_no_token(world: World) -> None:
    """The declaration is checked again right before answering."""
    w, github = world, world.github
    w.confirm("specs", SPECS)
    w.sign_in()
    github.install("acme", repositories=["specs"])
    age_coverage(w.db, w.owner["id"], 120)

    from app.services.github import agent_token_service as service

    real = service.repository_grant
    withdrawn = {"on": False}

    def grant(session, agent_id, full_name):  # noqa: ANN001
        found = real(session, agent_id, full_name)
        return found.__class__(declared=None, confirmed=None) if withdrawn["on"] else found

    w.monkeypatch.setattr(service, "repository_grant", grant)
    github.during("installations", lambda: withdrawn.update(on=True))
    with run_gate.owner_run(uuid.UUID(w.agent_id)):
        r = w.ask("acme/specs")
    assert r.status_code == 403, r.text
    assert github.access_token not in r.text


# ── 5. Whose environment token ──────────────────────────────────────────────


def test_another_agents_env_token_is_that_agents_answer_not_this_ones(
    world: World,
) -> None:
    """
    1. Another agent of the same owner, its own env token, owner running it: it
       declares nothing, so the sentence is the undeclared one, whatever the
       first agent declares or the owner confirmed
    2. Its token with this agent's env id (and the other way round) → 403, and no
       detail code: that is env auth, not the token endpoint
    """
    w = world
    w.confirm("specs", SPECS)
    other_id, _ = make_agent_with_env(w.client, w.headers, "other-agent")
    _, other_headers = create_env_with_token(w.db, other_id, w.owner["id"])

    with run_gate.owner_run(uuid.UUID(other_id)):
        r = w.ask("acme/specs", headers=other_headers)
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == {
        "code": "not_declared", "message": _undeclared("acme/specs"),
    }
    # The first agent's lease does nothing for the other.
    with run_gate.owner_run(uuid.UUID(w.agent_id)):
        r = w.ask("acme/specs", headers=other_headers)
    assert r.json()["detail"]["message"] == NO_OWNER_RUN

    crossed = {**other_headers, "X-Agent-Env-Id": w.env_headers["X-Agent-Env-Id"]}
    for headers in (crossed, {**w.env_headers, "X-Agent-Env-Id": other_headers["X-Agent-Env-Id"]}):
        with run_gate.owner_run(uuid.UUID(w.agent_id)):
            r = w.ask("acme/specs", headers=headers)
        assert r.status_code == 403, r.text
        assert isinstance(r.json()["detail"], str)


def test_a_legacy_opaque_env_token_gets_the_same_decision_until_it_is_switched_off(
    world: World,
) -> None:
    """
    1. A pre-hardening container's opaque token (no hash) with its env id → the
       same decisions as any env token
    2. With the grace path off → 401 and a plain-text detail (the wrapper says
       "Cinna could not answer for GitHub just now")
    """
    w = world
    opaque = f"legacy-opaque-{uuid.uuid4().hex}"
    env = AgentEnvironment(
        agent_id=uuid.UUID(w.agent_id),
        env_name=settings.DEFAULT_AGENT_ENV_NAME,
        status="running",
        is_active=True,
        config={"auth_token": opaque},
        auth_token_hash=None,
    )
    w.db.add(env)
    w.db.flush()
    legacy = {"Authorization": f"Bearer {opaque}", "X-Agent-Env-Id": str(env.id)}

    r = w.ask("acme/specs", headers=legacy)
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == {"code": "unavailable", "message": NO_OWNER_RUN}
    with run_gate.owner_run(uuid.UUID(w.agent_id)):
        r = w.ask("acme/other", headers=legacy)
    assert r.json()["detail"] == {"code": "not_declared", "message": _undeclared("acme/other")}

    w.monkeypatch.setattr(settings, "AGENT_ENV_TOKEN_ACCEPT_LEGACY", False)
    with run_gate.owner_run(uuid.UUID(w.agent_id)):
        r = w.ask("acme/specs", headers=legacy)
    assert r.status_code == 401, r.text
    assert isinstance(r.json()["detail"], str)


def test_no_token_a_wrong_token_and_a_user_token_are_not_answered_by_the_endpoint(
    world: World,
) -> None:
    """Env auth fails before anything is decided: no ``{code, message}`` detail,
    and the owner's own user token is no environment token."""
    w = world
    body = {"repo": "acme/specs", "op": "read"}
    with run_gate.owner_run(uuid.UUID(w.agent_id)):
        for headers in (
            {},
            {"Authorization": "Bearer nonsense", "X-Agent-Env-Id": w.env_headers["X-Agent-Env-Id"]},
            {**w.headers, "X-Agent-Env-Id": w.env_headers["X-Agent-Env-Id"]},
            {"X-Agent-Env-Id": w.env_headers["X-Agent-Env-Id"]},
        ):
            r = w.client.post(TOKEN_URL, headers=headers, json=body)
            assert r.status_code in (401, 403), (headers, r.text)
            assert not isinstance(r.json().get("detail"), dict), r.text


# ── 6. The log ──────────────────────────────────────────────────────────────


def test_the_audit_line_names_agent_env_repo_op_outcome_and_never_a_token(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    w, github = world, world.github
    w.confirm("specs", SPECS)
    w.sign_in()
    github.install("acme", repositories=["specs"])
    age_coverage(w.db, w.owner["id"], 120)
    env_id = w.env_headers["X-Agent-Env-Id"]
    with caplog.at_level(logging.INFO, logger="app.services.github.agent_token_service"):
        w.refused("acme/specs", owner_runs=False)
        with run_gate.owner_run(uuid.UUID(w.agent_id)):
            assert w.ask("acme/specs").status_code == 200
            w.ask("not a repo")
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("github token:")]
    assert len(lines) == 3, lines
    assert f"agent={w.agent_id} env={env_id} repo=acme/specs op=read outcome=unavailable" in lines[0]
    assert "outcome=given" in lines[1] and "repo=acme/specs" in lines[1]
    # An invalid name is not logged as given.
    assert "repo=- op=read outcome=invalid_request" in lines[2]
    github.assert_no_secret_in(caplog.text)
    assert "not a repo" not in caplog.text
