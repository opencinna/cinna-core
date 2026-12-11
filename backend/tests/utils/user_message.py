"""Helpers for user messages (``/api/v1/messages``).

The helpers at the end import app internals or write SQL, for what no endpoint
can do: make time pass, crash, lose a race, run the hourly sweep. Rule 1 of
``backend/tests/README.md`` binds ``tests/api/`` files, so they live here.
"""
import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import text
from sqlmodel import Session

from app.core.config import settings
from tests.utils.user import create_random_user_with_headers

API = settings.API_V1_STR
MESSAGES = f"{API}/messages"
BOXES = ("inbox", "sent", "archived")
LONG_AGO = "2000-01-01T00:00:00Z"
NOT_FOUND = (404, {"detail": "Message not found"})

Files = list[tuple[str, bytes]]


@dataclass(frozen=True)
class Person:
    id: str
    email: str
    headers: dict[str, str]

    @property
    def public(self) -> dict[str, str]:
        """As shown in a message (signed up without a full name)."""
        return {"id": self.id, "name": self.email, "email": self.email}


def create_person(client: TestClient) -> Person:
    user, headers = create_random_user_with_headers(client)
    return Person(id=user["id"], email=user["email"], headers=headers)


# ── Calls ───────────────────────────────────────────────────────────


def build_payload(recipient: Person | str, **fields: Any) -> dict[str, Any]:
    """A valid payload; pass ``None`` to leave a field out."""
    payload = {
        "client_ref": uuid.uuid4().hex,
        "recipient_id": recipient.id if isinstance(recipient, Person) else recipient,
        "title": "Quarterly numbers",
        "summary": "Please check the totals",
        "body": "# Numbers\n\nAll of them.",
        **fields,
    }
    return {key: value for key, value in payload.items() if value is not None}


def post_payload(
    client: TestClient,
    sender: Person | None,
    payload: dict[str, Any] | str,
    files: Files | None = None,
) -> Response:
    """Send ``payload`` as it is; asserts nothing."""
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    # A part without a filename is a plain field; this keeps the body
    # multipart when there are no files.
    parts: list[Any] = [("payload", (None, raw))]
    parts += [
        ("files", (name, data, "application/octet-stream"))
        for name, data in files or []
    ]
    return client.post(
        f"{MESSAGES}/", headers=sender.headers if sender else None, files=parts
    )


def post_message(
    client: TestClient,
    sender: Person,
    recipient: Person | str,
    *,
    files: Files | None = None,
    **fields: Any,
) -> Response:
    """Send a valid message with ``fields`` changed; asserts nothing."""
    return post_payload(client, sender, build_payload(recipient, **fields), files)


def send_message(
    client: TestClient,
    sender: Person,
    recipient: Person | str,
    *,
    expect: int = 201,
    **kwargs: Any,
) -> dict[str, Any]:
    """:func:`post_message`, asserting the status; returns the JSON."""
    r = post_message(client, sender, recipient, **kwargs)
    assert r.status_code == expect, r.text
    return r.json()


def fetch_message(client: TestClient, person: Person, message_id: str) -> Response:
    return client.get(f"{MESSAGES}/{message_id}", headers=person.headers)


def get_message(client: TestClient, person: Person, message_id: str) -> dict[str, Any]:
    r = fetch_message(client, person, message_id)
    assert r.status_code == 200, r.text
    return r.json()


def list_messages(
    client: TestClient, person: Person, box: str = "inbox", **params: Any
) -> dict[str, Any]:
    r = client.get(
        f"{MESSAGES}/", headers=person.headers, params={"box": box, **params}
    )
    assert r.status_code == 200, r.text
    return r.json()


def ids(page: dict[str, Any]) -> list[str]:
    return [item["id"] for item in page["data"]]


def box_ids(client: TestClient, person: Person) -> dict[str, list[str]]:
    """Which messages are in each of the person's boxes, newest first."""
    return {box: ids(list_messages(client, person, box)) for box in BOXES}


def waiting_count(client: TestClient, person: Person) -> int:
    """Asserts it is the same for every box."""
    counts = {list_messages(client, person, box)["waiting_count"] for box in BOXES}
    assert len(counts) == 1, counts
    return counts.pop()


def patch_message(
    client: TestClient, person: Person, message_id: str, **changes: Any
) -> dict[str, Any]:
    r = client.patch(
        f"{MESSAGES}/{message_id}", headers=person.headers, json=changes
    )
    assert r.status_code == 200, r.text
    return r.json()


def delete_message(client: TestClient, person: Person, message_id: str) -> None:
    r = client.delete(f"{MESSAGES}/{message_id}", headers=person.headers)
    assert r.status_code == 200, r.text
    assert r.json() == {"message": "Message deleted"}


def get_thread(client: TestClient, person: Person, thread_id: str) -> dict[str, Any]:
    r = client.get(f"{MESSAGES}/threads/{thread_id}", headers=person.headers)
    assert r.status_code == 200, r.text
    return r.json()


def fetch_file(
    client: TestClient, person: Person, message_id: str, file_id: str
) -> Response:
    return client.get(
        f"{MESSAGES}/{message_id}/files/{file_id}", headers=person.headers
    )


def read_files(
    client: TestClient, person: Person, message: dict[str, Any]
) -> dict[str, bytes]:
    """Download every file of a message: name → bytes."""
    contents = {}
    for file in message["files"]:
        r = fetch_file(client, person, message["id"], file["id"])
        assert r.status_code == 200, r.text
        contents[file["name"]] = r.content
    return contents


def mute(client: TestClient, person: Person, other: Person) -> None:
    r = client.put(f"{MESSAGES}/mutes/{other.id}", headers=person.headers)
    assert r.status_code == 200, r.text


def unmute(client: TestClient, person: Person, other: Person) -> None:
    r = client.delete(f"{MESSAGES}/mutes/{other.id}", headers=person.headers)
    assert r.status_code == 200, r.text


def list_mutes(client: TestClient, person: Person) -> list[str]:
    """Emails of the people muted."""
    r = client.get(f"{MESSAGES}/mutes", headers=person.headers)
    assert r.status_code == 200, r.text
    page = r.json()
    assert page["count"] == len(page["data"])
    return [entry["user"]["email"] for entry in page["data"]]


def snapshot(client: TestClient, person: Person, message: dict[str, Any]) -> dict[str, bytes]:
    """Every byte the person can fetch about a message: URL → response body."""
    urls = [
        f"{MESSAGES}/{message['id']}",
        f"{MESSAGES}/threads/{message['thread_id']}",
        f"{MESSAGES}/mutes",
    ]
    urls += [f"{MESSAGES}/{message['id']}/files/{f['id']}" for f in message["files"]]
    for box in BOXES:
        urls.append(f"{MESSAGES}/?box={box}")
        urls.append(f"{MESSAGES}/?box={box}&updated_since={LONG_AGO}")
    return {
        url: str(r.status_code).encode() + b" " + r.content
        for url in urls
        for r in [client.get(url, headers=person.headers)]
    }


# ── On disk ─────────────────────────────────────────────────────────


def on_disk(root: Path) -> list[str]:
    """Everything under the storage root, scratch included, but ``.tmp`` itself."""
    return sorted(
        str(p.relative_to(root)) for p in root.rglob("*") if p != root / ".tmp"
    )


# ── Beyond the API (see the module docstring) ───────────────────────


def stored_message_ids(db: Session) -> set[str]:
    """Message rows in the database. No one can fetch a row nobody holds."""
    return {str(row[0]) for row in db.execute(text("SELECT id FROM user_message"))}


def age_sends(db: Session, sender: Person, interval: str) -> None:
    """Move the person's entries in the send ledger back in time."""
    db.execute(
        text(
            "UPDATE user_message_send SET created_at = created_at - "
            "CAST(:interval AS interval) WHERE sender_id = :sender"
        ),
        {"interval": interval, "sender": sender.id},
    )
    db.commit()


def delete_user_by_sql(db: Session, person: Person) -> None:
    """Delete an account the way an operator would in psql, past every route."""
    db.execute(text('DELETE FROM "user" WHERE id = :id'), {"id": person.id})
    db.commit()


def run_hourly_cleanup(db: Session) -> None:
    """The scheduler's own job, on the test's session; only messages are swept."""
    from app.services.files import file_cleanup_scheduler

    with (
        patch.object(file_cleanup_scheduler, "Session", lambda _: nullcontext(db)),
        patch.object(file_cleanup_scheduler, "GarbageCollectionService", MagicMock()),
    ):
        file_cleanup_scheduler.run_cleanup()


@contextmanager
def missed_sends(times: int) -> Iterator[MagicMock]:
    """The next ``times`` lookups of an earlier send find nothing.

    A send looks twice: before the lock and under it. Missing both leaves only
    the unique constraint.
    """
    from app.services.messages.user_message_send_service import UserMessageSendService

    real: Callable[..., Any] = UserMessageSendService._find_send
    missed = 0

    def find(*args: Any) -> Any:
        nonlocal missed
        if missed < times:
            missed += 1
            return None
        return real(*args)

    with patch.object(
        UserMessageSendService, "_find_send", MagicMock(side_effect=find)
    ) as mock:
        yield mock


@contextmanager
def account_deleted_during(db: Session, person: Person, what: str) -> Iterator[None]:
    """``person``'s account is deleted by SQL at a point a request cannot control.

    ``what``: ``"lock_wait"`` is a send waiting for its locks, ``"mute_lookup"``
    is a mute between looking the user up and inserting.
    """
    from app.services.messages import user_message_send_service
    from app.services.messages.user_message_locks import user_locks

    if what == "mute_lookup":
        real_get = db.get

        def get_then_delete(*args: Any, **kwargs: Any) -> Any:
            found = real_get(*args, **kwargs)
            if found is not None and str(found.id) == person.id:
                delete_user_by_sql(db, person)
            return found

        with patch.object(db, "get", get_then_delete):
            yield
        return

    @contextmanager
    def delete_then_lock(*args: Any) -> Iterator[Any]:
        delete_user_by_sql(db, person)
        with user_locks(*args) as now:
            yield now

    with patch.object(user_message_send_service, "user_locks", delete_then_lock):
        yield


@contextmanager
def failing_insert(secret: str) -> Iterator[None]:
    """Every send fails in the database with ``secret`` among the parameters."""
    from sqlalchemy.exc import IntegrityError

    from app.services.messages.user_message_service import UserMessageService

    error = IntegrityError(
        "INSERT INTO user_message (title) VALUES (%(title)s)",
        {"title": secret},
        Exception("foreign key violation"),
    )
    with patch.object(UserMessageService, "is_muted", side_effect=error):
        yield
