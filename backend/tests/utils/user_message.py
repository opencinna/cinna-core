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


# ═══ Step 2: drafts, open with agent, make a task ═══════════════════
#
# docs/plans/user_messages_step2_plan.md §3-§7. An agent's draft is made by a
# scripted agent turn (:func:`agent_turn`): the owner says something in a
# chat, and while that turn streams the stub calls ``POST /agent/messages/drafts``
# with the environment token, as env-core's ``messages_send`` does. The tool
# route needs the owner's live run lease, so it only answers 201 inside a turn.

DRAFTS = f"{MESSAGES}/drafts"
AGENT_DRAFTS = f"{API}/agent/messages/drafts"
CLI_ACCOUNT_DRAFTS = f"{API}/cli/account/messages/drafts"
AGENT_ENV_CONNECTOR = "app.services.sessions.message_service.agent_env_connector"
CINNA = "[Cinna] "
FINAL_NOTE = (
    "Nothing has been sent yet. You'll get a [Cinna] message when they send or "
    "decline it; don't call messages_send again for this message."
)
CLI_FINAL_NOTE = (
    "Nothing has been sent yet. They approve or decline it in Cinna (web, desktop "
    "or mobile) and you won't be told the outcome here; don't call messages_send "
    "again for this message."
)


def cli_agent_drafts(agent_id: str) -> str:
    return f"{API}/cli/agents/{agent_id}/messages/drafts"


def person_from_headers(client: TestClient, headers: dict[str, str]) -> Person:
    r = client.get(f"{API}/users/me", headers=headers)
    assert r.status_code == 200, r.text
    me = r.json()
    return Person(id=me["id"], email=me["email"], headers=headers)


def set_full_name(client: TestClient, person: Person, name: str) -> None:
    r = client.patch(f"{API}/users/me", headers=person.headers, json={"full_name": name})
    assert r.status_code == 200, r.text


# ── Agent side ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class AgentWorld:
    """A developer (``owner``) with one agent, its env token and a conversation."""

    owner: Person
    agent_id: str
    env_headers: dict[str, str]
    session_id: str


def agent_world(
    client: TestClient, db: Session, superuser_headers: dict[str, str]
) -> AgentWorld:
    from tests.utils.capabilities import capability_world

    world = capability_world(client, db, superuser_headers, mode="conversation")
    return AgentWorld(
        owner=person_from_headers(client, world.headers),
        agent_id=world.agent_id,
        env_headers=world.env_headers,
        session_id=world.session_id,
    )


def draft_call(session_id: str, to: str, **fields: Any) -> dict[str, Any]:
    """A scripted ``messages_send`` tool call; ``fields`` override the body."""
    body = {
        "session_id": session_id,
        "to": to,
        "title": "Q3 summary",
        "summary": "The numbers for Q3",
        "body": "# Q3\n\nRevenue is up.",
        **fields,
    }
    return {
        "type": "tool_call",
        "endpoint": AGENT_DRAFTS,
        "json": {k: v for k, v in body.items() if v is not None},
        "tool_name": "mcp__cinna__messages_send",
    }


def tool_answer(result: dict[str, Any]) -> tuple[int, Any]:
    """A scripted call's ``(status, JSON body)``; the stub keeps non-200 bodies as text."""
    body = result["body"]
    return result["status_code"], json.loads(body) if isinstance(body, str) else body


def agent_turn(
    client: TestClient,
    headers: dict[str, str],
    env_headers: dict[str, str],
    session_id: str,
    *calls: dict[str, Any],
    say: str = "Send Bob the Q3 summary",
    file_ids: list[str] | None = None,
) -> Any:
    """The owner says ``say`` (with ``file_ids`` attached); the turn makes ``calls``. Returns the stub."""
    from tests.stubs.agent_env_stub import ScriptedAgentEnvConnector
    from tests.utils.capabilities import drain_with_stub

    stub = ScriptedAgentEnvConnector(
        client=client,
        auth_headers=env_headers,
        steps=[
            {"type": "assistant", "content": "On it."},
            *calls,
            {"type": "assistant", "content": "Done."},
        ],
    )
    r = client.post(
        f"{API}/sessions/{session_id}/messages/stream",
        headers=headers,
        json={"content": say, "file_ids": file_ids or []},
    )
    assert r.status_code == 200, r.text
    drain_with_stub(stub)
    return stub


def create_agent_draft(
    client: TestClient, world: AgentWorld, to: str, **fields: Any
) -> dict[str, Any]:
    """One agent turn that prepares one draft; asserts 201, returns the tool result."""
    stub = agent_turn(
        client,
        world.owner.headers,
        world.env_headers,
        world.session_id,
        draft_call(world.session_id, to, **fields),
    )
    [result] = stub.tool_results
    status, body = tool_answer(result)
    assert status == 201, body
    return body


def drain_turns() -> Any:
    """Run what was scheduled, with a plain stub as the agent; returns the stub."""
    from tests.utils.capabilities import drain_with_stub

    return drain_with_stub()


def session_messages(client: TestClient, person: Person, session_id: str) -> list[dict]:
    from tests.utils.message import list_messages as list_session_messages

    return list_session_messages(client, person.headers, session_id)


def notices(client: TestClient, person: Person, session_id: str) -> list[dict]:
    """The chat's ``[Cinna]`` draft notices, oldest first."""
    return [
        m
        for m in session_messages(client, person, session_id)
        if ((m.get("message_metadata") or {}).get("system_notice") or {}).get("kind")
        == "message_draft"
    ]


# ── Draft calls ─────────────────────────────────────────────────────


def fetch_draft(client: TestClient, person: Person, draft_id: str) -> Response:
    return client.get(f"{DRAFTS}/{draft_id}", headers=person.headers)


def get_draft(client: TestClient, person: Person, draft_id: str) -> dict[str, Any]:
    r = fetch_draft(client, person, draft_id)
    assert r.status_code == 200, r.text
    return r.json()


def list_drafts(client: TestClient, person: Person, **params: Any) -> dict[str, Any]:
    r = client.get(f"{DRAFTS}", headers=person.headers, params=params)
    assert r.status_code == 200, r.text
    page = r.json()
    return page


def update_draft(
    client: TestClient, person: Person, draft_id: str, **changes: Any
) -> dict[str, Any]:
    r = client.patch(f"{DRAFTS}/{draft_id}", headers=person.headers, json=changes)
    assert r.status_code == 200, r.text
    return r.json()


def post_draft_send(
    client: TestClient, person: Person, draft_id: str, **body: Any
) -> Response:
    """Asserts nothing; a fresh ``client_ref`` unless given."""
    body.setdefault("client_ref", uuid.uuid4().hex)
    return client.post(f"{DRAFTS}/{draft_id}/send", headers=person.headers, json=body)


def send_draft(
    client: TestClient, person: Person, draft_id: str, *, expect: int = 201, **body: Any
) -> dict[str, Any]:
    r = post_draft_send(client, person, draft_id, **body)
    assert r.status_code == expect, r.text
    return r.json()


def post_draft_decline(client: TestClient, person: Person, draft_id: str) -> Response:
    return client.post(f"{DRAFTS}/{draft_id}/decline", headers=person.headers)


def decline_draft(client: TestClient, person: Person, draft_id: str) -> dict[str, Any]:
    r = post_draft_decline(client, person, draft_id)
    assert r.status_code == 200, r.text
    return r.json()


def drafts_pending_count(client: TestClient, person: Person) -> int:
    return list_messages(client, person)["drafts_pending_count"]


def post_cli_draft(
    client: TestClient,
    url: str,
    headers: dict[str, str] | None,
    payload: dict[str, Any] | str,
    files: Files | None = None,
) -> Response:
    """Multipart like ``POST /messages``: ``payload`` JSON and repeated ``files``."""
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    parts: list[Any] = [("payload", (None, raw))]
    parts += [
        ("files", (name, data, "application/octet-stream")) for name, data in files or []
    ]
    return client.post(url, headers=headers, files=parts)


def cli_draft_payload(to: str, **fields: Any) -> dict[str, Any]:
    return {
        "to": to,
        "title": "Build report",
        "summary": "Last night's build",
        "body": "All green.",
        **fields,
    }


# ── Open with agent, make a task ────────────────────────────────────


def post_open(
    client: TestClient,
    person: Person,
    message_id: str,
    agent_id: str,
    session_id: str | None = None,
) -> Response:
    body = {"agent_id": agent_id}
    if session_id is not None:
        body["session_id"] = session_id
    return client.post(f"{MESSAGES}/{message_id}/open", headers=person.headers, json=body)


def open_message(
    client: TestClient,
    person: Person,
    message_id: str,
    agent_id: str,
    session_id: str | None = None,
) -> dict[str, Any]:
    r = post_open(client, person, message_id, agent_id, session_id)
    assert r.status_code == 200, r.text
    return r.json()


def post_make_task(
    client: TestClient, person: Person, message_id: str, agent_id: str
) -> Response:
    return client.post(
        f"{MESSAGES}/{message_id}/task", headers=person.headers, json={"agent_id": agent_id}
    )


def make_task(
    client: TestClient, person: Person, message_id: str, agent_id: str
) -> dict[str, Any]:
    r = post_make_task(client, person, message_id, agent_id)
    assert r.status_code == 201, r.text
    return r.json()


def download_upload(client: TestClient, person: Person, file_id: str) -> Response:
    return client.get(f"{API}/files/{file_id}/download", headers=person.headers)


# ── Step 2 beyond the API (see the module docstring) ────────────────


@contextmanager
def agent_side_patches(db: Session, tmp_path_factory: Any) -> Iterator[None]:
    """What an agent turn needs on top of this domain's conftest.

    Sessions and background tasks of the agent services, a stub environment
    adapter, and session file uploads under a tmp dir. Nests inside ``patch_notifications``.
    """
    from tests.utils.fixtures import (
        BACKGROUND_TASK_TARGETS_FULL,
        CREATE_SESSION_TARGETS_AGENT,
        patched_background_tasks,
        patched_create_sessions,
        patched_external_services,
        patched_storage_dirs,
        setup_environment_adapter,
        teardown_environment_adapter,
    )

    setup_environment_adapter(tmp_path_factory)
    try:
        with (
            patched_create_sessions(db, CREATE_SESSION_TARGETS_AGENT),
            patched_background_tasks(BACKGROUND_TASK_TARGETS_FULL),
            patched_external_services(mock_ai_functions=True, mock_a2a_skills=True),
            patched_storage_dirs(tmp_path_factory),
            # Upload paths are stored as ``uploads/...`` relative to the parent.
            patch.object(
                settings,
                "UPLOAD_BASE_PATH",
                str(tmp_path_factory.mktemp("upload-root") / "uploads"),
            ),
        ):
            yield
    finally:
        teardown_environment_adapter()


def expire_due_drafts(db: Session) -> None:
    """The expiry job's database half; the scheduler (not run here) emits its events."""
    from app.services.messages.user_message_draft_service import UserMessageDraftService

    UserMessageDraftService.expire_due(db)


@contextmanager
def during_draft_send(action: Callable[[Session, uuid.UUID, uuid.UUID], None]) -> Iterator[None]:
    """Run ``action(db, owner_id, draft_id)`` once inside the next draft send.

    It runs after the send read the draft (and checked it pending) and before
    the send's transaction locks it again: the window two requests race in.
    """
    from app.services.messages.user_message_draft_service import UserMessageDraftService

    real = UserMessageDraftService._linked
    done = False

    def linked(db: Session, owner_id: uuid.UUID, draft_id: uuid.UUID, files: list) -> Any:
        nonlocal done
        if not done:
            done = True
            action(db, owner_id, draft_id)
        return real(db, owner_id, draft_id, files)

    with patch.object(UserMessageDraftService, "_linked", staticmethod(linked)):
        yield


def edit_draft_now(**changes: Any) -> Callable[[Session, uuid.UUID, uuid.UUID], None]:
    """A PATCH by the owner, through the service, for :func:`during_draft_send`."""
    from app.models.messages.user_message_draft import UserMessageDraftUpdate
    from app.services.messages.user_message_draft_service import UserMessageDraftService

    def action(db: Session, owner_id: uuid.UUID, draft_id: uuid.UUID) -> None:
        UserMessageDraftService.update(
            db, owner_id, draft_id, UserMessageDraftUpdate(**changes)
        )

    return action


def send_draft_now(client_ref: str) -> Callable[[Session, uuid.UUID, uuid.UUID], None]:
    """Another send of the same draft, through the service, for :func:`during_draft_send`."""
    from app.models.messages.user_message_draft import UserMessageDraftSend
    from app.models.users.user import User
    from app.services.messages.user_message_draft_service import UserMessageDraftService

    def action(db: Session, owner_id: uuid.UUID, draft_id: uuid.UUID) -> None:
        owner = db.get(User, owner_id)
        UserMessageDraftService.send(
            db, owner, draft_id, UserMessageDraftSend(client_ref=client_ref)
        )

    return action


def age_uploads(db: Session, file_ids: list[str], interval: str) -> None:
    """Move these session file uploads back in time."""
    db.execute(
        text(
            "UPDATE file_uploads SET uploaded_at = uploaded_at - CAST(:interval AS interval) "
            "WHERE id = ANY(CAST(:ids AS uuid[]))"
        ),
        {"interval": interval, "ids": file_ids},
    )
    db.commit()


def run_temp_file_cleanup(db: Session) -> int:
    """The hourly job's abandoned-temporary-files sweep, on the test's session."""
    from app.services.files.garbage_collection_service import GarbageCollectionService

    return GarbageCollectionService.cleanup_abandoned_temp_files(db)


DRAFT_EVENTS = ("user_message_draft_created", "user_message_draft_updated")


def heard_draft_events(person: Person) -> list[dict[str, Any]]:
    """Draft events emitted to the person's room so far: ``{type, meta}``."""
    from app.services.events import event_service

    return [
        {"type": e["data"]["type"], "meta": e["data"]["meta"]}
        for e in event_service.socketio_connector.emitted_events
        if e["room"] == f"user_{person.id}" and e["data"].get("type") in DRAFT_EVENTS
    ]
