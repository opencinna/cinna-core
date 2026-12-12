"""Each person's own copy: read, handled, archived, muted, deleted, and no leak."""
import uuid
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from tests.utils.user_message import (
    API,
    LONG_AGO,
    MESSAGES,
    NOT_FOUND,
    Person,
    box_ids,
    build_payload,
    delete_message,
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
    send_message,
    snapshot,
    unmute,
    waiting_count,
)


def test_read_handled_archived(client: TestClient, alice: Person, bob: Person) -> None:
    message = send_message(client, alice, bob)
    other = send_message(client, alice, bob)
    message_id = message["id"]
    assert waiting_count(client, bob) == 2

    # ── Phase 1: opening it does not mark it read; PATCH does ─────────
    assert get_message(client, bob, message_id)["read_at"] is None
    read = patch_message(client, bob, message_id, read=True)
    assert read["read_at"] == read["updated_at"] > message["updated_at"]
    assert read["handled_at"] is None
    assert waiting_count(client, bob) == 2

    # ── Phase 2: handled, keeping when it was read ────────────────────
    handled = patch_message(client, bob, message_id, handled=True)
    assert handled["read_at"] == read["read_at"]
    assert handled["handled_at"] == handled["updated_at"] > read["updated_at"]
    assert waiting_count(client, bob) == 1

    # ── Phase 3: changing nothing moves nothing ───────────────────────
    for same in (
        {},
        {"read": True},
        {"handled": True},
        {"archived": False},
        {"read": True, "handled": True, "archived": False},
    ):
        assert patch_message(client, bob, message_id, **same) == handled
    assert get_message(client, bob, message_id) == handled

    # ── Phase 4: archive and back ─────────────────────────────────────
    archived = patch_message(client, bob, message_id, archived=True)
    assert archived["archived"] is True
    assert archived["updated_at"] > handled["updated_at"]
    assert box_ids(client, bob) == {
        "inbox": [other["id"]],
        "sent": [],
        "archived": [message_id],
    }
    back = patch_message(client, bob, message_id, archived=False)
    assert back == {**handled, "updated_at": back["updated_at"]}
    assert box_ids(client, bob)["inbox"] == [other["id"], message_id]

    # ── Phase 5: handling an unread one also reads it; archived ones
    #             don't wait ─────────────────────────────────────────────
    patch_message(client, bob, other["id"], archived=True)
    assert waiting_count(client, bob) == 0
    patch_message(client, bob, other["id"], archived=False)
    assert waiting_count(client, bob) == 1
    both = patch_message(client, bob, other["id"], handled=True)
    assert both["read_at"] == both["handled_at"] == both["updated_at"]
    assert waiting_count(client, bob) == 0

    # ── Phase 6: neither can be taken back ────────────────────────────
    for undo in ({"read": False}, {"handled": False}, {"archived": "perhaps"}):
        r = client.patch(f"{MESSAGES}/{message_id}", headers=bob.headers, json=undo)
        assert r.status_code == 422, r.text

    # ── Phase 7: the sender archives, but has nothing to read ─────────
    for change in (
        {"read": True},
        {"handled": True},
        {"read": True, "archived": True},
    ):
        r = client.patch(f"{MESSAGES}/{message_id}", headers=alice.headers, json=change)
        assert (r.status_code, r.json()) == (400, {"detail": "recipient_only"})
    assert get_message(client, alice, message_id) == message
    assert patch_message(client, alice, message_id, archived=True)["archived"] is True
    assert box_ids(client, alice) == {
        "inbox": [],
        "sent": [other["id"]],
        "archived": [message_id],
    }
    patch_message(client, alice, message_id, archived=False)
    assert box_ids(client, alice)["sent"] == [other["id"], message_id]


def test_archived_holds_both_roles(client: TestClient, alice: Person, bob: Person) -> None:
    sent = send_message(client, alice, bob)["id"]
    received = send_message(client, bob, alice)["id"]
    for message_id in (sent, received):
        patch_message(client, alice, message_id, archived=True)
    assert box_ids(client, alice) == {
        "inbox": [],
        "sent": [],
        "archived": [received, sent],
    }
    r = client.get(f"{MESSAGES}/?box=trash", headers=alice.headers)
    assert r.status_code == 422


def test_nothing_one_side_does_shows_on_the_other(
    client: TestClient, alice: Person, bob: Person
) -> None:
    """No leak: everything the other person can fetch stays byte-identical."""
    payload = build_payload(bob)
    r = post_payload(client, alice, payload, [("a/b.txt", b"one")])
    message = r.json()
    message_id = message["id"]
    send_message(client, alice, bob, reply_to=message_id)

    # ── Phase 1: Alice mutes and archives; Bob sees nothing ───────────
    before = snapshot(client, bob, message)
    assert all(body.startswith(b"200 ") for body in before.values())
    mute(client, alice, bob)
    assert snapshot(client, bob, message) == before
    unmute(client, alice, bob)
    for archived in (True, False):
        patch_message(client, alice, message_id, archived=archived)
        assert snapshot(client, bob, message) == before

    # ── Phase 2: Bob does everything; Alice sees nothing ──────────────
    before = snapshot(client, alice, message)
    for change in (
        {"read": True},
        {"handled": True},
        {"archived": True},
        {"archived": False},
    ):
        patch_message(client, bob, message_id, **change)
        assert snapshot(client, alice, message) == before, change
    mute(client, bob, alice)
    assert snapshot(client, alice, message) == before
    unmute(client, bob, alice)
    delete_message(client, bob, message_id)
    assert snapshot(client, alice, message) == before

    # ── Phase 3: nor by acting on what Bob deleted ────────────────────
    r = post_payload(client, alice, payload, [("a/b.txt", b"one")])
    assert (r.status_code, r.json()) == (200, get_message(client, alice, message_id))
    reply = send_message(client, alice, bob, reply_to=message_id)
    assert (reply["reply_to"], reply["thread_id"]) == (message_id, message_id)

    # ── Phase 4: Alice deletes hers; Bob's other messages are as before
    later = get_message(client, bob, reply["id"])
    before = snapshot(client, bob, later)
    delete_message(client, alice, message_id)  # purged
    delete_message(client, alice, reply["id"])
    assert snapshot(client, bob, later) == before


def test_muted_sender_notices_nothing(
    client: TestClient, alice: Person, bob: Person
) -> None:
    """V8: a muted person's message arrives archived."""

    def send() -> tuple[str, dict[str, Any], set[str]]:
        r = post_message(client, alice, bob, files=[("a.txt", b"one")])
        assert r.status_code == 201, r.text
        body = r.json()
        message_id = body["id"]
        assert body.pop("thread_id") == body.pop("id")
        assert body.pop("created_at") == body.pop("updated_at")
        body["files"][0].pop("id")
        return message_id, body, set(r.headers)

    normal, normal_body, normal_headers = send()
    mute(client, bob, alice)
    muted, muted_body, muted_headers = send()

    # ── Phase 1: same response; it arrives archived, and doesn't wait ─
    assert (muted_body, muted_headers) == (normal_body, normal_headers)
    assert ids(list_messages(client, alice, "sent")) == [muted, normal]
    assert box_ids(client, bob) == {"inbox": [normal], "sent": [], "archived": [muted]}
    assert waiting_count(client, bob) == 1
    arrived = get_message(client, bob, muted)
    assert (arrived["archived"], arrived["read_at"], arrived["handled_at"]) == (
        True,
        None,
        None,
    )

    # ── Phase 2: muting is one-way ────────────────────────────────────
    to_alice = send_message(client, bob, alice)["id"]
    assert box_ids(client, alice)["inbox"] == [to_alice]

    # ── Phase 3: unmuting moves nothing, but the next one arrives ─────
    unmute(client, bob, alice)
    assert box_ids(client, bob)["archived"] == [muted]
    after, *_ = send()
    assert box_ids(client, bob)["inbox"] == [after, normal]
    assert waiting_count(client, bob) == 2


# ── Cursor ──────────────────────────────────────────────────────────


def _cursor(item: dict[str, Any]) -> dict[str, str]:
    return {"updated_since": item["updated_at"], "updated_since_id": item["id"]}


def test_cursor_delivers_changes_in_order(
    client: TestClient, alice: Person, bob: Person
) -> None:
    first, second, third = (send_message(client, alice, bob)["id"] for _ in range(3))

    # ── Phase 1: oldest change first, page by page ────────────────────
    page = list_messages(client, bob, updated_since=LONG_AGO, limit=2)
    assert (ids(page), page["count"]) == ([first, second], 3)
    page = list_messages(client, bob, limit=2, **_cursor(page["data"][-1]))
    assert (ids(page), page["count"]) == ([third], 1)
    newest = _cursor(page["data"][-1])
    assert list_messages(client, bob, **newest) == {
        "data": [],
        "count": 0,
        "waiting_count": 3,
        "drafts_pending_count": 0,
    }

    # ── Phase 2: a change comes back last; a no-op does not ───────────
    changed = patch_message(client, bob, first, read=True)
    page = list_messages(client, bob, **newest)
    assert [(i["id"], i["updated_at"]) for i in page["data"]] == [
        (first, changed["updated_at"])
    ]
    newest = _cursor(changed)
    patch_message(client, bob, first, read=True)
    patch_message(client, bob, second, archived=False)
    assert ids(list_messages(client, bob, **newest)) == []
    everything = list_messages(client, bob, updated_since=LONG_AGO)
    assert ids(everything) == [second, third, first]

    # ── Phase 3: archiving moves it to the other box's delta ──────────
    patch_message(client, bob, second, archived=True)
    assert ids(list_messages(client, bob, **newest)) == []
    assert ids(list_messages(client, bob, "archived", **newest)) == [second]
    patch_message(client, bob, second, archived=False)
    assert ids(list_messages(client, bob, **newest)) == [second]
    assert ids(list_messages(client, bob, "archived", **newest)) == []

    # ── Phase 4: a new message arrives in it ──────────────────────────
    fourth = send_message(client, alice, bob)["id"]
    assert ids(list_messages(client, bob, **newest)) == [second, fourth]

    # ── Phase 5: a deletion is not in it ──────────────────────────────
    delete_message(client, bob, second)
    assert ids(list_messages(client, bob, **newest)) == [fourth]


def test_cursor_breaks_ties_by_id(
    client: TestClient, alice: Person, bob: Person
) -> None:
    """Deleting an account changes all its messages at one moment."""
    sent = sorted(send_message(client, alice, bob)["id"] for _ in range(4))
    r = client.delete(f"{API}/users/me", headers=alice.headers)
    assert r.status_code == 200, r.text

    collected: list[dict[str, Any]] = []
    params: dict[str, str] = {"updated_since": LONG_AGO}
    for _ in sent:
        page = list_messages(client, bob, limit=1, **params)
        collected += page["data"]
        params = _cursor(collected[-1])
    assert len({item["updated_at"] for item in collected}) == 1
    assert [item["id"] for item in collected] == sent
    assert ids(list_messages(client, bob, **params)) == []
    # Without the id, a tie counts as already seen.
    del params["updated_since_id"]
    assert ids(list_messages(client, bob, **params)) == []


def test_list_parameters_refused(client: TestClient, alice: Person) -> None:
    refused: list[dict[str, Any]] = [
        {"updated_since_id": str(uuid.uuid4())},
        {"updated_since": LONG_AGO, "skip": 1},
        {"updated_since": LONG_AGO, "skip": 0},
        {"updated_since": "yesterday"},
        {"limit": 0},
        {"limit": 101},
        {"skip": -1},
        {"skip": 2**31},
    ]
    for params in refused:
        r = client.get(f"{MESSAGES}/", headers=alice.headers, params=params)
        assert r.status_code == 422, (params, r.text)


# ── Replies ─────────────────────────────────────────────────────────


def test_reply_thread(
    client: TestClient, alice: Person, bob: Person, carol: Person
) -> None:
    question = send_message(client, alice, bob)
    thread_id = question["id"]

    # ── Phase 1: refused replies change nothing ───────────────────────
    for sender, recipient in ((bob, carol), (alice, carol)):
        r = post_message(client, sender, recipient, reply_to=thread_id)
        assert (r.status_code, r.json()) == (
            400,
            {"detail": "reply_recipient_mismatch"},
        )
    for foreign in (thread_id, str(uuid.uuid4())):
        r = post_message(client, carol, alice, reply_to=foreign)
        assert (r.status_code, r.json()) == NOT_FOUND
    assert get_message(client, bob, thread_id)["handled_at"] is None

    # ── Phase 2: Bob's reply handles the question, on his side only ───
    asked = get_message(client, alice, thread_id)
    answer = send_message(client, bob, alice, reply_to=thread_id)
    assert (answer["reply_to"], answer["thread_id"]) == (thread_id, thread_id)
    answered = get_message(client, bob, thread_id)
    assert answered["handled_at"] == answered["read_at"] == answered["updated_at"]
    assert answered["updated_at"] > question["updated_at"]
    assert waiting_count(client, bob) == 0
    assert get_message(client, alice, thread_id) == asked
    assert waiting_count(client, alice) == 1

    # ── Phase 3: Alice follows up on her own message: her side has
    #             nothing to handle, and Bob's answer still waits ──────
    follow_up = send_message(client, alice, bob, reply_to=thread_id)
    assert get_message(client, alice, thread_id) == asked
    assert waiting_count(client, alice) == 1

    # ── Phase 4: a reply to a reply joins the thread; a second reply
    #             leaves what is already handled as it was ─────────────
    thanks = send_message(client, alice, bob, reply_to=answer["id"])
    assert (thanks["reply_to"], thanks["thread_id"]) == (answer["id"], thread_id)
    assert waiting_count(client, alice) == 0
    send_message(client, bob, alice)  # its own thread
    again = send_message(client, bob, alice, reply_to=thread_id)
    assert get_message(client, bob, thread_id) == answered

    # ── Phase 5: the thread, oldest first, each with their own side ───
    order = [m["id"] for m in (question, answer, follow_up, thanks, again)]
    for person in (alice, bob):
        thread = get_thread(client, person, thread_id)
        assert (ids(thread), thread["count"]) == (order, 5)
        assert thread["data"] == [get_message(client, person, i) for i in order]

    # ── Phase 6: the thread outlives its first message, purged ────────
    delete_message(client, alice, thread_id)
    assert ids(get_thread(client, alice, thread_id)) == order[1:]
    assert ids(get_thread(client, bob, thread_id)) == order
    delete_message(client, bob, thread_id)
    for person in (alice, bob):
        thread = get_thread(client, person, thread_id)
        assert ids(thread) == order[1:]
        assert thread["data"][0]["reply_to"] == thread_id

    # ── Phase 7: one cannot reply to what one no longer holds ─────────
    r = post_message(client, bob, alice, reply_to=thread_id)
    assert (r.status_code, r.json()) == NOT_FOUND
    # ── and a thread one holds nothing of is not found ────────────────
    for message_id in order[1:]:
        delete_message(client, bob, message_id)
    r = client.get(f"{MESSAGES}/threads/{thread_id}", headers=bob.headers)
    assert (r.status_code, r.json()) == NOT_FOUND
    assert ids(get_thread(client, alice, thread_id)) == order[1:]


def test_refused_reply_does_not_handle_the_original(
    client: TestClient,
    alice: Person,
    bob: Person,
    superuser_token_headers: dict[str, str],
) -> None:
    question = send_message(client, alice, bob)["id"]
    before = get_message(client, bob, question)
    r = post_message(
        client, bob, alice, reply_to=question, files=[(".env", b"x")]
    )
    assert r.status_code == 400
    r = client.patch(
        f"{API}/users/{alice.id}",
        headers=superuser_token_headers,
        json={"is_active": False},
    )
    assert r.status_code == 200, r.text
    r = post_message(client, bob, alice, reply_to=question)
    assert (r.status_code, r.json()) == (404, {"detail": "recipient_unavailable"})
    assert get_message(client, bob, question) == before


# ── Deleting ────────────────────────────────────────────────────────


def test_delete_hides_for_one_and_purges_for_both(
    client: TestClient,
    alice: Person,
    bob: Person,
    user_message_storage_dir: Path,
) -> None:
    kept = send_message(client, alice, bob, files=[("kept.txt", b"kept")])
    for first, second in ((alice, bob), (bob, alice)):
        message = send_message(client, alice, bob, files=[("a/b.txt", b"one")])
        message_id = message["id"]
        before = get_message(client, second, message_id)

        # ── Phase 1: gone for the one who deleted it ──────────────────
        delete_message(client, first, message_id)
        r = fetch_message(client, first, message_id)
        assert (r.status_code, r.json()) == NOT_FOUND
        file_url = f"{MESSAGES}/{message_id}/files/{message['files'][0]['id']}"
        r = client.get(file_url, headers=first.headers)
        assert (r.status_code, r.json()) == NOT_FOUND
        assert all(message_id not in box for box in box_ids(client, first).values())
        r = client.delete(f"{MESSAGES}/{message_id}", headers=first.headers)
        assert (r.status_code, r.json()) == NOT_FOUND

        # ── Phase 2: intact for the other, files too ──────────────────
        assert get_message(client, second, message_id) == before
        assert read_files(client, second, before) == {"a/b.txt": b"one"}

        # ── Phase 3: deleted by both, nothing is left on disk ─────────
        delete_message(client, second, message_id)
        r = fetch_message(client, second, message_id)
        assert (r.status_code, r.json()) == NOT_FOUND
        assert on_disk(user_message_storage_dir) == [
            kept["id"],
            f"{kept['id']}/kept.txt",
        ]
    assert read_files(client, bob, kept) == {"kept.txt": b"kept"}


def test_file_missing_on_disk_is_not_found(
    client: TestClient, alice: Person, bob: Person, user_message_storage_dir: Path
) -> None:
    """Also when something put a symlink in its place."""
    message = send_message(client, alice, bob, files=[("a.txt", b"one")])
    url = f"{MESSAGES}/{message['id']}/files/{message['files'][0]['id']}"
    path = user_message_storage_dir / message["id"] / "a.txt"
    secret = user_message_storage_dir / "secret.txt"
    secret.write_bytes(b"secret")
    path.unlink()
    for _ in range(2):
        r = client.get(url, headers=bob.headers)
        assert (r.status_code, r.json()) == (404, {"detail": "File not found"})
        if not path.is_symlink():
            path.symlink_to(secret)
    assert get_message(client, bob, message["id"])["files"] == message["files"]


def test_mutes_listing(
    client: TestClient, alice: Person, bob: Person, carol: Person
) -> None:
    assert list_mutes(client, alice) == []
    for other in (bob, carol, bob):  # muting twice is fine
        mute(client, alice, other)
    assert list_mutes(client, alice) == [carol.email, bob.email]
    r = client.get(f"{MESSAGES}/mutes", headers=alice.headers)
    assert [entry["user"] for entry in r.json()["data"]] == [carol.public, bob.public]

    for _ in range(2):  # so is unmuting
        unmute(client, alice, carol)
    assert list_mutes(client, alice) == [bob.email]

    r = client.put(f"{MESSAGES}/mutes/{alice.id}", headers=alice.headers)
    assert (r.status_code, r.json()) == (400, {"detail": "You cannot mute yourself"})
    r = client.put(f"{MESSAGES}/mutes/{uuid.uuid4()}", headers=alice.headers)
    assert (r.status_code, r.json()) == (404, {"detail": "User not found"})
