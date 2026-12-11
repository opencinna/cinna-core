"""What is left of messages after an account is deleted, and the hourly sweep."""
import os
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from tests.utils.user_message import (
    API,
    NOT_FOUND,
    Person,
    account_deleted_during,
    age_sends,
    build_payload,
    delete_message,
    delete_user_by_sql,
    fetch_message,
    get_message,
    get_thread,
    ids,
    list_messages,
    list_mutes,
    mute,
    on_disk,
    patch_message,
    post_message,
    post_payload,
    read_files,
    run_hourly_cleanup,
    send_message,
    stored_message_ids,
)


def _delete_account(
    client: TestClient, person: Person, route: str, superuser_headers: dict[str, str]
) -> None:
    if route == "me":
        r = client.delete(f"{API}/users/me", headers=person.headers)
    else:
        r = client.delete(f"{API}/users/{person.id}", headers=superuser_headers)
    assert r.status_code == 200, r.text


def _age(path: Path, hours: float) -> None:
    then = time.time() - hours * 3600
    os.utime(path, (then, then))


@pytest.mark.parametrize("route", ["me", "admin"])
@pytest.mark.parametrize("leaving", ["sender", "recipient"])
def test_deleted_account_leaves_the_other_side_its_copies(
    client: TestClient,
    db: Session,
    alice: Person,
    bob: Person,
    carol: Person,
    superuser_token_headers: dict[str, str],
    user_message_storage_dir: Path,
    route: str,
    leaving: str,
) -> None:
    """Alice writes to Bob; one of them deletes the account."""
    gone, stays = (alice, bob) if leaving == "sender" else (bob, alice)
    box = "inbox" if stays is bob else "sent"

    shared = send_message(client, alice, bob, files=[("a/shared.txt", b"shared")])
    reply = send_message(client, bob, alice, reply_to=shared["id"])
    archived = send_message(client, alice, bob)
    patch_message(client, stays, archived["id"], archived=True)
    private = send_message(client, alice, bob, files=[("private.txt", b"private")])
    delete_message(client, stays, private["id"])
    unrelated = send_message(client, carol, stays)
    mute(client, gone, stays)
    mute(client, stays, gone)
    mute(client, stays, carol)
    before = {m["id"]: get_message(client, stays, m["id"]) for m in (shared, reply, archived)}
    unrelated_before = get_message(client, stays, unrelated["id"])

    _delete_account(client, gone, route, superuser_token_headers)

    # ── Phase 1: the survivor keeps everything but the person ─────────
    for message_id, old in before.items():
        new = get_message(client, stays, message_id)
        assert new["updated_at"] > old["updated_at"]
        role = "sender" if old["sender"]["id"] == gone.id else "recipient"
        assert new == {**old, role: None, "updated_at": new["updated_at"]}
    assert read_files(client, stays, shared) == {"a/shared.txt": b"shared"}
    assert ids(get_thread(client, stays, shared["id"])) == [shared["id"], reply["id"]]

    # ── Phase 2: a syncing client hears of it ─────────────────────────
    since = max(old["updated_at"] for old in before.values())
    delta = list_messages(client, stays, box, updated_since=since)
    assert shared["id"] in ids(delta)
    delta = list_messages(client, stays, "archived", updated_since=since)
    assert ids(delta) == [archived["id"]]
    assert get_message(client, stays, unrelated["id"]) == unrelated_before

    # ── Phase 3: what only the deleted account held is gone ───────────
    assert private["id"] not in stored_message_ids(db)
    assert on_disk(user_message_storage_dir) == [
        shared["id"],
        f"{shared['id']}/a",
        f"{shared['id']}/a/shared.txt",
    ]

    # ── Phase 4: so is the mute, and no one can be answered ───────────
    assert list_mutes(client, stays) == [carol.email]
    for recipient in (gone.id, carol.id):
        r = post_message(client, stays, recipient, reply_to=shared["id"])
        assert (r.status_code, r.json()) == (404, {"detail": "recipient_unavailable"})

    # ── Phase 5: the second deletion purges the rest ──────────────────
    _delete_account(client, stays, route, superuser_token_headers)
    assert stored_message_ids(db) == {unrelated["id"]}  # Carol's copy
    assert on_disk(user_message_storage_dir) == []
    assert get_message(client, carol, unrelated["id"])["recipient"] is None


def test_survivor_purges_by_deleting(
    client: TestClient,
    db: Session,
    alice: Person,
    bob: Person,
    user_message_storage_dir: Path,
) -> None:
    message = send_message(client, alice, bob, files=[("a.txt", b"one")])
    _delete_account(client, alice, "me", {})
    patch_message(client, bob, message["id"], handled=True)
    delete_message(client, bob, message["id"])
    assert stored_message_ids(db) == set()
    assert on_disk(user_message_storage_dir) == []


def test_hourly_sweep(
    client: TestClient,
    db: Session,
    alice: Person,
    bob: Person,
    carol: Person,
    user_message_storage_dir: Path,
) -> None:
    root = user_message_storage_dir

    # ── Phase 1: folders no message owns go after an hour ─────────────
    message = send_message(client, alice, bob, files=[("a.txt", b"one")])
    old, young = root / str(uuid.uuid4()), root / str(uuid.uuid4())
    old_scratch, young_scratch = root / ".tmp" / "old", root / ".tmp" / "young"
    for folder in (old, young, old_scratch, young_scratch):
        folder.mkdir()
        (folder / "x.txt").write_bytes(b"x")
    for folder in (old, old_scratch, root / message["id"]):
        _age(folder, hours=1.1)
    for folder in (young, young_scratch):
        _age(folder, hours=0.9)

    run_hourly_cleanup(db)

    assert not old.exists() and not old_scratch.exists()
    assert (young / "x.txt").exists() and (young_scratch / "x.txt").exists()
    assert read_files(client, bob, message) == {"a.txt": b"one"}

    # ── Phase 2: an account deleted in psql: the others' copies stay ──
    private = send_message(client, carol, bob, files=[("p.txt", b"private")])
    delete_message(client, bob, private["id"])
    shared = send_message(client, carol, bob)
    delete_user_by_sql(db, carol)
    assert fetch_message(client, bob, private["id"]).status_code == NOT_FOUND[0]
    _age(root / private["id"], hours=1.1)

    for _ in range(2):  # safe to repeat
        run_hourly_cleanup(db)
        assert stored_message_ids(db) == {message["id"], shared["id"]}
        assert not (root / private["id"]).exists()
    assert get_message(client, bob, shared["id"])["sender"] is None
    assert read_files(client, bob, message) == {"a.txt": b"one"}


def test_sweep_forgets_old_sends_of_purged_messages(
    client: TestClient, db: Session, alice: Person, bob: Person
) -> None:
    """A retry is recognised for 30 days, and for as long as the message exists."""
    kept_payload, purged_payload = build_payload(bob), build_payload(bob)
    kept = post_payload(client, alice, kept_payload).json()
    purged = post_payload(client, alice, purged_payload).json()
    for person in (alice, bob):
        delete_message(client, person, purged["id"])

    age_sends(db, alice, "29 days")
    run_hourly_cleanup(db)
    r = post_payload(client, alice, purged_payload)
    assert (r.status_code, r.json()) == (409, {"detail": "client_ref_used"})

    age_sends(db, alice, "2 days")
    run_hourly_cleanup(db)
    r = post_payload(client, alice, kept_payload)
    assert (r.status_code, r.json()) == (200, kept)
    r = post_payload(client, alice, purged_payload)
    assert r.status_code == 201, r.text
    assert r.json()["id"] != purged["id"]


def test_sweep_keeps_a_send_while_the_sender_holds_the_message(
    client: TestClient, db: Session, alice: Person, bob: Person
) -> None:
    """What a retry answers depends on the sender's copy alone, never the recipient's."""
    held_payload, dropped_payload = build_payload(bob), build_payload(bob)
    held = post_payload(client, alice, held_payload).json()
    dropped = post_payload(client, alice, dropped_payload).json()
    delete_message(client, bob, held["id"])  # the recipient's copy, not alice's
    delete_message(client, alice, dropped["id"])  # bob still holds it

    age_sends(db, alice, "31 days")
    run_hourly_cleanup(db)

    r = post_payload(client, alice, held_payload)
    assert (r.status_code, r.json()) == (200, held)
    r = post_payload(client, alice, dropped_payload)
    assert r.status_code == 201, r.text
    assert r.json()["id"] != dropped["id"]


def test_mute_of_an_account_being_deleted_is_unknown_user(
    client: TestClient, db: Session, alice: Person, bob: Person
) -> None:
    with account_deleted_during(db, bob, "mute_lookup"):
        r = client.put(f"{API}/messages/mutes/{bob.id}", headers=alice.headers)
    assert (r.status_code, r.json()) == (404, {"detail": "User not found"})
    assert list_mutes(client, alice) == []
