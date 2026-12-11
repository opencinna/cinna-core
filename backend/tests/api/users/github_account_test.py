"""A user's GitHub account: sign-in, refresh, installations, repositories, sign-out.

What needs several real database connections (two refreshes at once, the pool)
is in ``github_account_concurrency_test.py``.
"""
import asyncio
import logging
import threading
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from app.core.security import encrypt_field
from app.services.github import device_flow_service
from tests.utils.fake_github import (
    FakeGitHub,
    GitHubApi,
    age_coverage,
    edit_account,
    edit_flow,
    expire_access,
    fake_github,
    github_json,
    github_raw,
    github_rows,
    make_poll_due,
    reset_github_state,
    set_coverage_budget,
    sign_in,
    start_sign_in,
    utcnow,
)
from tests.utils.fixtures import CREATE_SESSION_TARGETS_BASE, patched_create_sessions
from tests.utils.user import create_random_user_with_headers

NEEDS_AGENT_STUBS = False

INSTALL_URL = "https://github.com/apps/opencinna/installations/new"
ERRORS = {
    "flow_not_found": (404, "This sign-in is no longer there. Start again."),
    "github_off": (404, "GitHub isn't available on this Cinna."),
    "sign_in": (409, "Sign in to GitHub first."),
    "reconnect": (409, "The GitHub sign-in has expired. Reconnect GitHub."),
    "github_unreachable": (
        502, "GitHub could not be reached. Try again in a moment.",
    ),
    "too_many_tries": (
        429, "Too many sign-ins were started. Try again in a few minutes.",
    ),
}


def assert_refused(r: httpx.Response, code: str) -> None:
    status, message = ERRORS[code]
    assert r.status_code == status, r.text
    assert r.json()["detail"] == {"code": code, "message": message}


def assert_state(r: httpx.Response, state: str) -> None:
    assert (r.status_code, r.json()) == (200, {"state": state})


@pytest.fixture
def github(
    db: Session, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> Iterator[FakeGitHub]:
    """Every test here also checks that nothing secret was logged."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(device_flow_service, "_USER_READ_PAUSE_SECONDS", 0)
    with (
        patched_create_sessions(db, CREATE_SESSION_TARGETS_BASE),
        fake_github(monkeypatch) as fake,
    ):
        yield fake
        # By phase: in teardown ``caplog.text`` no longer has the test's own.
        records = [r for when in ("setup", "call") for r in caplog.get_records(when)]
        assert any(r.levelno < logging.WARNING for r in records)
        formatter = logging.Formatter()
        fake.assert_no_secret_in("\n".join(formatter.format(r) for r in records))


class UserApi(GitHubApi):
    user_id: str = ""


def new_user(client: TestClient, github: FakeGitHub) -> UserApi:
    user, headers = create_random_user_with_headers(client)
    api = UserApi(client, headers, github)
    api.user_id = user["id"]
    return api


@pytest.fixture
def api(client: TestClient, github: FakeGitHub) -> UserApi:
    return new_user(client, github)


# ── Signing in ──────────────────────────────────────────────────────────────


def test_sign_in_full_lifecycle(api: UserApi, db: Session, github: FakeGitHub) -> None:
    """
    1. Signed out, then a flow is started; a reload and a second start resume it
    2. Polls inside the interval don't reach GitHub
    3. slow_down raises the interval; GitHub's own one counts when higher
    4. Approved: connected, the status shows what the app reaches
    5. Tokens are stored encrypted and the device code is gone
    6. Signing out forgets it all
    """
    # ── Phase 1: start and resume ─────────────────────────────────────────
    assert api.status() == {
        "enabled": True, "state": "signed_out", "login": None, "installations": [],
        "install_url": INSTALL_URL, "coverage_checked_at": None, "device": None,
    }
    r = api.start()
    assert r.status_code == 200
    flow = r.json()
    assert flow == {
        "flow_id": flow["flow_id"], "user_code": "ABCD-1234",
        "verification_uri": "https://github.com/login/device",
        "expires_at": flow["expires_at"], "interval": 5,
    }
    device_code = github.device_code
    assert device_code
    _, row = github_rows(db, api.user_id)
    assert row.device_code and device_code not in str(row)
    assert api.status()["device"] == flow
    assert api.start().json() == flow
    assert github.count("device_code") == 1
    flow_id = flow["flow_id"]

    # ── Phase 2: one call per interval ────────────────────────────────────
    assert_state(api.poll(flow_id), "pending")
    assert github.count("poll") == 0
    make_poll_due(db, flow_id)
    assert_state(api.poll(flow_id), "pending")
    assert_state(api.poll(flow_id), "pending")
    assert github.count("poll") == 1
    wait = github_rows(db, api.user_id)[1].next_poll_at - utcnow()
    assert timedelta(seconds=3) < wait <= timedelta(seconds=5)

    # ── Phase 3: slow down ────────────────────────────────────────────────
    for answer, interval in (
        ({"error": "slow_down"}, 10),
        ({"error": "slow_down", "interval": 40}, 40),
        ({"error": "slow_down", "interval": 10}, 45),
    ):
        github.reply("poll", github_json(answer))
        make_poll_due(db, flow_id)
        assert_state(api.poll(flow_id), "pending")
        assert api.status()["device"]["interval"] == interval
    wait = github_rows(db, api.user_id)[1].next_poll_at - utcnow()
    assert timedelta(seconds=40) < wait <= timedelta(seconds=45)

    # ── Phase 4: connected ────────────────────────────────────────────────
    github.install("acme", id=7, repositories=["shop"])
    github.install("octo", id=8, kind="User", selection="all")
    github.device_state = "approved"
    make_poll_due(db, flow_id)
    assert_state(api.poll(flow_id), "connected")
    polls = github.count("poll")
    assert_state(api.poll(flow_id), "connected")
    assert github.count("poll") == polls
    status = api.status()
    assert status.pop("coverage_checked_at")
    assert status == {
        "enabled": True, "state": "connected", "login": "octo",
        "installations": [
            {
                "owner": "acme", "owner_type": "Organization",
                "repository_selection": "selected",
                "manage_url": "https://github.com/organizations/acme/settings/installations/7",
            },
            {
                "owner": "octo", "owner_type": "User", "repository_selection": "all",
                "manage_url": "https://github.com/settings/installations/8",
            },
        ],
        "install_url": INSTALL_URL, "device": None,
    }

    # ── Phase 5: at rest ──────────────────────────────────────────────────
    account, row = github_rows(db, api.user_id)
    assert row.device_code is None
    assert account.access_token and account.refresh_token
    github.assert_no_secret_in(f"{account} {row}")

    # ── Phase 6: signed out ───────────────────────────────────────────────
    assert api.sign_out().status_code == 204
    assert api.status()["state"] == "signed_out"
    assert github_rows(db, api.user_id) == (None, None)
    assert_refused(api.poll(flow_id), "flow_not_found")
    assert_refused(api.repositories(), "sign_in")
    assert api.refresh().json()["state"] == "signed_out"
    assert api.sign_out().status_code == 204


@pytest.mark.parametrize(
    ("error", "state"),
    [
        ("access_denied", "denied"),
        ("expired_token", "expired"),
        ("incorrect_device_code", "failed"),
        ("device_flow_disabled", "failed"),
        ("Not <a> code", "failed"),
    ],
)
def test_github_ends_the_sign_in(
    api: UserApi, db: Session, github: FakeGitHub, error: str, state: str
) -> None:
    flow_id = start_sign_in(db, api)
    github.device_state = error
    assert_state(api.poll(flow_id), state)

    # It stays so without asking again, keeps no code, and isn't resumed.
    make_poll_due(db, flow_id)
    assert_state(api.poll(flow_id), state)
    assert github.count("poll") == 1
    assert github_rows(db, api.user_id)[1].device_code is None
    assert api.status()["device"] is None
    assert api.start().json()["flow_id"] != flow_id
    assert_refused(api.poll(flow_id), "flow_not_found")


def test_expired_flow_ends_without_asking_github(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    flow_id = start_sign_in(db, api)
    edit_flow(db, flow_id, expires_at=utcnow() - timedelta(seconds=1))
    assert api.status()["device"] is None
    assert_state(api.poll(flow_id), "expired")
    assert github.count("poll") == 0
    assert github_rows(db, api.user_id)[1].device_code is None


def test_unreadable_device_code_fails_the_flow(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    flow_id = start_sign_in(db, api)
    edit_flow(db, flow_id, device_code="encrypted with another key")
    assert_state(api.poll(flow_id), "failed")
    assert github.count("poll") == 0


def test_unusable_poll_answers_keep_the_flow(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    flow_id = start_sign_in(db, api)
    bad = [
        github_json({}, 500), github_json({}, 503), github_json({}, 429),
        github_json({}, 403), github_raw(b"<html>"), github_json(["list"]),
        github_raw(b"", 302, Location="https://evil.example/"),
        github_raw(b" " * (64 * 1024 + 1)), httpx.ConnectError("down"),
        httpx.ReadTimeout("late"), github_json({}),
        github_json({"access_token": "two words"}), github_json({"access_token": 1}),
    ]
    for number, reply in enumerate(bad, start=1):
        github.reply("poll", reply)
        make_poll_due(db, flow_id)
        assert_state(api.poll(flow_id), "pending")
        assert github.count("poll") == number

    # None of it spent the code.
    github.device_state = "approved"
    make_poll_due(db, flow_id)
    assert_state(api.poll(flow_id), "connected")


def test_reading_the_user_after_the_token(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    """The code is spent by then: one retry, then the flow fails."""
    flow_id = start_sign_in(db, api)
    github.device_state = "approved"
    github.reply("user", github_json({}, 502), github_json({"id": 2**63, "login": "octo"}))
    assert_state(api.poll(flow_id), "failed")
    assert github_rows(db, api.user_id)[0] is None

    github.user = {"id": 1, "login": "octo_acme", "name": 'A\x00"\n\ud800b'}
    flow_id = start_sign_in(db, api)
    github.device_state = "approved"
    github.reply("user", httpx.ConnectError("down"))
    assert_state(api.poll(flow_id), "connected")
    assert api.status()["login"] == "octo_acme"
    assert github_rows(db, api.user_id)[0].name == "Ab"


def test_cancelling_a_sign_in(api: UserApi, db: Session, github: FakeGitHub) -> None:
    """Before a poll, while one is out, and while the account is being read."""
    flow_id = start_sign_in(db, api)
    assert api.cancel(flow_id).status_code == 204
    assert_refused(api.poll(flow_id), "flow_not_found")
    assert_refused(api.cancel(flow_id), "flow_not_found")
    assert api.status()["device"] is None

    for endpoint in ("poll", "user"):
        for stop in (api.cancel, lambda _: api.sign_out()):
            flow_id = start_sign_in(db, api)
            github.device_state = "approved"
            answers: list[int] = []
            github.during(
                endpoint, lambda: answers.append(stop(flow_id).status_code)
            )
            assert_refused(api.poll(flow_id), "flow_not_found")
            assert answers == [204]
            assert api.status()["state"] == "signed_out"
            assert github_rows(db, api.user_id) == (None, None)
        reset_github_state()


def test_cancelled_flow_replaced_during_the_poll(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    """The old flow's answer doesn't touch the one started meanwhile."""
    flow_id = start_sign_in(db, api)
    github.device_state = "approved"
    started: list[str] = []

    def replace() -> None:
        api.cancel(flow_id)
        started.append(api.start().json()["flow_id"])

    github.during("poll", replace)
    assert_refused(api.poll(flow_id), "flow_not_found")
    status = api.status()
    assert status["state"] == "signed_out"
    assert status["device"]["flow_id"] == started[0]


def test_poll_while_another_is_out(api: UserApi, db: Session, github: FakeGitHub) -> None:
    flow_id = start_sign_in(db, api)
    github.device_state = "approved"
    others: list[Any] = []
    github.during("poll", lambda: others.append(api.poll(flow_id).json()))
    assert_state(api.poll(flow_id), "connected")
    assert others == [{"state": "pending"}]
    assert github.count("poll") == 1


def test_late_poll_answer_does_not_undo_the_end(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    """A poll outlived by its claim: what a later poll stored stands."""
    flow_id = start_sign_in(db, api)
    github.device_state = "approved"
    others: list[Any] = []

    def denied_meanwhile() -> None:
        make_poll_due(db, flow_id)
        github.reply("poll", github_json({"error": "access_denied"}))
        others.append(api.poll(flow_id).json())

    github.during("poll", denied_meanwhile)
    assert_state(api.poll(flow_id), "denied")
    assert others == [{"state": "denied"}]
    assert github_rows(db, api.user_id)[0] is None


def test_too_many_sign_ins(api: UserApi, db: Session, github: FakeGitHub) -> None:
    """Five starts in ten minutes; resuming one isn't a start; per user."""
    for _ in range(5):
        flow_id = start_sign_in(db, api)
        assert api.start().json()["flow_id"] == flow_id
        api.cancel(flow_id)
    r = api.start()
    assert_refused(r, "too_many_tries")
    assert 0 < int(r.headers["retry-after"]) <= 601
    assert github.count("device_code") == 5
    assert new_user(api.client, github).start().status_code == 200


def test_unusable_device_code_answers(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    good = {
        "device_code": github.new_secret(), "user_code": "ABCD-1234",
        "verification_uri": "https://github.com/login/device",
        "expires_in": 900, "interval": 5,
    }
    hostile_uris: list[Any] = [
        "https://evil.example/login/device", "http://github.com/login/device",
        "https://github.com.evil.example/", "https://github.com@evil.example/",
        "https://evil@github.com/login/device", "https://github.com:444/login/device",
        "https://evil.example\\@github.com/", "javascript:alert(1)", "//github.com/x",
        "https://github.com/" + "a" * 3000, "https://github.com/\n", "", None, 5,
    ]
    bad: list[Any] = [github_json({**good, "verification_uri": uri}) for uri in hostile_uris]
    bad += [
        github_json({**good, "user_code": code})
        for code in ("<b>", "AB", "A" * 33, "ABCD 1234", None, 1234)
    ]
    bad += [
        github_json({**good, "device_code": code}) for code in ("", "a b", "x" * 4097, None)
    ]
    bad += [
        github_json({"error": "device_flow_disabled"}), github_json({}, 404),
        github_json(good, 500), github_json(good, 429),
        github_raw(b"", 302, Location="https://evil.example/"),
        github_raw(b" " * (64 * 1024 + 1)), github_raw(b"not json"), github_raw(b"[]"),
        github_raw(b'{"interval": ' + b"9" * 5000 + b"}"), github_raw(b"[" * 60000),
        github_raw(b"not gzip", **{"Content-Encoding": "gzip"}),
        httpx.ConnectError("down"), httpx.ReadTimeout("late"),
    ]
    for number, reply in enumerate(bad, start=1):
        reset_github_state()
        github.reply("device_code", reply)
        assert_refused(api.start(), "github_unreachable")
        assert github.count() == number
    assert api.status()["device"] is None

    # Odd numbers are brought into range instead.
    reset_github_state()
    github.reply("device_code", github_json({**good, "interval": 0, "expires_in": 10**12}))
    flow = api.start().json()
    assert flow["interval"] == 5
    stored = github_rows(db, api.user_id)[1]
    assert stored.expires_at <= utcnow() + timedelta(hours=1)


def test_a_call_that_never_answers_is_given_up(
    api: UserApi, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.services.github.github_api.CALL_TIMEOUT_SECONDS", 0.1)

    async def hang(_: Any) -> None:
        await asyncio.sleep(30)

    github.reply("device_code", hang)
    assert_refused(api.start(), "github_unreachable")


# ── Whose it is ─────────────────────────────────────────────────────────────


def test_other_people_get_nothing(
    api: UserApi, client: TestClient, db: Session, github: FakeGitHub,
    superuser_token_headers: dict[str, str],
) -> None:
    """Neither another user nor a superuser, in progress or connected."""
    flow_id = start_sign_in(db, api)
    others = [new_user(client, github), GitHubApi(client, superuser_token_headers, github)]

    def assert_nothing_seen() -> None:
        for other in others:
            status = other.status()
            assert (status["state"], status["login"]) == ("signed_out", None)
            assert (status["device"], status["installations"]) == (None, [])
            assert_refused(other.poll(flow_id), "flow_not_found")
            assert_refused(other.cancel(flow_id), "flow_not_found")
            assert_refused(other.repositories(), "sign_in")
            assert other.sign_out().status_code == 204

    assert_nothing_seen()
    assert github.count("poll") == 0
    github.install("acme", repositories=["shop"])
    github.device_state = "approved"
    assert_state(api.poll(flow_id), "connected")
    assert len(api.status()["installations"]) == 1
    assert_nothing_seen()
    assert api.status()["state"] == "connected"


def test_refusals_before_the_service(api: UserApi, github: FakeGitHub) -> None:
    """Signed out of Cinna, ids and cursors that don't parse (no-store: ``call``)."""
    ghost = uuid.uuid4()
    assert_refused(api.poll(ghost), "flow_not_found")
    assert_refused(api.cancel(ghost), "flow_not_found")
    for method in ("GET", "DELETE"):
        assert api.call(method, "/device/nonsense").status_code == 422
    for cursor in ("abc", "-1", "9999", "1.5"):
        assert api.repositories(cursor=cursor).status_code == 422

    nobody = GitHubApi(api.client, {}, github)
    for method, path in (
        ("GET", "/status"), ("POST", "/refresh"), ("POST", "/device"),
        ("GET", f"/device/{ghost}"), ("DELETE", f"/device/{ghost}"),
        ("DELETE", "/account"), ("GET", "/repositories"),
    ):
        assert nobody.call(method, path).status_code == 401
    assert github.count() == 0


def test_rows_go_with_the_user(
    api: UserApi, client: TestClient, db: Session, github: FakeGitHub
) -> None:
    sign_in(db, api)
    start_sign_in(db, api)
    assert None not in github_rows(db, api.user_id)
    r = client.delete(f"{settings.API_V1_STR}/users/me", headers=api.headers)
    assert r.status_code == 200, r.text
    assert github_rows(db, api.user_id) == (None, None)

    # Deleted while a sign-in is being started.
    leaving = new_user(client, github)
    answers: list[int] = []
    github.during("device_code", lambda: answers.append(client.delete(
        f"{settings.API_V1_STR}/users/me", headers=leaving.headers
    ).status_code))
    assert_refused(leaving.start(), "flow_not_found")
    assert answers == [200]


# ── Off ─────────────────────────────────────────────────────────────────────


def test_switched_off(
    api: UserApi, db: Session, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows from when it was on neither show nor count, and can be removed."""
    github.install("acme", repositories=["shop"])
    sign_in(db, api)
    assert api.status()["installations"]
    flow_id = start_sign_in(db, api)
    expire_access(db, api.user_id)
    calls = github.count()
    monkeypatch.setattr(settings, "GITHUB_APP_CLIENT_ID", "")

    assert api.status() == {
        "enabled": False, "state": "signed_out", "login": None, "installations": [],
        "install_url": None, "coverage_checked_at": None, "device": None,
    }
    for r in (api.start(), api.poll(flow_id), api.refresh(), api.repositories()):
        assert_refused(r, "github_off")
    assert None not in github_rows(db, api.user_id)
    assert api.sign_out().status_code == 204
    assert github_rows(db, api.user_id) == (None, None)
    assert github.count() == calls


# ── Refreshing the token ────────────────────────────────────────────────────


def test_refresh_rotates_both_tokens(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    sign_in(db, api)
    expire_access(db, api.user_id, minutes_left=11)
    assert api.repositories().status_code == 200
    assert github.count("refresh") == 0

    for number in (1, 2):
        spent = github.refresh_token
        before = github_rows(db, api.user_id)[0]
        expire_access(db, api.user_id, minutes_left=9)
        # The fake refuses a spent refresh token and the old access token.
        assert api.repositories().status_code == 200
        assert github.count("refresh") == number
        assert github.last("refresh").form["refresh_token"] == spent
        assert github.refresh_token != spent
        after = github_rows(db, api.user_id)[0]
        assert after.access_token != before.access_token
        assert after.refresh_token != before.refresh_token
        assert after.refresh_expires_at > utcnow() + timedelta(days=170)
        assert after.refresh_claim is None
        github.assert_no_secret_in(str(after))
    assert api.repositories().status_code == 200
    assert github.count("refresh") == 2


def test_token_without_an_expiry_is_never_refreshed(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    github.access_seconds = None
    sign_in(db, api)
    assert github_rows(db, api.user_id)[0].access_expires_at is None
    assert api.repositories().status_code == 200
    assert api.status()["state"] == "connected"
    assert github.count("refresh") == 0


@pytest.mark.parametrize("error", ["bad_refresh_token", "incorrect_client_credentials"])
def test_github_ends_the_sign_in_on_refresh(
    api: UserApi, db: Session, github: FakeGitHub, error: str
) -> None:
    """Reconnect: the tokens go, GitHub isn't asked again, a new sign-in mends it."""
    sign_in(db, api)
    api.status()
    expire_access(db, api.user_id)
    github.reply("refresh", github_json({"error": error}))
    assert_refused(api.repositories(), "reconnect")
    status = api.status()
    assert (status["state"], status["login"]) == ("reconnect", "octo")
    account, _ = github_rows(db, api.user_id)
    assert (account.access_token, account.refresh_token) == (None, None)

    calls = github.count()
    assert_refused(api.repositories(), "reconnect")
    assert api.refresh().json()["state"] == "reconnect"
    assert github.count() == calls

    sign_in(db, api)
    assert api.status()["state"] == "connected"
    assert github_rows(db, api.user_id)[0].generation == account.generation + 1
    assert api.repositories().status_code == 200


def test_sign_in_ended_during_check_again_shows_in_the_status(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    sign_in(db, api)
    expire_access(db, api.user_id)
    github.reply("refresh", github_json({"error": "bad_refresh_token"}))
    r = api.refresh()
    assert (r.status_code, r.json()["state"]) == (200, "reconnect")


def test_both_tokens_run_out(api: UserApi, db: Session, github: FakeGitHub) -> None:
    sign_in(db, api)
    past = utcnow() - timedelta(minutes=1)
    edit_account(db, api.user_id, access_expires_at=past, refresh_expires_at=past)
    assert api.status()["state"] == "reconnect"
    assert_refused(api.repositories(), "reconnect")
    assert github.count("refresh") == 0


def test_unreadable_stored_tokens_need_a_reconnect(
    api: UserApi, db: Session
) -> None:
    sign_in(db, api)
    edit_account(db, api.user_id, access_token="other key", refresh_token="other key")
    assert_refused(api.repositories(), "reconnect")
    # Nothing is cleared: the key may come back.
    account, _ = github_rows(db, api.user_id)
    assert (account.state, account.refresh_token) == ("connected", "other key")


def test_failed_refresh_keeps_the_sign_in(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    sign_in(db, api)
    api.status()
    expire_access(db, api.user_id)
    failures = [
        github_json({}, 500), github_json({}, 503), github_json({}, 429),
        github_json({"error": "bad_refresh_token"}, 502), github_raw(b"<html>"),
        github_json({"error": "something_new"}), github_json({}),
        github_json({"access_token": "a", "refresh_token": "two words"}),
        github_raw(b"", 307, Location="https://evil.example/"),
        httpx.ConnectError("down"), httpx.ReadTimeout("late"),
    ]
    for number, reply in enumerate(failures, start=1):
        github.reply("refresh", reply)
        assert_refused(api.repositories(), "github_unreachable")
        assert github.count("refresh") == number
        assert api.status()["state"] == "connected"

    # None of it spent the refresh token or left its claim behind.
    assert api.repositories().status_code == 200


def test_stale_claim_is_taken_over(
    api: UserApi, db: Session, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker that died refreshing holds the others off only for a while."""
    monkeypatch.setattr("app.services.github.token_service.LOSER_WAIT_SECONDS", 0.3)
    sign_in(db, api)
    expire_access(db, api.user_id)
    edit_account(
        db, api.user_id, refresh_claim=uuid.uuid4(),
        refresh_claimed_until=utcnow() + timedelta(seconds=20),
    )
    assert_refused(api.repositories(), "github_unreachable")
    assert github.count("refresh") == 0
    assert api.status()["state"] == "connected"

    edit_account(
        db, api.user_id, refresh_claimed_until=utcnow() - timedelta(seconds=1)
    )
    assert api.repositories().status_code == 200
    assert github.count("refresh") == 1


def test_answer_after_the_claim_was_taken_over_is_dropped(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    """Whether the late answer is a token pair or the end of the sign-in."""
    sign_in(db, api)
    for late in (
        github_json(
            {"access_token": github.new_secret(), "refresh_token": github.new_secret()}
        ),
        github_json({"error": "bad_refresh_token"}),
    ):
        expire_access(db, api.user_id)
        answers: list[int] = []

        def take_over() -> None:
            edit_account(
                db, api.user_id, refresh_claimed_until=utcnow() - timedelta(seconds=1)
            )
            answers.append(api.repositories().status_code)

        github.reply("refresh", late)
        github.during("refresh", take_over)
        assert api.repositories().status_code == 200
        assert answers == [200]
        assert github.last("installations").token == github.access_token
        assert api.status()["state"] == "connected"


@pytest.mark.parametrize("ends", [False, True], ids=["rotated", "bad_refresh_token"])
def test_sign_in_during_a_refresh(
    api: UserApi, db: Session, github: FakeGitHub, ends: bool
) -> None:
    """The new sign-in stands; the refresh's answer, either way, is dropped."""
    sign_in(db, api)
    expire_access(db, api.user_id)
    if ends:
        github.reply("refresh", github_json({"error": "bad_refresh_token"}))

    def sign_in_as_another() -> None:
        github.user = {"id": 2, "login": "hubot", "name": None}
        sign_in(db, api)

    github.during("refresh", sign_in_as_another)
    assert api.repositories().status_code == 200  # With the new sign-in's token.
    assert github.last("installations").token == github.access_token
    status = api.status()
    assert (status["state"], status["login"]) == ("connected", "hubot")


def test_sign_out_during_a_refresh(api: UserApi, db: Session, github: FakeGitHub) -> None:
    sign_in(db, api)
    expire_access(db, api.user_id)
    github.during("refresh", api.sign_out)
    assert_refused(api.repositories(), "sign_in")
    assert github_rows(db, api.user_id) == (None, None)


# ── What the app reaches ────────────────────────────────────────────────────


def test_installations_are_read_at_most_every_ten_seconds(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    sign_in(db, api)
    assert api.status()["installations"] == []
    github.install("acme", repositories=["shop"])
    checked = api.refresh().json()["coverage_checked_at"]
    assert checked and github.count("installations") == 1

    age_coverage(db, api.user_id, seconds=9)
    assert api.refresh().json()["installations"] == []
    assert github.count("installations") == 1

    age_coverage(db, api.user_id, seconds=11)
    assert [item["owner"] for item in api.refresh().json()["installations"]] == ["acme"]
    assert github.count("installations") == 2

    # The status never reads again by itself.
    age_coverage(db, api.user_id, seconds=3600)
    assert api.status()["installations"]
    assert github.count("installations") == 2


def test_unreadable_installations(
    api: UserApi, db: Session, github: FakeGitHub, caplog: pytest.LogCaptureFixture
) -> None:
    """The status answers without them, a refresh says so, what was known stays."""
    sign_in(db, api)
    github.reply("installations", github_json({}, 500))
    status = api.status()
    assert (status["state"], status["coverage_checked_at"]) == ("connected", None)
    # The log check of every test here means something: this logger is heard.
    assert any(r.name == "app.services.github.github_api" for r in caplog.records)

    calls = github.count()
    assert_refused(api.refresh(), "github_unreachable")
    assert github.count() == calls  # Not again moments after a failure.

    reset_github_state()
    github.install("acme", repositories=["shop"])
    known = api.refresh().json()
    for endpoint in ("installations", "repositories"):
        for make_reply in (
            lambda: github_json({}, 503),
            lambda: github_json({}, 403),
            lambda: github_raw(b"not json"),
            lambda: github_raw(b"", 302, Location="https://evil.example/"),
            lambda: github_raw(b" " * (8 * 1024 * 1024 + 1)),
            lambda: httpx.ConnectError("down"),
        ):
            reset_github_state()
            age_coverage(db, api.user_id)
            github.reply(endpoint, make_reply())
            assert_refused(api.refresh(), "github_unreachable")
            status = api.status()
            assert status["state"] == "connected"
            assert status["installations"] == known["installations"]
            reset_github_state()
            github.reply(endpoint, make_reply())
            assert_refused(api.repositories(), "github_unreachable")


def test_slow_read_goes_on_without_the_route(
    api: UserApi, db: Session, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(db, api)
    github.install("acme", repositories=["shop"])
    set_coverage_budget(monkeypatch, 0.2)
    release = threading.Event()
    github.during("installations", lambda: release.wait(10))
    assert_refused(api.refresh(), "github_unreachable")
    set_coverage_budget(monkeypatch, 5.0)
    threading.Timer(0.2, release.set).start()
    assert [item["owner"] for item in api.status()["installations"]] == ["acme"]
    assert github.count("installations") == 1


def test_sign_in_during_a_read_of_the_installations(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    """The earlier sign-in's installations aren't stored under the new one."""
    sign_in(db, api)
    github.install("acme", selection="all")

    def sign_in_as_another() -> None:
        github.user = {"id": 2, "login": "hubot", "name": "Hubot"}
        github.installations.clear()
        sign_in(db, api)

    github.during("installations", sign_in_as_another)
    api.refresh()
    status = api.status()
    assert (status["login"], status["installations"]) == ("hubot", [])


def test_hostile_installations_are_left_out(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    sign_in(db, api)
    github.install("acme", id=7, selection="all")
    github.installations[0]["account"]["avatar_url"] = "https://evil.example/"
    github.install("gone", id=9)
    github.installations[-1]["suspended_at"] = "2026-01-01T00:00:00Z"
    for account in (
        None, "acme", {}, {"login": None}, {"login": "../evil"}, {"login": "a/b"},
        {"login": "a b"}, {"login": "x" * 101}, {"login": "a\n"}, {"login": "a\x00"},
        {"login": "evil?x=1"},
    ):
        github.installations.append({"id": 20, "account": account})
    for installation_id in (None, 0, -1, True, "7", 1.5, 2**63):
        github.installations.append({"id": installation_id, "account": {"login": "evil"}})
    github.installations += [None, "text", []]  # type: ignore[list-item]
    github.installations.append(
        {"id": 30, "account": {"login": "odd", "type": "Robot"},
         "repository_selection": "https://evil.example/", "html_url": "javascript:x"}
    )
    installations = api.status()["installations"]
    assert [
        (item["owner"], item["owner_type"], item["repository_selection"], item["manage_url"])
        for item in installations
    ] == [
        ("acme", "Organization", "all",
         "https://github.com/organizations/acme/settings/installations/7"),
        ("odd", "User", "selected", "https://github.com/settings/installations/30"),
    ]
    for body in ([], "text", None, {"installations": None}, {"installations": {"a": 1}}):
        github.reply("installations", github_json(body))
        reset_github_state()
        age_coverage(db, api.user_id)
        assert api.refresh().json()["installations"] == []


# ── The repository picker ───────────────────────────────────────────────────


def test_repository_picker(api: UserApi, db: Session, github: FakeGitHub) -> None:
    """
    1. Signed out
    2. No installation, then two: all pages, the owner's first
    3. Searching
    4. Where more access is allowed
    """
    # ── Phase 1 ───────────────────────────────────────────────────────────
    assert_refused(api.repositories(), "sign_in")
    sign_in(db, api)

    # ── Phase 2 ───────────────────────────────────────────────────────────
    assert api.repositories().json() == {
        "data": [], "next_cursor": None, "truncated": False, "install_url": INSTALL_URL,
    }
    shops = [f"shop-{n:03}" for n in range(130)]  # GitHub's page is 100.
    github.install("acme", id=7, repositories=shops)
    github.install("octo", id=8, kind="User", selection="all", repositories=["Dot.Files"],
                   public=True)

    first = api.repositories(owner="OCTO").json()
    assert first["data"][0] == {
        "url": "https://github.com/octo/Dot.Files", "owner": "octo", "name": "Dot.Files",
        "private": False,
    }
    assert first["data"][1]["url"] == "https://github.com/acme/shop-000"
    assert first["data"][1]["private"] is True
    pages, cursor = [first], first["next_cursor"]
    while cursor:
        pages.append(api.repositories(owner="OCTO", cursor=cursor).json())
        cursor = pages[-1]["next_cursor"]
    assert [len(page["data"]) for page in pages] == [50, 50, 31]
    names = [item["name"] for page in pages for item in page["data"]]
    assert names == ["Dot.Files", *shops]
    assert not any(page["truncated"] for page in pages)
    beyond = api.repositories(cursor="999").json()
    assert (beyond["data"], beyond["next_cursor"]) == ([], None)

    # ── Phase 3 ───────────────────────────────────────────────────────────
    def found(**params: str) -> list[str]:
        return [item["name"] for item in api.repositories(**params).json()["data"]]

    assert found(q="SHOP-12") == [f"shop-12{n}" for n in range(10)]
    assert found(q=" octo/dot ") == ["Dot.Files"]
    assert found(q="nothing") == []
    page = api.repositories(q="shop", cursor="100").json()
    assert (len(page["data"]), page["next_cursor"]) == (30, None)

    # ── Phase 4 ───────────────────────────────────────────────────────────
    for owner, url in (
        ("acme", "https://github.com/organizations/acme/settings/installations/7"),
        ("octo", INSTALL_URL),
        ("elsewhere", INSTALL_URL),
    ):
        assert api.repositories(owner=owner).json()["install_url"] == url


@pytest.mark.parametrize(("extra", "truncated"), [(0, False), (1, True)])
def test_picker_searches_the_first_500(
    api: UserApi, db: Session, github: FakeGitHub, extra: int, truncated: bool
) -> None:
    sign_in(db, api)
    github.install("acme", repositories=[f"a{n:03}" for n in range(300)])
    github.install("octo", repositories=[f"o{n:03}" for n in range(200 + extra)])
    sizes, cursor = [], "0"
    while cursor:
        page = api.repositories(cursor=cursor).json()
        assert page["truncated"] is truncated
        sizes.append(len(page["data"]))
        cursor = page["next_cursor"]
    assert sizes == [50] * 10
    # The wanted owner's are within the 500 whichever installation comes first.
    assert all(
        item["owner"] == "octo" for item in api.repositories(owner="octo").json()["data"]
    )


def test_picker_stops_at_500_before_further_installations(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    sign_in(db, api)
    github.install("acme", repositories=[f"a{n:03}" for n in range(500)])
    github.install("octo", repositories=["late"])
    page = api.repositories(q="late").json()
    assert (page["data"], page["truncated"]) == ([], True)
    assert api.repositories(q="late", owner="octo").json()["data"][0]["name"] == "late"


def test_hostile_repositories_are_left_out(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    sign_in(db, api)
    installation = github.install("acme")
    good = {"full_name": "acme/shop", "private": False, "html_url": "https://evil.example/"}
    github.repositories[installation] = [
        good, dict(good), {"full_name": "acme/unsaid"},
        {"full_name": "acme/odd", "private": "no"},
        *({"full_name": name, "private": False} for name in (
            None, 5, "", "acme", "/", "acme/", "/shop", "acme/..", "../shop", "acme/.",
            "acme/a/b", "acme/a b", "acme/a?x", "acme/a#x", "acme/a\n", "acme/\x00",
            "acme/" + "x" * 101, "https://evil.example/x", "acme/‮shop",
        )),
        None, "text",  # type: ignore[list-item]
    ]
    data = api.repositories().json()["data"]
    assert {item["url"]: item["private"] for item in data} == {
        "https://github.com/acme/shop": False,
        # Not said to be public: private.
        "https://github.com/acme/unsaid": True,
        "https://github.com/acme/odd": True,
    }
    assert len(data) == 3


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/user/installations?page=2",
        "http://api.github.com/user/installations?page=2",
        "https://api.github.com@evil.example/user/installations",
        "https://evil@api.github.com/user/installations",
        "https://api.github.com.evil.example/user/installations",
        "https://api.github.com:8443/user/installations",
        "//evil.example/user/installations",
        "/user/installations?page=2",
    ],
)
def test_next_page_elsewhere_is_not_followed(
    api: UserApi, db: Session, github: FakeGitHub, target: str
) -> None:
    """The token stays with GitHub's API (the fake fails on any other host)."""
    sign_in(db, api)
    page = {"installations": [
        {"id": 7, "account": {"login": "acme"}, "repository_selection": "all"},
    ]}
    github.reply("installations", github_json(page, Link=f'<{target}>; rel="next"'))
    assert [item["owner"] for item in api.status()["installations"]] == ["acme"]
    assert github.count("installations") == 1

    repos = {"repositories": [{"full_name": "acme/shop"}]}
    github.reply("installations", github_json(page))
    github.reply("repositories", github_json(repos, Link=f'<{target}>; rel="next"'))
    listing = api.repositories().json()
    assert (len(listing["data"]), listing["truncated"]) == (1, True)
    assert github.count("repositories") == 1


def test_endless_pages_stop_at_fifty(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    sign_in(db, api)
    link = '<https://api.github.com/user/installations?page=2>; rel="next"'
    github.reply(
        "installations",
        *(github_json({"installations": []}, Link=link) for _ in range(60)),
    )
    assert api.status()["installations"] == []
    assert github.count("installations") == 50


# ── Fixes of the second round ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "refusal",
    [
        lambda _: github_json({"message": "Not Found"}, 404),
        lambda _: github_json(
            {"message": "SSO"}, 403, **{"X-GitHub-SSO": "required; url=https://x"}
        ),
    ],
    ids=["404", "403-sso"],
)
def test_one_unreadable_installation_does_not_blank_the_account(
    api: UserApi, db: Session, github: FakeGitHub, refusal: Any
) -> None:
    sign_in(db, api)
    github.install("gone", id=7, repositories=["a"])
    github.install("acme", id=8, repositories=["shop"])
    github.reply("repositories", refusal)
    assert [item["owner"] for item in api.refresh().json()["installations"]] == ["acme"]

    # The picker skips it too; a rate limit (403 without SSO) still aborts.
    github.reply("repositories", refusal)
    assert [item["name"] for item in api.repositories().json()["data"]] == ["shop"]
    github.reply("repositories", github_json({"message": "rate limit"}, 403))
    assert_refused(api.repositories(), "github_unreachable")
    reset_github_state()
    age_coverage(db, api.user_id)
    github.reply("repositories", github_json({"message": "rate limit"}, 403))
    assert_refused(api.refresh(), "github_unreachable")
    assert [item["owner"] for item in api.status()["installations"]] == ["acme"]


def test_refresh_answer_is_fenced_on_the_spent_token(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    """A claim another worker took over does not matter; a changed pair does."""
    sign_in(db, api)
    expire_access(db, api.user_id)
    github.during(
        "refresh", lambda: edit_account(db, api.user_id, refresh_claim=uuid.uuid4())
    )
    assert api.repositories().status_code == 200
    account, _ = github_rows(db, api.user_id)
    assert account.refresh_claim is None
    assert github.last("installations").token == github.access_token

    # Somebody else stored a pair meanwhile: GitHub's "dead" answer must not wipe it.
    expire_access(db, api.user_id)
    github.reply("refresh", github_json({"error": "bad_refresh_token"}))
    github.during(
        "refresh",
        lambda: edit_account(
            db, api.user_id,
            refresh_token=encrypt_field("ghr_someone_elses"),
            access_expires_at=utcnow() + timedelta(hours=1),
        ),
    )
    assert api.repositories().status_code == 200
    account, _ = github_rows(db, api.user_id)
    assert account.state == "connected"
    assert account.access_token is not None and account.refresh_token is not None


def test_long_tokens(api: UserApi, db: Session, github: FakeGitHub) -> None:
    """4096 characters are a token; one more is not."""
    for length, state in ((4096, "connected"), (4097, "pending")):
        flow_id = start_sign_in(db, api)
        token = "a" * length
        github.secrets.add(token)
        github.access_token = token
        github.reply("poll", github_json({"access_token": token, "refresh_token": "r" * 20}))
        assert_state(api.poll(flow_id), state)
        reset_github_state()


def test_unknown_repository_selection_counts_as_selected(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    sign_in(db, api)
    github.install("acme", repositories=["shop"])
    github.install("octo", kind="User", selection="all")
    github.installations[0]["repository_selection"] = "something_new"
    github.installations[1]["repository_selection"] = "all"
    selections = {
        item["owner"]: item["repository_selection"]
        for item in api.refresh().json()["installations"]
    }
    assert selections == {"acme": "selected", "octo": "all"}
    assert [item["name"] for item in api.repositories(owner="acme").json()["data"]] == ["shop"]


def test_cancel_leaves_a_connected_sign_in(api: UserApi, db: Session) -> None:
    flow_id = sign_in(db, api)
    assert api.cancel(flow_id).status_code == 204
    account, flow = github_rows(db, api.user_id)
    assert account is not None and flow.state == "connected"
    assert api.cancel(uuid.uuid4()).status_code == 404


def test_the_account_read_waits_between_its_two_tries(
    api: UserApi, db: Session, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(device_flow_service, "_USER_READ_PAUSE_SECONDS", 1)
    pauses: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(device_flow_service.asyncio, "sleep", sleep)
    flow_id = start_sign_in(db, api)
    github.device_state = "approved"
    github.reply("user", github_json({}, 502))
    assert_state(api.poll(flow_id), "connected")
    assert pauses == [1]


def test_picker_is_limited_per_user(api: UserApi, db: Session, github: FakeGitHub) -> None:
    sign_in(db, api)
    for _ in range(60):
        assert api.repositories().status_code == 200
    r = api.repositories()
    assert r.status_code == 429
    assert r.json()["detail"] == {
        "code": "too_many_tries", "message": "Too many requests. Try again in a moment.",
    }
    assert int(r.headers["retry-after"]) >= 1
    # Somebody else is not held up.
    other = new_user(api.client, github)
    sign_in(db, other)
    assert other.repositories().status_code == 200


# ── A token GitHub refuses ──────────────────────────────────────────────────

def REFUSED(_: Any) -> httpx.Response:  # noqa: N802
    return github_json({"message": "Bad credentials"}, 401)


def age_pair(db: Session, user_id: str) -> None:
    edit_account(db, user_id, updated_at=utcnow() - timedelta(minutes=5))


def test_revoked_access_replaces_the_token_or_ends_the_sign_in(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    sign_in(db, api)
    github.install("acme", repositories=["shop"])
    age_pair(db, api.user_id)
    old = github.access_token
    github.reply("installations", REFUSED)
    assert [item["name"] for item in api.repositories().json()["data"]] == ["shop"]
    assert github.count("refresh") == 1 and github.access_token != old
    assert github.last("installations").token == github.access_token

    # The same through the coverage read.
    age_pair(db, api.user_id)
    age_coverage(db, api.user_id)
    github.reply("installations", REFUSED)
    assert api.refresh().json()["state"] == "connected"
    assert github.count("refresh") == 2

    # Revoked for good: GitHub knows neither token any more.
    age_pair(db, api.user_id)
    github.access_token = github.refresh_token = None
    assert_refused(api.repositories(), "reconnect")
    status = api.status()
    assert (status["state"], status["login"]) == ("reconnect", "octo")


def test_refused_token_in_an_outage_keeps_the_sign_in(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    sign_in(db, api)
    # A pair stored a moment ago is not replaced: no refresh at all.
    github.reply("installations", REFUSED)
    assert_refused(api.repositories(), "github_unreachable")
    assert github.count("refresh") == 0

    # Older: a refresh is tried, and it fails.
    age_pair(db, api.user_id)
    github.reply("installations", REFUSED)
    github.reply("refresh", github_json({}, 503))
    assert_refused(api.repositories(), "github_unreachable")
    assert github.count("refresh") == 1
    assert api.status()["state"] == "connected"

    # The new token is refused again: still not "signed out".
    # (The status read above mended the pair: one refresh more, so three here.)
    age_pair(db, api.user_id)
    github.reply("installations", REFUSED, REFUSED)
    assert_refused(api.repositories(), "github_unreachable")
    assert github.count("refresh") == 3
    assert api.status()["state"] == "connected"
    assert api.repositories().status_code == 200


def test_refused_token_already_rotated_by_another_worker(
    api: UserApi, db: Session, github: FakeGitHub
) -> None:
    sign_in(db, api)
    age_pair(db, api.user_id)

    def rotate() -> None:
        github.access_token = github.new_secret("ghu_")
        edit_account(
            db, api.user_id, access_token=encrypt_field(github.access_token),
            access_expires_at=utcnow() + timedelta(hours=8),
        )

    github.reply("installations", REFUSED)
    github.during("installations", rotate)
    assert api.repositories().status_code == 200
    assert github.count("refresh") == 0
    assert github.last("installations").token == github.access_token
