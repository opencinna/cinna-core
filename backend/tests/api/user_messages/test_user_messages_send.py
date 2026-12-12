"""Sending: what arrives, retries, files, limits, and nothing left after a failure."""
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app.core.config import settings
from tests.utils.user_message import (
    API,
    MESSAGES,
    Person,
    account_deleted_during,
    age_sends,
    box_ids,
    build_payload,
    delete_message,
    failing_insert,
    fetch_file,
    get_message,
    ids,
    list_messages,
    missed_sends,
    on_disk,
    post_message,
    post_payload,
    read_files,
    send_message,
    stored_message_ids,
)


def test_message_with_files_reaches_the_recipient(
    client: TestClient, alice: Person, bob: Person
) -> None:
    """V1: Alice sends two files, one in a folder; both people see the message."""
    page_html = b"<script>alert(1)</script>"
    numbers = bytes(range(256))

    # ── Phase 1: Alice sends ──────────────────────────────────────────
    r = post_message(
        client,
        alice,
        bob,
        title="  Quarterly\n\t numbers ",
        summary="Please check",
        body="# Hi\n\n  **there** ",
        files=[("site/index.html", page_html), ("numbers.bin", numbers)],
    )
    assert r.status_code == 201, r.text
    sent = r.json()
    files = sent.pop("files")
    assert [(f["name"], f["size"]) for f in files] == [
        ("numbers.bin", len(numbers)),
        ("site/index.html", len(page_html)),
    ]
    assert all(set(f) == {"id", "name", "size", "mime_type"} for f in files)
    assert sent == {
        "id": sent["id"],
        "thread_id": sent["id"],
        "reply_to": None,
        "sender": alice.public,
        "recipient": bob.public,
        "title": "Quarterly numbers",
        "summary": "Please check",
        "body": "# Hi\n\n  **there** ",
        "created_at": sent["created_at"],
        "updated_at": sent["created_at"],
        "read_at": None,
        "handled_at": None,
        "archived": False,
        "origin_session_id": None,
        "reply_to_origin_session_id": None,
    }

    # ── Phase 2: Bob reads the same; the list leaves the body out ─────
    expected = {**sent, "files": files}
    assert get_message(client, bob, sent["id"]) == expected
    del expected["body"]
    assert list_messages(client, bob) == {
        "data": [expected],
        "count": 1,
        "waiting_count": 1,
        "drafts_pending_count": 0,
    }

    # ── Phase 3: Alice has it in "sent", and nothing waiting ──────────
    assert list_messages(client, alice, "sent") == {
        "data": [expected],
        "count": 1,
        "waiting_count": 0,
        "drafts_pending_count": 0,
    }
    assert box_ids(client, alice) == {"inbox": [], "sent": [sent["id"]], "archived": []}

    # ── Phase 4: the files download exactly, and never open inline ────
    for person in (alice, bob):
        assert read_files(client, person, {**sent, "files": files}) == {
            "numbers.bin": numbers,
            "site/index.html": page_html,
        }
    headers = fetch_file(client, bob, sent["id"], files[1]["id"]).headers
    assert headers["content-disposition"] == 'attachment; filename="index.html"'
    assert headers["content-type"] == "application/octet-stream"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["cache-control"] == "private, no-store"

    # ── Phase 5: the path without a slash sends and lists too ─────────
    r = client.post(
        MESSAGES,
        headers=alice.headers,
        files=[("payload", (None, json.dumps(build_payload(bob, body=""))))],
    )
    assert r.status_code == 201, r.text
    assert (r.json()["body"], r.json()["files"]) == ("", [])
    r = client.get(MESSAGES, headers=bob.headers)
    assert ids(r.json()) == [r.json()["data"][0]["id"], sent["id"]]
    assert ids(list_messages(client, bob, skip=1, limit=1)) == [sent["id"]]


# ── Retries ─────────────────────────────────────────────────────────


def test_retry_returns_the_first_message(
    client: TestClient,
    alice: Person,
    bob: Person,
    carol: Person,
    superuser_token_headers: dict[str, str],
    user_message_storage_dir: Path,
) -> None:
    """V2: the same client_ref and content never sends twice."""
    files = [("a.txt", b"one"), ("b.txt", b"two")]
    payload = build_payload(bob)
    earlier = send_message(client, alice, bob)
    r = post_payload(client, alice, payload, files)
    assert r.status_code == 201, r.text
    first = r.json()
    disk = on_disk(user_message_storage_dir)

    # ── Phase 1: same content, whatever the order of the files → 200 ──
    for again in (files, files[::-1]):
        r = post_payload(client, alice, payload, again)
        assert (r.status_code, r.json()) == (200, first)

    # ── Phase 2: anything different → 409 ─────────────────────────────
    changes: list[dict[str, Any]] = [
        {"title": "Other"},
        {"summary": "Other"},
        {"body": "Other"},
        {"recipient_id": carol.id},
        {"reply_to": earlier["id"]},
    ]
    changed = [({**payload, **change}, files) for change in changes]
    changed += [
        (payload, [("a.txt", b"one"), ("b.txt", b"TWO")]),
        (payload, [("a.txt", b"one"), ("c.txt", b"two")]),
        (payload, files[:1]),
        (payload, []),
    ]
    for other_payload, other_files in changed:
        r = post_payload(client, alice, other_payload, other_files)
        assert (r.status_code, r.json()) == (409, {"detail": "client_ref_conflict"})

    # ── Phase 3: one message, one set of files, no scratch ────────────
    assert ids(list_messages(client, bob)) == [first["id"], earlier["id"]]
    assert ids(list_messages(client, carol)) == []
    assert on_disk(user_message_storage_dir) == disk

    # ── Phase 4: a client_ref belongs to its sender ───────────────────
    theirs = send_message(client, bob, alice, client_ref=payload["client_ref"])
    assert theirs["id"] != first["id"]

    # ── Phase 5: a retry outlives the recipient's deactivation ────────
    r = client.patch(
        f"{API}/users/{bob.id}", headers=superuser_token_headers, json={"is_active": False}
    )
    assert r.status_code == 200, r.text
    r = post_payload(client, alice, payload, files)
    assert (r.status_code, r.json()) == (200, first)


@pytest.mark.parametrize("missed", [1, 2], ids=["found-under-lock", "unique-constraint"])
def test_retry_that_lost_the_race(
    client: TestClient,
    alice: Person,
    bob: Person,
    user_message_storage_dir: Path,
    missed: int,
) -> None:
    files = [("a.txt", b"one")]
    payload = build_payload(bob)
    r = post_payload(client, alice, payload, files)
    first = r.json()
    disk = on_disk(user_message_storage_dir)

    with missed_sends(missed) as lookups:
        r = post_payload(client, alice, payload, files)
    assert lookups.call_count == missed + 1
    assert (r.status_code, r.json()) == (200, first)

    with missed_sends(missed):
        r = post_payload(client, alice, {**payload, "title": "Other"}, files)
    assert (r.status_code, r.json()) == (409, {"detail": "client_ref_conflict"})

    assert ids(list_messages(client, bob)) == [first["id"]]
    assert on_disk(user_message_storage_dir) == disk


def test_retry_after_deleting_does_not_tell_what_the_recipient_did(
    client: TestClient, alice: Person, bob: Person
) -> None:
    payload = build_payload(bob)
    message = post_payload(client, alice, payload).json()
    delete_message(client, alice, message["id"])

    held = post_payload(client, alice, payload)
    assert (held.status_code, held.json()) == (409, {"detail": "client_ref_used"})
    assert get_message(client, bob, message["id"])["title"] == payload["title"]

    # Now no one holds it, and the answer is the same.
    delete_message(client, bob, message["id"])
    purged = post_payload(client, alice, payload)
    assert (purged.status_code, purged.content) == (held.status_code, held.content)
    assert ids(list_messages(client, bob)) == []


# ── Refused sends ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "detail"),
    [
        (".env", "These files cannot be uploaded: .env"),
        (".env.local", "These files cannot be uploaded: .env.local"),
        ("keys/x.pem", "These files cannot be uploaded: keys/x.pem"),
        ("credentials/a", "These files cannot be uploaded: credentials/"),
        (".git/config", "These files cannot be uploaded: .git/"),
        ("../x", None),
        ("a/../../x", None),
        ("/abs", None),
        ("OK.txt", None),  # ok.txt is there too
        pytest.param("x" * 300, None, id="longer than the disk allows"),
    ],
)
def test_one_refused_file_refuses_the_message(
    client: TestClient,
    db: Session,
    alice: Person,
    bob: Person,
    user_message_storage_dir: Path,
    name: str,
    detail: str | None,
) -> None:
    """V10: refused, not dropped, and nothing of it stays."""
    uploads = [[("ok.txt", b"fine"), (name, b"x")]]
    if name != "OK.txt":
        uploads.append([(name, b"x")])
    for files in uploads:
        r = post_message(client, alice, bob, files=files)
        assert r.status_code == 400, r.text
        if detail:
            assert r.json() == {"detail": detail}
        assert on_disk(user_message_storage_dir) == []
    assert stored_message_ids(db) == set()


def test_files_from_app_data_storage_are_attached(
    client: TestClient, alice: Person, bob: Person
) -> None:
    """D14: ``app-data/storage/`` is allowed, whatever the case."""
    r = post_message(
        client,
        alice,
        bob,
        files=[("app-data/storage/report.csv", b"a,b"), ("App-Data/Storage/x", b"y")],
    )
    assert r.status_code == 201, r.text
    assert sorted(f["name"] for f in r.json()["files"]) == [
        "App-Data/Storage/x",
        "app-data/storage/report.csv",
    ]


@pytest.mark.parametrize(
    ("name", "detail"),
    [
        ("app-data/desktop.json", "app-data/"),
        ("app-data/x", "app-data/"),
        ("app-data/storage/credentials/x", "app-data/storage/credentials/"),
        ("App-Data/Storage/Credentials/x", "App-Data/Storage/Credentials/"),
        ("app-data/storage/.env", "app-data/storage/.env"),
        ("app-data/storage/.claude/x", "app-data/storage/.claude/"),
        ("app-data/storage/k.pem", "app-data/storage/k.pem"),
        ("app-data/storage/node_modules/x", "app-data/storage/node_modules/"),
        ("app-data/storage/.git/config", "app-data/storage/.git/"),
    ],
)
def test_app_data_outside_storage_stays_refused(
    client: TestClient,
    db: Session,
    alice: Person,
    bob: Person,
    user_message_storage_dir: Path,
    name: str,
    detail: str,
) -> None:
    r = post_message(
        client, alice, bob, files=[("app-data/storage/ok.txt", b"1"), (name, b"x")]
    )
    assert r.status_code == 400, r.text
    assert r.json() == {"detail": f"These files cannot be uploaded: {detail}"}
    assert on_disk(user_message_storage_dir) == []
    assert stored_message_ids(db) == set()


def test_refused_files_are_all_named_and_a_folder_once(
    client: TestClient, alice: Person, bob: Person
) -> None:
    names = ["credentials/b", "ok.txt", ".env", "credentials/a"]
    r = post_message(client, alice, bob, files=[(name, b"x") for name in names])
    assert (r.status_code, r.json()) == (
        400,
        {"detail": "These files cannot be uploaded: .env, credentials/"},
    )


def test_file_limits(
    client: TestClient,
    db: Session,
    alice: Person,
    bob: Person,
    user_message_storage_dir: Path,
) -> None:
    many = [(f"{i}.txt", b"x") for i in range(21)]
    with (
        patch.object(settings, "USER_MESSAGE_MAX_FILE_BYTES", 600),
        patch.object(settings, "USER_MESSAGE_MAX_TOTAL_BYTES", 1000),
    ):
        over: list[list[tuple[str, bytes]]] = [
            many,
            [("ok.txt", b"x"), ("big.bin", b"x" * 601)],
            [("a.bin", b"x" * 501), ("b.bin", b"x" * 500)],
        ]
        for files in over:
            r = post_message(client, alice, bob, files=files)
            assert r.status_code == 413, r.text
            assert on_disk(user_message_storage_dir) == []
        assert stored_message_ids(db) == set()

        # Exactly at each limit is fine.
        at: list[list[tuple[str, bytes]]] = [
            many[:20],
            [("big.bin", b"x" * 600)],
            [("a.bin", b"x" * 500), ("b.bin", b"x" * 500)],
        ]
        for files in at:
            message = send_message(client, alice, bob, files=files)
            assert read_files(client, bob, message) == dict(files)


def test_file_limits_are_not_the_artifact_ones(
    client: TestClient, alice: Person, bob: Person
) -> None:
    with (
        patch.object(settings, "ARTIFACT_MAX_REVISION_BYTES", 1),
        patch.object(settings, "ARTIFACT_MAX_REVISION_FILES", 1),
        patch.object(settings, "ARTIFACT_MAX_FILE_BYTES", 1),
    ):
        send_message(client, alice, bob, files=[("a.txt", b"one"), ("b.txt", b"two")])


def test_request_body_cap(
    client: TestClient, db: Session, alice: Person, bob: Person
) -> None:
    """Refused before the form is parsed, with or without a Content-Length."""
    headers = {**alice.headers, "Content-Type": "multipart/form-data; boundary=cap"}

    def form() -> bytes:
        part = '--cap\r\nContent-Disposition: form-data; name="'
        return (
            f'{part}payload"\r\n\r\n{json.dumps(build_payload(bob))}\r\n'
            f'{part}files"; filename="a.bin"\r\n\r\n{"x" * 5000}\r\n--cap--\r\n'
        ).encode()

    def chunked() -> Iterator[bytes]:
        body = form()
        yield from (body[i : i + 1000] for i in range(0, len(body), 1000))

    paths = (MESSAGES, f"{MESSAGES}/")
    with (
        patch.object(settings, "USER_MESSAGE_MAX_TOTAL_BYTES", 1000),
        patch.object(settings, "ARTIFACT_UPLOAD_OVERHEAD_BYTES", 1000),
    ):
        for path in paths:
            for body in (form(), chunked()):
                r = client.post(path, headers=headers, content=body)
                assert (r.status_code, r.json()) == (
                    413,
                    {"detail": "Upload body is larger than 2000 bytes"},
                )
        # Only sending is capped, not what happens to share the word.
        r = client.post(
            f"{API}/sessions/{uuid.uuid4()}/messages", headers=headers, content=form()
        )
        assert r.status_code != 413
    assert stored_message_ids(db) == set()

    # The same requests are fine under the cap.
    for path in paths:
        for body in (form(), chunked()):
            r = client.post(path, headers=headers, content=body)
            assert r.status_code == 201, r.text


def test_text_limits(client: TestClient, db: Session, alice: Person, bob: Person) -> None:
    """Refused texts are 422, and the refusal never repeats the message."""
    secret = "sentinel-4711"
    bad: list[dict[str, Any]] = [
        {"client_ref": ""},
        {"client_ref": "r" * 101},
        {"title": ""},
        {"title": " \n "},
        {"title": "t" * 201},
        {"summary": ""},
        {"summary": "s" * 501},
        {"body": "b" * 204_801},
        {"body": "é" * 102_401},  # the limit is bytes
        {"client_ref": f"{secret}\x00"},
        {"title": f"{secret}\x00"},
        {"summary": f"{secret}\x00"},
        {"body": f"{secret}\x00"},
        {"body": None},
        {"title": None},
        {"summary": None},
        {"client_ref": None},
        {"recipient_id": "nobody"},
        {"reply_to": "nothing"},
        {"body": 5},
    ]
    for change in bad:
        payload = build_payload(bob, **{"body": secret, "summary": secret, **change})
        r = post_payload(client, alice, payload)
        assert r.status_code == 422, (change, r.text[:300])
        assert isinstance(r.json()["detail"], list)
        assert secret not in r.text

    broken = [
        secret,
        f'{{"title": "{secret}"',
        f'["{secret}"]',
        json.dumps(build_payload(bob, body="X")).replace('"X"', f'"{secret}\\ud800"'),
    ]
    for raw in broken:
        r = post_payload(client, alice, raw)
        assert r.status_code == 422, r.text
        assert secret not in r.text
    assert client.post(f"{MESSAGES}/", headers=alice.headers).status_code == 422
    assert stored_message_ids(db) == set()

    # Exactly at each limit is fine.
    longest = {
        "client_ref": "r" * 100,
        "title": "t" * 200,
        "summary": "s" * 500,
        "body": "é" * 102_400,
    }
    message = send_message(client, alice, bob, **longest)
    del longest["client_ref"]
    assert get_message(client, bob, message["id"]).items() >= longest.items()


def test_refused_recipients(
    client: TestClient,
    db: Session,
    alice: Person,
    bob: Person,
    superuser_token_headers: dict[str, str],
    user_message_storage_dir: Path,
) -> None:
    r = client.patch(
        f"{API}/users/{bob.id}", headers=superuser_token_headers, json={"is_active": False}
    )
    assert r.status_code == 200, r.text

    files = [("a.txt", b"one")]
    r = post_message(client, alice, alice, files=files)
    assert (r.status_code, r.json()) == (400, {"detail": "recipient_self"})
    for recipient in (bob.id, str(uuid.uuid4())):
        r = post_message(client, alice, recipient, files=files)
        assert (r.status_code, r.json()) == (404, {"detail": "recipient_unavailable"})
    assert stored_message_ids(db) == set()
    assert on_disk(user_message_storage_dir) == []


def test_failure_after_the_files_are_in_place_leaves_nothing(
    client: TestClient,
    db: Session,
    alice: Person,
    bob: Person,
    user_message_storage_dir: Path,
) -> None:
    payload = build_payload(bob)
    files = [("a.txt", b"one")]
    seen: list[str] = []
    commit = db.commit

    def failing_commit() -> None:
        seen.extend(on_disk(user_message_storage_dir))
        if not seen:
            return commit()  # not the send's
        raise RuntimeError("commit failed")

    with (
        patch.object(db, "commit", failing_commit),
        pytest.raises(RuntimeError, match="commit failed"),
    ):
        post_payload(client, alice, payload, files)
    assert any(name.endswith("/a.txt") and ".tmp" not in name for name in seen)

    assert on_disk(user_message_storage_dir) == []
    assert stored_message_ids(db) == set()

    # It was never sent, so the same send now goes through.
    r = post_payload(client, alice, payload, files)
    assert r.status_code == 201, r.text
    assert read_files(client, bob, r.json()) == {"a.txt": b"one"}


def test_sender_deleted_while_the_send_waits(
    client: TestClient, db: Session, alice: Person, bob: Person
) -> None:
    with account_deleted_during(db, alice, "lock_wait"):
        r = post_message(client, alice, bob)
    assert (r.status_code, r.json()) == (404, {"detail": "User not found"})
    assert stored_message_ids(db) == set()


def test_database_error_of_a_send_does_not_carry_its_text(
    client: TestClient, alice: Person, bob: Person
) -> None:
    """The error that escapes, and the one the retry chains to, hide their parameters."""
    with failing_insert("SECRET-BODY"), pytest.raises(IntegrityError) as raised:
        post_message(client, alice, bob)
    error: BaseException | None = raised.value
    while error is not None:
        assert "SECRET-BODY" not in str(error)
        error = error.__cause__ or error.__context__


# ── Rate limit ──────────────────────────────────────────────────────


def test_send_limit(
    client: TestClient, db: Session, alice: Person, bob: Person, carol: Person
) -> None:
    """Three an hour: only messages created count, and they count for an hour."""
    payload = build_payload(bob)
    changed = {**payload, "title": "Other"}

    with patch.object(settings, "USER_MESSAGE_SENDS_PER_HOUR", 3):
        # ── Phase 1: refusals, conflicts and retries don't count ──────
        first = post_payload(client, alice, payload).json()
        for _ in range(3):
            assert post_message(client, alice, alice).status_code == 400
            assert post_message(client, alice, str(uuid.uuid4())).status_code == 404
            assert post_message(client, alice, bob, title="").status_code == 422
            files = [(".env", b"x")]
            assert post_message(client, alice, bob, files=files).status_code == 400
            assert post_payload(client, alice, changed).status_code == 409
            assert post_payload(client, alice, payload).status_code == 200
        send_message(client, alice, carol)
        send_message(client, alice, bob)

        # ── Phase 2: the fourth is refused ────────────────────────────
        r = post_message(client, alice, bob)
        assert (r.status_code, r.json()) == (429, {"detail": "rate_limited"})
        assert 3500 < int(r.headers["retry-after"]) <= 3600

        # ── Phase 3: retries still get their answer at the limit ──────
        r = post_payload(client, alice, payload)
        assert (r.status_code, r.json()) == (200, first)
        assert post_payload(client, alice, changed).status_code == 409

        # ── Phase 4: purging a message refunds nothing ────────────────
        delete_message(client, alice, first["id"])
        delete_message(client, bob, first["id"])
        assert post_message(client, alice, bob).status_code == 429

        # ── Phase 5: the limit is per sender ──────────────────────────
        send_message(client, bob, alice)

        # ── Phase 6: an hour later Alice can send again ───────────────
        age_sends(db, alice, "59 minutes")
        r = post_message(client, alice, bob)
        assert r.status_code == 429
        assert 0 < int(r.headers["retry-after"]) <= 60
        age_sends(db, alice, "1 minute")
        send_message(client, alice, bob)
