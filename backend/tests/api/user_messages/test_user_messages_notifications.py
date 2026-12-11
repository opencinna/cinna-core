"""What a message tells people: Socket.IO events, the email, the discovery flag."""
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.services.events import event_service
from app.services.notifications import notification_service as ns
from app.utils import generate_email_confirmation_token
from tests.utils.background_tasks import drain_tasks
from tests.utils.user_message import (
    API,
    Person,
    delete_message,
    mute,
    patch_message,
    post_message,
    send_message,
)

EMAIL_ENDPOINT = "app.services.notifications.notification_service.send_email"
RECEIVED = "user_message_received"
UPDATED = "user_message_updated"


@pytest.fixture(autouse=True)
def clean_throttle() -> Iterator[None]:
    ns._dedup_seen.clear()
    ns._user_window.clear()
    yield
    ns._dedup_seen.clear()
    ns._user_window.clear()


@pytest.fixture
def sent_emails() -> Iterator[MagicMock]:
    mock = MagicMock(return_value=None)
    with (
        patch("app.core.config.settings.SMTP_HOST", "smtp.example.com"),
        patch("app.core.config.settings.EMAILS_FROM_EMAIL", "noreply@example.com"),
        patch(EMAIL_ENDPOINT, mock),
    ):
        yield mock


@pytest.fixture(autouse=True)
def inline_threads() -> Iterator[None]:
    """The notification service sends in a worker thread: run it inline."""
    import anyio.to_thread as to_thread

    original = to_thread.run_sync

    async def run_inline(func, /, *args, **kwargs):
        return func(*args)

    to_thread.run_sync = run_inline
    yield
    to_thread.run_sync = original


# ── Helpers ─────────────────────────────────────────────────────────


def _confirm(client: TestClient, *people: Person) -> None:
    for person in people:
        r = client.post(
            f"{API}/confirm-email/",
            json={"token": generate_email_confirmation_token(email=person.email)},
        )
        assert r.status_code == 200, r.text


def _events() -> list[dict]:
    return event_service.socketio_connector.emitted_events


def _heard(person: Person, kind: str | None = None) -> list[dict]:
    """Message events in the person's room: ``{type, meta}``."""
    return [
        {"type": e["data"]["type"], "meta": e["data"]["meta"]}
        for e in _events()
        if e["room"] == f"user_{person.id}"
        and e["data"]["type"] in (RECEIVED, UPDATED)
        and (kind is None or e["data"]["type"] == kind)
    ]


def _message_events() -> list[dict]:
    return [e for e in _events() if e["data"].get("type") in (RECEIVED, UPDATED)]


def _only(message: dict) -> dict:
    return {"message_id": message["id"]}


def _rename(client: TestClient, person: Person, name: str) -> None:
    r = client.patch(f"{API}/users/me", headers=person.headers, json={"full_name": name})
    assert r.status_code == 200, r.text


def _mails(mock: MagicMock) -> list[dict]:
    drain_tasks()
    return [c.kwargs for c in mock.call_args_list]


# ── Events ──────────────────────────────────────────────────────────


def test_send_tells_the_recipient_and_the_senders_other_devices(
    client: TestClient, alice: Person, bob: Person, carol: Person
) -> None:
    message = send_message(client, alice, bob)

    assert _heard(bob) == [{"type": RECEIVED, "meta": _only(message)}]
    assert _heard(alice) == [{"type": UPDATED, "meta": _only(message)}]
    assert _heard(carol) == []
    assert all(e["data"]["meta"] == _only(message) for e in _message_events())


def test_muted_send_tells_only_the_sender(
    client: TestClient, alice: Person, bob: Person
) -> None:
    normal = send_message(client, alice, bob)
    assert _heard(bob, RECEIVED) == [{"type": RECEIVED, "meta": _only(normal)}]
    _events().clear()

    mute(client, bob, alice)
    muted = send_message(client, alice, bob)

    assert _heard(bob) == []
    assert _heard(alice) == [{"type": UPDATED, "meta": _only(muted)}]


def test_reply_also_tells_the_senders_devices_about_the_original(
    client: TestClient, alice: Person, bob: Person
) -> None:
    original = send_message(client, alice, bob)
    _events().clear()

    reply = send_message(client, bob, alice, reply_to=original["id"])

    assert _heard(alice, RECEIVED) == [{"type": RECEIVED, "meta": _only(reply)}]
    bobs = _heard(bob)
    assert {"type": UPDATED, "meta": _only(reply)} in bobs
    assert {"type": UPDATED, "meta": _only(original)} in bobs
    assert len(bobs) == 2
    assert _heard(alice, UPDATED) == []


def test_patch_and_delete_tell_only_the_caller(
    client: TestClient, alice: Person, bob: Person
) -> None:
    message = send_message(client, alice, bob)
    _events().clear()

    patch_message(client, bob, message["id"], read=True)
    assert _heard(bob) == [{"type": UPDATED, "meta": _only(message)}]
    assert _message_events() and all(e["room"] == f"user_{bob.id}" for e in _message_events())
    _events().clear()

    patch_message(client, bob, message["id"], archived=True)
    assert _heard(bob) == [{"type": UPDATED, "meta": _only(message)}]
    assert _heard(alice) == []
    _events().clear()

    delete_message(client, alice, message["id"])
    assert _heard(alice) == [{"type": UPDATED, "meta": _only(message)}]
    assert _heard(bob) == []


def test_muting_emits_no_message_events(
    client: TestClient, alice: Person, bob: Person
) -> None:
    send_message(client, alice, bob)
    assert _heard(bob, RECEIVED)  # the harness hears sends
    _events().clear()

    mute(client, bob, alice)

    assert _message_events() == []


def test_a_retry_with_the_same_client_ref_emits_nothing(
    client: TestClient, alice: Person, bob: Person
) -> None:
    first = send_message(client, alice, bob, client_ref="ref-1")
    assert _heard(bob, RECEIVED)
    _events().clear()

    r = post_message(client, alice, bob, client_ref="ref-1")

    assert r.status_code == 200, r.text
    assert r.json()["id"] == first["id"]
    assert _message_events() == []


@pytest.mark.parametrize("route", ["me", "admin"])
@pytest.mark.parametrize("leaving", ["sender", "recipient"])
def test_account_deletion_tells_the_surviving_holder(
    client: TestClient,
    alice: Person,
    bob: Person,
    superuser_token_headers: dict[str, str],
    route: str,
    leaving: str,
) -> None:
    gone, stays = (alice, bob) if leaving == "sender" else (bob, alice)
    message = send_message(client, alice, bob)
    _events().clear()

    if route == "me":
        r = client.delete(f"{API}/users/me", headers=gone.headers)
    else:
        r = client.delete(f"{API}/users/{gone.id}", headers=superuser_token_headers)
    assert r.status_code == 200, r.text

    assert {"type": UPDATED, "meta": _only(message)} in _heard(stays)
    assert _heard(stays, RECEIVED) == []
    assert _heard(gone, RECEIVED) == []


# ── Email ───────────────────────────────────────────────────────────


def test_each_message_sends_one_email_with_sender_title_and_link(
    client: TestClient, alice: Person, bob: Person, sent_emails: MagicMock
) -> None:
    _confirm(client, alice, bob)
    _rename(client, alice, "Alice Liddell")

    message = send_message(
        client,
        alice,
        bob,
        title="Quarterly numbers",
        summary="SUMMARY-SENTINEL-1",
        body="BODY-SENTINEL-2",
        files=[("FILENAME-SENTINEL-3.txt", b"data")],
    )
    mails = _mails(sent_emails)

    assert len(mails) == 1
    mail = mails[0]
    assert mail["email_to"] == bob.email
    assert "Alice Liddell" in mail["subject"]
    assert "Quarterly numbers" in mail["subject"]
    html = mail["html_content"]
    assert "Alice Liddell" in html
    assert "Quarterly numbers" in html
    assert f"{settings.FRONTEND_HOST}/message/{message['id']}" in html
    for sentinel in ("SUMMARY-SENTINEL-1", "BODY-SENTINEL-2", "FILENAME-SENTINEL-3"):
        assert sentinel not in html
        assert sentinel not in mail["subject"]

    send_message(client, alice, bob)
    assert len(_mails(sent_emails)) == 2


def test_the_sender_is_named_by_email_without_a_full_name(
    client: TestClient, alice: Person, bob: Person, sent_emails: MagicMock
) -> None:
    _confirm(client, alice, bob)
    send_message(client, alice, bob)

    mails = _mails(sent_emails)

    assert len(mails) == 1
    assert alice.email in mails[0]["html_content"]


def test_html_in_title_and_name_is_escaped(
    client: TestClient, alice: Person, bob: Person, sent_emails: MagicMock
) -> None:
    _confirm(client, alice, bob)
    _rename(client, alice, '<a href="http://evil.test">Eve</a>')

    send_message(client, alice, bob, title='<img src=x onerror="alert(1)">')
    mails = _mails(sent_emails)

    assert len(mails) == 1
    html = mails[0]["html_content"]
    assert "<img src=x" not in html
    assert "&lt;img" in html
    assert '<a href="http://evil.test">' not in html
    assert "&lt;a href=" in html


def test_newlines_in_name_and_title_stay_out_of_the_subject(
    client: TestClient, alice: Person, bob: Person, sent_emails: MagicMock
) -> None:
    _confirm(client, alice, bob)
    _rename(client, alice, "Mallory\r\nBcc: victim@example.com")

    send_message(client, alice, bob, title="Hello\nX-Injected: yes\r\nthere")
    mails = _mails(sent_emails)

    assert len(mails) == 1
    subject = mails[0]["subject"]
    assert "\n" not in subject and "\r" not in subject
    assert "Mallory" in subject
    assert "Hello" in subject


def test_no_email_when_the_recipient_turned_it_off(
    client: TestClient, alice: Person, bob: Person, sent_emails: MagicMock
) -> None:
    _confirm(client, alice, bob)
    send_message(client, alice, bob)
    assert len(_mails(sent_emails)) == 1  # the normal case does send

    r = client.put(
        f"{API}/notification-settings/user_message",
        headers=bob.headers,
        json={"email_enabled": False},
    )
    assert r.status_code == 200, r.text
    send_message(client, alice, bob)

    assert len(_mails(sent_emails)) == 1


def test_no_email_when_the_sender_is_unconfirmed(
    client: TestClient, alice: Person, bob: Person, carol: Person, sent_emails: MagicMock
) -> None:
    _confirm(client, bob, carol)  # bob and carol are confirmed, alice is not
    send_message(client, carol, bob)
    assert len(_mails(sent_emails)) == 1  # the normal case does send

    message = send_message(client, alice, bob)

    assert len(_mails(sent_emails)) == 1
    # The message still arrives.
    assert _heard(bob, RECEIVED)[-1] == {"type": RECEIVED, "meta": _only(message)}


def test_no_email_when_the_recipient_is_unconfirmed(
    client: TestClient, alice: Person, bob: Person, carol: Person, sent_emails: MagicMock
) -> None:
    _confirm(client, alice, carol)  # bob is not
    send_message(client, alice, carol)
    assert len(_mails(sent_emails)) == 1  # the normal case does send

    send_message(client, alice, bob)

    assert len(_mails(sent_emails)) == 1


def test_no_email_for_a_muted_sender(
    client: TestClient, alice: Person, bob: Person, sent_emails: MagicMock
) -> None:
    _confirm(client, alice, bob)
    send_message(client, alice, bob)
    assert len(_mails(sent_emails)) == 1  # the normal case does send

    mute(client, bob, alice)
    send_message(client, alice, bob)

    assert len(_mails(sent_emails)) == 1


def test_five_message_emails_do_not_silence_a_session_error(
    client: TestClient, alice: Person, bob: Person, sent_emails: MagicMock
) -> None:
    """Messages have their own cap: other people could otherwise fill the shared one."""
    import asyncio
    import uuid

    from app.core.db import create_session
    from app.services.notifications.notification_catalog import NotificationType
    from app.services.notifications.notification_service import (
        MAX_PER_WINDOW,
        SystemNotificationService,
    )

    _confirm(client, alice, bob)
    for _ in range(MAX_PER_WINDOW + 1):
        send_message(client, alice, bob)
    mails = _mails(sent_emails)
    assert len(mails) == MAX_PER_WINDOW  # the sixth is held back by the own cap
    sent_emails.reset_mock()

    session_id = str(uuid.uuid4())
    with create_session() as session:
        asyncio.run(
            SystemNotificationService.notify(
                session,
                user_id=uuid.UUID(bob.id),
                notification_type=NotificationType.SESSION_ERROR,
                context={
                    "project_name": settings.PROJECT_NAME,
                    "agent_name": "Agent",
                    "session_title": "Session",
                    "error_text": "boom",
                    "session_id": session_id,
                    "link": f"{settings.FRONTEND_HOST}/sessions/{session_id}",
                },
            )
        )
    assert len(_mails(sent_emails)) == 1


# ── Discovery ───────────────────────────────────────────────────────


def test_discovery_announces_messages(client: TestClient) -> None:
    r = client.get("/.well-known/cinna-desktop")

    assert r.status_code == 200, r.text
    assert r.json()["messages"] == 1


def test_bidi_controls_stay_out_of_the_subject(
    client: TestClient, alice: Person, bob: Person, sent_emails: MagicMock
) -> None:
    _confirm(client, alice, bob)
    _rename(client, alice, "Eve\u202eevil")

    send_message(client, alice, bob, title="Pay\u2066 now\u2069\u202a")
    mails = _mails(sent_emails)

    assert len(mails) == 1
    subject = mails[0]["subject"]
    for code in (*range(0x202A, 0x202F), *range(0x2066, 0x206A)):
        assert chr(code) not in subject
    assert "Eveevil" in subject
    assert "Pay now" in subject


def test_the_email_queries_run_off_the_event_loop_thread(
    client: TestClient, alice: Person, bob: Person, sent_emails: MagicMock
) -> None:
    import anyio.to_thread as to_thread

    from app.services.messages import user_message_notifier as notifier

    in_worker = False
    seen: dict[str, bool] = {}

    async def marked_inline(func, /, *args, **kwargs):  # noqa: ARG001  # type: ignore[no-untyped-def]
        # Inline (one test connection), but marked so the spies can tell a
        # call made through the worker hand-off from one made on the loop.
        nonlocal in_worker
        in_worker = True
        try:
            return func(*args)
        finally:
            in_worker = False

    real_create_session = notifier.create_session
    real_prepare = ns.SystemNotificationService.prepare

    def spy_session():  # type: ignore[no-untyped-def]
        seen["session"] = in_worker
        return real_create_session()

    def spy_prepare(*args, **kwargs):  # type: ignore[no-untyped-def]
        seen["prepare"] = in_worker
        return real_prepare(*args, **kwargs)

    _confirm(client, alice, bob)
    with (
        patch.object(to_thread, "run_sync", marked_inline),
        patch.object(notifier, "create_session", spy_session),
        patch.object(
            ns.SystemNotificationService, "prepare", staticmethod(spy_prepare)
        ),
    ):
        send_message(client, alice, bob)

    assert seen == {"session": True, "prepare": True}
    assert len(_mails(sent_emails)) == 1
