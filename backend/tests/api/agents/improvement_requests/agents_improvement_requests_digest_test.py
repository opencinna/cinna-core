"""
Agent Improvement Requests — the owner's digest email.

An external improvement request (requester != owner, both ``kind=session`` and
``kind=agent_api``) queues a digest row; the periodic sweep sends one combined
email per owner. The sweep has no HTTP surface, so it is driven through
``tests/utils/notification_digest.py`` (documented Rule-1 exemption) and
asserted through its result counts and the mocked ``send_email`` calls.

See docs/plans/notification_digest_improvement_requests_plan.md §9.
"""
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.stubs.agent_env_stub import StubAgentEnvConnector
from app.utils import generate_email_confirmation_token
from tests.utils.agent import create_agent_via_api, get_agent
from tests.utils.agent_api_keys import make_developer, setup_producer
from tests.utils.agent_api_requests import bearer, file_request
from tests.utils.background_tasks import drain_tasks
from tests.utils.bundle import (
    install_bundle,
    make_user_and_headers,
    publish_bundle_and_make_public,
)
from tests.utils.message import send_message
from tests.utils.notification_digest import digest_email_patched, run_digest_sweep
from tests.utils.session import create_session_via_api
from tests.utils.user import create_random_user_with_headers, promote_to_developer
from tests.utils.ai_credential import create_random_ai_credential

API = settings.API_V1_STR
SUPERUSER_EMAIL = settings.FIRST_SUPERUSER


def _seed_message(client: TestClient, headers: dict[str, str], session_id: str, content: str) -> None:
    stub = StubAgentEnvConnector(response_text="Sure.")
    with patch("app.services.sessions.message_service.agent_env_connector", stub):
        send_message(client, headers, session_id, content=content)
        drain_tasks()


def _publisher(client: TestClient, headers: dict[str, str], name: str = "Digest Publisher") -> dict:
    agent = create_agent_via_api(client, headers, name=name)
    drain_tasks()
    publish_bundle_and_make_public(client, headers, agent["id"])
    return get_agent(client, headers, agent["id"])


def _session_request(
    client: TestClient,
    bundle_id: str,
    comment: str,
    transcript: str = "Confused about pricing.",
) -> tuple[dict, dict, dict[str, str]]:
    """A fresh consumer installs the bundle and files a session request.

    Returns ``(request, consumer_user, consumer_headers)``.
    """
    consumer, headers = make_user_and_headers(client)
    installed = install_bundle(client, headers, bundle_id)
    session = create_session_via_api(client, headers, installed["id"])
    _seed_message(client, headers, session["id"], transcript)
    r = client.post(
        f"{API}/improvement-requests",
        headers=headers,
        json={"session_id": session["id"], "comment": comment},
    )
    assert r.status_code == 201, r.text
    return r.json(), consumer, headers


def _api_request(client: TestClient, owner_h: dict[str, str], producer_id: str, title: str) -> dict:
    """An external developer files an agent_api request via an issued key."""
    dev, dev_h = make_developer(client, owner_h)
    r = client.post(
        f"{API}/agents/{producer_id}/agent-api/keys",
        headers=owner_h,
        json={"issued_to_user_id": dev["id"], "label": "digest-key"},
    )
    assert r.status_code == 200, r.text
    rv = client.post(
        f"{API}/credentials/{r.json()['credential_id']}/agent-api-key/reveal", headers=dev_h
    )
    assert rv.status_code == 200, rv.text
    return file_request(client, producer_id, bearer(rv.json()["token"]), title=title)


def _only_call(mock) -> dict:
    assert mock.call_count == 1, mock.call_args_list
    return mock.call_args.kwargs


def test_external_session_request_is_emailed_in_one_digest(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    1. A consumer files a session request against the publisher's bundle.
    2. A sweep at +11 minutes sends exactly one email to the publisher.
    3. Subject says 1 request; the HTML has agent name, requester name,
       comment excerpt and the configuration deep link.
    4. A second sweep sends nothing (sent rows are not resent).
    """
    pub = _publisher(client, superuser_token_headers, name="Digest Pub One")
    request, consumer, _ = _session_request(
        client, pub["bundle_id"], "Pricing page is unclear to me."
    )
    assert request["target_agent_id"] == pub["id"]

    with digest_email_patched() as send:
        result = run_digest_sweep(db)
        call = _only_call(send)
        assert (result.users_emailed, result.rows_sent, result.rows_failed) == (1, 1, 0)
        assert result.rows_dropped == {}
        assert call["email_to"] == SUPERUSER_EMAIL
        assert call["subject"] == f"{settings.PROJECT_NAME} — 1 new improvement request"
        html = call["html_content"]
        assert "Digest Pub One" in html
        assert "Pricing page is unclear to me." in html
        assert f"/agent/{pub['id']}#configuration" in html
        # Least-identifying label: the local part of the address, never the full email.
        assert consumer["email"].split("@")[0] in html
        assert consumer["email"] not in html

        again = run_digest_sweep(db)
        assert again.users_emailed == 0 and again.rows_sent == 0
        assert send.call_count == 1


def test_self_request_is_not_notified(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """A request on the user's own standalone agent queues nothing."""
    agent = create_agent_via_api(client, superuser_token_headers, name="Self Target")
    drain_tasks()
    session = create_session_via_api(client, superuser_token_headers, agent["id"])
    _seed_message(client, superuser_token_headers, session["id"], "Mine.")
    r = client.post(
        f"{API}/improvement-requests",
        headers=superuser_token_headers,
        json={"session_id": session["id"], "comment": "Own note."},
    )
    assert r.status_code == 201, r.text

    with digest_email_patched() as send:
        result = run_digest_sweep(db)
    assert send.call_count == 0
    assert result.users_emailed == 0 and result.rows_sent == 0
    assert result.rows_dropped == {}


def test_not_due_before_min_age_then_sent(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """A sweep at +5 minutes sends nothing; a later one at +11 sends the digest."""
    pub = _publisher(client, superuser_token_headers, name="Digest Pub Age")
    _session_request(client, pub["bundle_id"], "Too early.")

    with digest_email_patched() as send:
        early = run_digest_sweep(db, minutes_ahead=5)
        assert send.call_count == 0
        assert early.users_emailed == 0 and early.rows_dropped == {}
        late = run_digest_sweep(db, minutes_ahead=11)
        assert late.users_emailed == 1 and late.rows_sent == 1
        assert send.call_count == 1


def test_batching_both_kinds_across_agents_in_one_email(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    3 external requests (2 agents, both kinds) produce ONE email with both
    agent groups; the agent_api item shows its title. A row enqueued after the
    first one is due rides along in the same email.
    """
    h = superuser_token_headers
    pub = _publisher(client, h, name="Batch Pub Alpha")
    producer = setup_producer(client, h, name="Batch Producer Beta")
    _session_request(client, pub["bundle_id"], "First session ask.")
    _session_request(client, pub["bundle_id"], "Second session ask.")
    _api_request(client, h, producer["id"], "Bulk export endpoint wanted")

    with digest_email_patched() as send:
        result = run_digest_sweep(db)
        call = _only_call(send)
    assert result.users_emailed == 1 and result.rows_sent == 3
    assert call["subject"] == f"{settings.PROJECT_NAME} — 3 new improvement requests"
    html = call["html_content"]
    assert "Batch Pub Alpha" in html and "Batch Producer Beta" in html
    assert f"/agent/{pub['id']}#configuration" in html
    assert f"/agent/{producer['id']}#configuration" in html
    assert "First session ask." in html and "Second session ask." in html
    assert "Bulk export endpoint wanted" in html
    assert "across 2 agents" in html


def test_request_filed_after_user_is_due_rides_along(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    The user becomes due via the first request; a second request filed just
    before the sweep (younger than the minimum age) still goes in the same email.
    """
    pub = _publisher(client, superuser_token_headers, name="Digest Pub Ride")
    _session_request(client, pub["bundle_id"], "Old one.")
    _session_request(client, pub["bundle_id"], "Fresh one.")
    with digest_email_patched() as send:
        result = run_digest_sweep(db, minutes_ahead=10)
        call = _only_call(send)
    assert result.rows_sent == 2
    assert "Old one." in call["html_content"] and "Fresh one." in call["html_content"]


def test_handled_or_deleted_request_is_dropped_not_relevant(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    A request moved to in_progress, or deleted, before the sweep is dropped as
    not_relevant and no email goes out. Of two requests with one handled, the
    email lists only the other.
    """
    h = superuser_token_headers
    pub = _publisher(client, h, name="Digest Pub Handled")
    handled, _, _ = _session_request(client, pub["bundle_id"], "Handled one.")
    deleted, _, _ = _session_request(client, pub["bundle_id"], "Deleted one.")
    assert client.patch(
        f"{API}/improvement-requests/{handled['id']}", headers=h, json={"status": "in_progress"}
    ).status_code == 200
    assert client.delete(f"{API}/improvement-requests/{deleted['id']}", headers=h).status_code == 200

    with digest_email_patched() as send:
        result = run_digest_sweep(db)
    assert send.call_count == 0
    assert result.users_emailed == 0
    assert result.rows_dropped == {"not_relevant": 2}

    # Mixed: one handled, one still new.
    pub2 = _publisher(client, h, name="Digest Pub Mixed")
    done, _, _ = _session_request(client, pub2["bundle_id"], "Already handled mixed.")
    _session_request(client, pub2["bundle_id"], "Still open mixed.")
    assert client.patch(
        f"{API}/improvement-requests/{done['id']}", headers=h, json={"status": "completed"}
    ).status_code == 200
    with digest_email_patched() as send:
        result = run_digest_sweep(db)
        call = _only_call(send)
    assert result.rows_sent == 1 and result.rows_dropped == {"not_relevant": 1}
    assert call["subject"].endswith("1 new improvement request")
    assert "Still open mixed." in call["html_content"]
    assert "Already handled mixed." not in call["html_content"]


def test_preference_off_drops_the_row(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """Toggling the type off mid-window drops the row at sweep time; no email."""
    h = superuser_token_headers
    pub = _publisher(client, h, name="Digest Pub Pref")
    _session_request(client, pub["bundle_id"], "Pref test.")
    off = client.put(
        f"{API}/notification-settings/improvement_requests", headers=h, json={"email_enabled": False}
    )
    assert off.status_code == 200, off.text

    with digest_email_patched() as send:
        result = run_digest_sweep(db)
    assert send.call_count == 0
    assert result.rows_dropped == {"preference_off": 1}
    assert result.users_emailed == 0


def test_emails_disabled_drops_rows_without_sending(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """With SMTP unconfigured every row of a due user is dropped emails_disabled."""
    pub = _publisher(client, superuser_token_headers, name="Digest Pub NoSmtp")
    _session_request(client, pub["bundle_id"], "No smtp.")
    with digest_email_patched(emails_enabled=False) as send:
        result = run_digest_sweep(db)
    assert send.call_count == 0
    assert result.rows_dropped == {"emails_disabled": 1}


def test_unconfirmed_owner_is_dropped(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """An owner whose email is unconfirmed gets nothing; the row is dropped."""
    owner, owner_h = create_random_user_with_headers(client)
    assert owner["email_confirmed"] is False
    promote_to_developer(client, superuser_token_headers, owner["id"])
    create_random_ai_credential(client, owner_h, credential_type="anthropic", set_default=True)
    pub = _publisher(client, owner_h, name="Digest Pub Unconfirmed")
    _session_request(client, pub["bundle_id"], "To unconfirmed.")
    with digest_email_patched() as send:
        result = run_digest_sweep(db)
    assert send.call_count == 0
    assert result.rows_dropped == {"email_unconfirmed": 1}


def test_inactive_owner_is_dropped(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """A deactivated owner gets nothing; the row is dropped user_inactive."""
    owner, owner_h = make_developer(client, superuser_token_headers)
    # Confirm the email so the inactive check is the only thing that can drop it.
    token = generate_email_confirmation_token(email=owner["email"])
    assert client.post(f"{API}/confirm-email/", json={"token": token}).status_code == 200
    pub = _publisher(client, owner_h, name="Digest Pub Inactive")
    _session_request(client, pub["bundle_id"], "To inactive.")
    r = client.patch(
        f"{API}/users/{owner['id']}", headers=superuser_token_headers, json={"is_active": False}
    )
    assert r.status_code == 200, r.text
    with digest_email_patched() as send:
        result = run_digest_sweep(db)
    assert send.call_count == 0
    assert result.rows_dropped == {"user_inactive": 1}


def test_smtp_failure_keeps_row_queued_then_retry_succeeds(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    A rejected send (success=False) and a raising send both count as rows_failed
    and keep the row queued; the next sweep retries and exactly one email is
    accepted overall.
    """
    pub = _publisher(client, superuser_token_headers, name="Digest Pub Retry")
    _session_request(client, pub["bundle_id"], "Retry me.")

    with digest_email_patched(success=False) as send:
        r1 = run_digest_sweep(db)
        assert send.call_count == 1
    assert r1.rows_failed == 1 and r1.rows_sent == 0 and r1.users_emailed == 0
    assert r1.rows_dropped == {}

    with digest_email_patched(side_effect=RuntimeError("smtp down")) as send:
        r2 = run_digest_sweep(db)
        assert send.call_count == 1
    assert r2.rows_failed == 1 and r2.rows_sent == 0

    with digest_email_patched() as send:
        r3 = run_digest_sweep(db)
        call = _only_call(send)
    assert r3.users_emailed == 1 and r3.rows_sent == 1 and r3.rows_failed == 0
    assert "Retry me." in call["html_content"]


def test_max_attempts_drops_the_row_after_repeated_failures(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """After MAX_ATTEMPTS failing sweeps the next sweep drops the row max_attempts."""
    pub = _publisher(client, superuser_token_headers, name="Digest Pub Max")
    _session_request(client, pub["bundle_id"], "Never delivered.")

    with digest_email_patched(success=False) as send:
        for _ in range(settings.NOTIFICATION_DIGEST_MAX_ATTEMPTS):
            res = run_digest_sweep(db)
            assert res.rows_failed == 1
        assert send.call_count == settings.NOTIFICATION_DIGEST_MAX_ATTEMPTS
        final = run_digest_sweep(db)
        assert send.call_count == settings.NOTIFICATION_DIGEST_MAX_ATTEMPTS
    assert final.rows_dropped == {"max_attempts": 1}
    assert final.rows_failed == 0 and final.users_emailed == 0


def test_sent_rows_are_purged_after_retention(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """A sweep 8 days after the send purges the sent row (retention is 7 days)."""
    pub = _publisher(client, superuser_token_headers, name="Digest Pub Purge")
    _session_request(client, pub["bundle_id"], "Purge me.")
    with digest_email_patched():
        sent = run_digest_sweep(db)
        assert sent.rows_sent == 1 and sent.rows_purged == 0
        later = run_digest_sweep(db, minutes_ahead=8 * 24 * 60)
    assert later.rows_purged >= 1
    assert later.users_emailed == 0


def test_html_is_escaped_and_transcript_never_leaks(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """
    A comment with markup is escaped in the email; the seeded transcript text
    (privacy: only comment and title are read) never appears.
    """
    pub = _publisher(client, superuser_token_headers, name="Digest Pub Escape")
    _session_request(
        client,
        pub["bundle_id"],
        "<script>x</script>",
        transcript="TRANSCRIPT-SECRET-LINE-42",
    )
    with digest_email_patched() as send:
        run_digest_sweep(db)
        html = _only_call(send)["html_content"]
    assert "&lt;script&gt;" in html
    assert "<script>x</script>" not in html
    assert "TRANSCRIPT-SECRET-LINE-42" not in html


def test_request_creation_survives_enqueue_failure(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """If the enqueue call itself blows up, the request is still created and listable."""
    h = superuser_token_headers
    pub = _publisher(client, h, name="Digest Pub Enqueue Fail")
    consumer, ch = make_user_and_headers(client)
    installed = install_bundle(client, ch, pub["bundle_id"])
    session = create_session_via_api(client, ch, installed["id"])
    _seed_message(client, ch, session["id"], "Hi.")
    with patch(
        "app.services.notifications.notification_service.SystemNotificationService.enqueue",
        side_effect=RuntimeError("boom"),
    ):
        r = client.post(
            f"{API}/improvement-requests",
            headers=ch,
            json={"session_id": session["id"], "comment": "Still created."},
        )
    assert r.status_code == 201, r.text
    listed = client.get(f"{API}/agents/{pub['id']}/improvement-requests", headers=h)
    assert any(x["id"] == r.json()["id"] for x in listed.json()["data"])
    with digest_email_patched() as send:
        result = run_digest_sweep(db)
    assert send.call_count == 0 and result.rows_sent == 0


def test_render_failure_keeps_rows_open_and_later_sweep_sends(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session
) -> None:
    """A template render error counts as rows_failed, no email, rows stay queued."""
    pub = _publisher(client, superuser_token_headers, name="Digest Pub Render")
    _session_request(client, pub["bundle_id"], "Render retry.")

    with digest_email_patched() as send, patch(
        "app.services.notifications.notification_digest_service.render_email_template",
        side_effect=RuntimeError("template broken"),
    ):
        failed = run_digest_sweep(db)
    assert send.call_count == 0
    assert failed.rows_failed == 1 and failed.rows_sent == 0
    assert failed.rows_dropped == {}

    with digest_email_patched() as send:
        ok = run_digest_sweep(db)
        call = _only_call(send)
    assert ok.users_emailed == 1 and ok.rows_sent == 1 and ok.rows_failed == 0
    assert "Render retry." in call["html_content"]
