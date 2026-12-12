"""Drafts an agent prepares and its owner approves (step 2, T1 and W8).

docs/plans/user_messages_step2_plan.md §3, §4.3-§4.5, §7. The agent's
``messages_send`` runs inside a scripted turn (``agent_turn``): only the
owner's live run may draft, so the tool route is called while the turn
streams. Nothing reaches the recipient before ``POST /messages/drafts/{id}/send``.

Scenarios:
  1. W1 send: a draft with workspace files; nothing in the recipient's inbox;
     tool text; owner-only reads (J2); events carry ids only; send delivers
     the files, posts the ``[Cinna]`` notice and starts a turn; the draft
     folder is gone; replay 200; later writes 409 ``draft_not_pending``.
  2. W1 edit and decline: an edited send says so; decline posts its notice and
     starts a turn, declining again is a no-op, nothing is sent.
  3. Ambiguous, unknown, by-name and self recipients.
  4. Send-service refusals pass through (409 ``client_ref_conflict``, 429) and
     leave the draft pending.
  5. Two sends racing (one wins, the other 409 ``draft_not_pending``) and an
     edit landing during a send (409 ``draft_changed``).
  6. Workspace files: ``app-data/storage/`` allowed; secrets, other
     ``app-data/``, folders and missing paths refused; the 50-draft cap.
  7. W9 expiry: lazily on a write and by the job; every later write 409
     ``draft_expired``; one notice each and no turn.
  8. W8: step-1 payloads keep their fields and only gain the new ones.
"""
import io
import uuid
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.utils.artifacts import clear_workspace_items, stage_workspace_item
from tests.utils.fixtures import patch_asyncio_to_thread, setup_default_credentials
from tests.utils.message import get_messages_by_role
from tests.utils.run_gate import reset_leases
from tests.utils.user_message import (
    AGENT_DRAFTS,
    CINNA,
    DRAFTS,
    FINAL_NOTE,
    MESSAGES,
    AgentWorld,
    Person,
    agent_side_patches,
    agent_turn,
    agent_world,
    create_agent_draft,
    create_person,
    decline_draft,
    draft_call,
    drafts_pending_count,
    drain_turns,
    during_draft_send,
    edit_draft_now,
    expire_due_drafts,
    fetch_draft,
    get_draft,
    get_message,
    heard_draft_events,
    ids,
    list_drafts,
    list_messages,
    notices,
    on_disk,
    patch_message,
    post_draft_decline,
    post_draft_send,
    read_files,
    send_draft,
    send_draft_now,
    send_message,
    set_full_name,
    tool_answer,
    update_draft,
)

# Importable autouse fixtures: agent creation needs them.
patch_asyncio_to_thread = patch_asyncio_to_thread
setup_default_credentials = setup_default_credentials

DRAFT_KEYS = {
    "id", "status", "source", "agent", "session_id", "source_label", "to", "recipient",
    "recipient_state", "reply_to", "title", "call_title", "summary", "files", "edited", "message_id",
    "agent_message_id", "created_at", "updated_at", "expires_at", "decided_at",
}
NOT_PENDING = (409, {"detail": "draft_not_pending"})
EXPIRED = (409, {"detail": "draft_expired"})
DRAFT_NOT_FOUND = (404, {"detail": "Draft not found"})


@pytest.fixture(autouse=True)
def agent_side(
    patch_notifications,  # noqa: ARG001 -- nests inside the conftest patches
    db: Session,
    tmp_path_factory,
) -> Iterator[None]:
    """Agent turns on top of the domain conftest; run leases are process-global."""
    reset_leases()
    with agent_side_patches(db, tmp_path_factory):
        yield
    reset_leases()


@pytest.fixture
def workspace() -> Iterator[Callable[..., None]]:
    """Serve files from the agent's workspace; cleared afterwards."""
    staged: list[str] = []

    def stage(path: str, content: bytes, **kwargs) -> None:
        staged.append(path)
        stage_workspace_item(path, content, **kwargs)

    yield stage
    clear_workspace_items(*staged)


@pytest.fixture
def world(client: TestClient, db: Session, superuser_token_headers: dict[str, str]) -> AgentWorld:
    return agent_world(client, db, superuser_token_headers)


def _turn(client: TestClient, world: AgentWorld, *calls: dict) -> list[tuple[int, object]]:
    stub = agent_turn(client, world.owner.headers, world.env_headers, world.session_id, *calls)
    return [tool_answer(result) for result in stub.tool_results]


def _sent_text(title: str, who: str, edited: bool = False) -> str:
    text = f'{CINNA}The user sent your message "{title}" to {who}.'
    return text + (" They edited it before sending." if edited else "")


def _zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _resolved_text(who: str) -> str:
    return f"Prepared a message to {who} for the user to approve. {FINAL_NOTE}"


# ── 1. W1: send ─────────────────────────────────────────────────────


def test_agent_draft_is_sent_only_by_its_owner_with_its_files(
    client: TestClient,
    world: AgentWorld,
    bob: Person,
    carol: Person,
    workspace: Callable[..., None],
    user_message_storage_dir: Path,
) -> None:
    """
    1. The agent drafts to Bob with two workspace files: tool result, toolset flag.
    2. Nothing reaches Bob; the owner sees the draft, its files, the badge.
    3. Nobody else can read or act on it (J2); events carry ids only.
    4. Send: Bob gets the message and files; the owner's copy links the chat.
    5. The notice is posted, a turn starts, the draft folder is gone.
    6. Same ``client_ref`` again: 200, same message; other writes 409.
    """
    owner = world.owner
    csv, stored = b"region,total\nEU,12\n", b"id\n1\n"
    workspace("reports/q3.csv", csv)
    workspace("app-data/storage/out.csv", stored)

    # ── Phase 1: the agent drafts ─────────────────────────────────────
    stub = agent_turn(
        client, owner.headers, world.env_headers, world.session_id,
        draft_call(
            world.session_id, bob.email,
            files=["reports/q3.csv", "/app/workspace/app-data/storage/out.csv"],
        ),
    )
    [(status, tool)] = [tool_answer(r) for r in stub.tool_results]
    assert status == 201, tool
    assert tool == {
        "status": "pending",
        "draft_id": tool["draft_id"],
        "message": _resolved_text(bob.email),
    }
    context = stub.stream_calls[0]["payload"]["session_state"]["session_context"]
    assert context["messages_send"] is True
    assert "opened_message_id" not in context
    draft_id = tool["draft_id"]
    [agent_message] = get_messages_by_role(client, owner.headers, world.session_id, "agent")

    # ── Phase 2: nothing sent; the owner sees the draft ───────────────
    assert list_messages(client, bob)["count"] == 0
    assert list_messages(client, owner, "sent")["count"] == 0
    draft = get_draft(client, owner, draft_id)
    assert set(draft) == DRAFT_KEYS | {"body", "candidates"}
    files = draft.pop("files")
    assert draft == {
        **draft,
        "status": "pending",
        "source": "agent",
        "session_id": world.session_id,
        "source_label": draft["agent"]["name"],
        "to": bob.email,
        "recipient": bob.public,
        "recipient_state": "resolved",
        "reply_to": None,
        "title": "Q3 summary",
        "summary": "The numbers for Q3",
        "body": "# Q3\n\nRevenue is up.",
        "edited": False,
        "message_id": None,
        "agent_message_id": agent_message["id"],
        "decided_at": None,
    }
    assert draft["agent"]["id"] == world.agent_id
    assert [(f["name"], f["size"]) for f in files] == [
        ("app-data/storage/out.csv", len(stored)),
        ("reports/q3.csv", len(csv)),
    ]
    r = client.get(f"{DRAFTS}/{draft_id}/files/{files[1]['id']}", headers=owner.headers)
    assert r.status_code == 200 and r.content == csv
    assert r.headers["content-disposition"].startswith("attachment")
    assert drafts_pending_count(client, owner) == 1
    assert ids(list_drafts(client, owner)) == [draft_id]
    assert ids(list_drafts(client, owner, session_id=world.session_id)) == [draft_id]
    assert ids(list_drafts(client, owner, agent_message_id=agent_message["id"])) == [draft_id]
    assert ids(list_drafts(client, owner, session_id=str(uuid.uuid4()))) == []
    assert any(p.startswith(f".drafts/{draft_id}") for p in on_disk(user_message_storage_dir))

    # ── Phase 3: J2 and events ────────────────────────────────────────
    for other in (bob, carol):
        assert list_drafts(client, other, status="all") == {"data": [], "count": 0}
        assert drafts_pending_count(client, other) == 0
        r = fetch_draft(client, other, draft_id)
        assert (r.status_code, r.json()) == DRAFT_NOT_FOUND
        r = client.patch(f"{DRAFTS}/{draft_id}", headers=other.headers, json={"title": "x"})
        assert (r.status_code, r.json()) == DRAFT_NOT_FOUND
        r = post_draft_send(client, other, draft_id)
        assert (r.status_code, r.json()) == DRAFT_NOT_FOUND
        r = post_draft_decline(client, other, draft_id)
        assert (r.status_code, r.json()) == DRAFT_NOT_FOUND
        r = client.get(f"{DRAFTS}/{draft_id}/files/{files[0]['id']}", headers=other.headers)
        assert r.status_code == 404
    created_meta = {"draft_id": draft_id, "session_id": world.session_id, "status": "pending"}
    assert heard_draft_events(owner) == [
        {"type": "user_message_draft_created", "meta": created_meta}
    ]
    assert heard_draft_events(bob) == []

    # ── Phase 4: send ─────────────────────────────────────────────────
    ref = uuid.uuid4().hex
    sent = send_draft(client, owner, draft_id, client_ref=ref)
    message = sent["message"]
    assert sent["draft"]["status"] == "sent"
    assert sent["draft"]["message_id"] == message["id"]
    assert sent["draft"]["decided_at"] is not None
    assert sent["draft"]["candidates"] == []
    assert message["recipient"] == bob.public
    assert message["title"] == "Q3 summary"
    assert message["origin_session_id"] == world.session_id
    assert message["reply_to_origin_session_id"] is None
    received = get_message(client, bob, message["id"])
    assert received["origin_session_id"] is None
    assert received["reply_to_origin_session_id"] is None
    assert read_files(client, bob, received) == {
        "app-data/storage/out.csv": stored,
        "reports/q3.csv": csv,
    }
    assert ids(list_messages(client, bob)) == [message["id"]]
    assert list_messages(client, owner, "sent")["data"][0]["origin_session_id"] == world.session_id

    # ── Phase 5: notice, turn, folder ─────────────────────────────────
    [notice] = notices(client, owner, world.session_id)
    assert notice["role"] == "user"
    assert notice["content"] == _sent_text("Q3 summary", bob.email)
    assert notice["message_metadata"]["system_notice"] == {
        "kind": "message_draft",
        "draft_id": draft_id,
        "state": "sent",
        "title": "Q3 summary",
        "message_id": message["id"],
    }
    assert len(drain_turns().stream_calls) == 1, "the notice reached the agent in a turn"
    assert not any(p.startswith(f".drafts/{draft_id}") for p in on_disk(user_message_storage_dir)), (
        on_disk(user_message_storage_dir)
    )
    assert heard_draft_events(owner)[1:] == [
        {"type": "user_message_draft_updated", "meta": {**created_meta, "status": "sent"}}
    ]
    assert heard_draft_events(bob) == []
    assert drafts_pending_count(client, owner) == 0
    assert list_drafts(client, owner)["count"] == 0
    assert ids(list_drafts(client, owner, status="all")) == [draft_id]

    # ── Phase 6: replay and later writes ──────────────────────────────
    r = post_draft_send(client, owner, draft_id, client_ref=ref)
    assert r.status_code == 200, r.text
    assert r.json()["message"]["id"] == message["id"]
    assert (r.status_code, r.json()) == (
        200, {"draft": get_draft(client, owner, draft_id), "message": r.json()["message"]}
    )
    r = post_draft_send(client, owner, draft_id)
    assert (r.status_code, r.json()) == NOT_PENDING
    r = client.patch(f"{DRAFTS}/{draft_id}", headers=owner.headers, json={"title": "Late"})
    assert (r.status_code, r.json()) == NOT_PENDING
    r = post_draft_decline(client, owner, draft_id)
    assert (r.status_code, r.json()) == NOT_PENDING
    assert ids(list_messages(client, bob)) == [message["id"]]
    assert len(notices(client, owner, world.session_id)) == 1


# ── 2. W1: edit and decline ─────────────────────────────────────────


def test_edited_send_says_so_and_decline_sends_nothing(
    client: TestClient, world: AgentWorld, bob: Person
) -> None:
    """
    1. Two drafts in one turn.
    2. The owner edits the first (``edited``) and sends it: Bob gets the
       edited text; the notice says it was edited; a turn starts.
    3. The owner declines the second: its notice, a turn, no message.
       Declining again answers 200 unchanged; send and PATCH 409.
    """
    owner = world.owner
    answers = _turn(
        client, world,
        draft_call(world.session_id, bob.email, title="First"),
        draft_call(world.session_id, bob.email, title="Second"),
    )
    assert [status for status, _ in answers] == [201, 201]
    first, second = (body["draft_id"] for _, body in answers)
    assert drafts_pending_count(client, owner) == 2
    assert ids(list_drafts(client, owner)) == [second, first]

    # ── Phase 2: edit, then send ──────────────────────────────────────
    edited = update_draft(
        client, owner, first, title="First, edited", summary="New summary", body="New body"
    )
    assert (edited["edited"], edited["status"], edited["title"]) == (
        True, "pending", "First, edited"
    )
    unchanged = update_draft(client, owner, second, title="Second")
    assert unchanged["edited"] is False
    sent = send_draft(client, owner, first)
    assert sent["draft"]["edited"] is True
    message = get_message(client, bob, sent["message"]["id"])
    assert (message["title"], message["summary"], message["body"]) == (
        "First, edited", "New summary", "New body"
    )
    [notice] = notices(client, owner, world.session_id)
    assert notice["content"] == _sent_text("First, edited", bob.email, edited=True)
    assert len(drain_turns().stream_calls) == 1

    # ── Phase 3: decline ──────────────────────────────────────────────
    declined = decline_draft(client, owner, second)
    assert (declined["status"], declined["message_id"]) == ("declined", None)
    assert declined["decided_at"] is not None
    notice = notices(client, owner, world.session_id)[-1]
    assert notice["content"] == (
        f'{CINNA}The user declined your message "Second"; it was not sent. '
        "Don't send it again unless they ask."
    )
    assert notice["message_metadata"]["system_notice"] == {
        "kind": "message_draft", "draft_id": second, "state": "declined",
        "title": "Second", "message_id": None,
    }
    assert len(drain_turns().stream_calls) == 1
    assert decline_draft(client, owner, second) == get_draft(client, owner, second)
    assert drain_turns().stream_calls == []
    r = post_draft_send(client, owner, second)
    assert (r.status_code, r.json()) == NOT_PENDING
    r = client.patch(f"{DRAFTS}/{second}", headers=owner.headers, json={"title": "x"})
    assert (r.status_code, r.json()) == NOT_PENDING
    assert ids(list_messages(client, bob)) == [message["id"]]
    assert len(notices(client, owner, world.session_id)) == 2
    assert drafts_pending_count(client, owner) == 0


# ── 3. Recipients ───────────────────────────────────────────────────


def test_ambiguous_unknown_and_named_recipients(
    client: TestClient, world: AgentWorld, bob: Person
) -> None:
    """
    1. ``to`` matching two people → ambiguous; nobody → unknown; an exact
       full name → resolved; the owner's own address → 400 ``recipient_self``.
    2. Send without a recipient → 422 ``recipient_required``, still pending.
    3. Choosing one (PATCH or on send) is not an edit; the notice names them.
    """
    owner = world.owner
    tag = uuid.uuid4().hex[:8]
    smith, jones = create_person(client), create_person(client)
    set_full_name(client, smith, f"Anna{tag} Smith")
    set_full_name(client, jones, f"Anna{tag} Jones")

    answers = _turn(
        client, world,
        draft_call(world.session_id, f"Anna{tag}", title="Ambiguous"),
        draft_call(world.session_id, f"nobody-{tag}", title="Unknown"),
        draft_call(world.session_id, f"anna{tag} smith", title="By name"),
        draft_call(world.session_id, owner.email.upper(), title="Self"),
    )
    (s1, ambiguous), (s2, unknown), (s3, named), (s4, myself) = answers
    assert (s1, s2, s3) == (201, 201, 201)
    assert ambiguous["message"] == (
        f'Prepared a message for the user to approve; several people match "Anna{tag}", '
        f"so they will choose the recipient. {FINAL_NOTE}"
    )
    assert unknown["message"] == (
        f'Prepared a message for the user to approve; nobody matches "nobody-{tag}", '
        f"so they will choose the recipient. {FINAL_NOTE}"
    )
    smith_who = f"Anna{tag} Smith ({smith.email})"
    assert named["message"] == _resolved_text(smith_who)
    assert (s4, myself) == (400, {"detail": "recipient_self"})
    assert drafts_pending_count(client, owner) == 3

    # ── Phase 1: what the owner sees ──────────────────────────────────
    draft = get_draft(client, owner, ambiguous["draft_id"])
    assert (draft["recipient"], draft["recipient_state"]) == (None, "ambiguous")
    assert sorted(c["id"] for c in draft["candidates"]) == sorted([smith.id, jones.id])
    draft = get_draft(client, owner, unknown["draft_id"])
    assert (draft["recipient"], draft["recipient_state"], draft["candidates"]) == (
        None, "unknown", []
    )
    draft = get_draft(client, owner, named["draft_id"])
    assert draft["recipient"]["id"] == smith.id
    assert draft["recipient_state"] == "resolved"

    # ── Phase 2: no recipient, no send ────────────────────────────────
    for pending in (ambiguous, unknown):
        r = post_draft_send(client, owner, pending["draft_id"])
        assert (r.status_code, r.json()) == (422, {"detail": "recipient_required"})
        assert get_draft(client, owner, pending["draft_id"])["status"] == "pending"
    assert list_messages(client, owner, "sent")["count"] == 0

    # ── Phase 3: choosing is not an edit ──────────────────────────────
    chosen = update_draft(client, owner, unknown["draft_id"], recipient_id=bob.id)
    assert (chosen["recipient"], chosen["recipient_state"], chosen["edited"]) == (
        bob.public, "resolved", False
    )
    r = client.patch(
        f"{DRAFTS}/{unknown['draft_id']}", headers=owner.headers,
        json={"recipient_id": owner.id},
    )
    assert (r.status_code, r.json()) == (400, {"detail": "recipient_self"})
    r = client.patch(
        f"{DRAFTS}/{unknown['draft_id']}", headers=owner.headers,
        json={"recipient_id": str(uuid.uuid4())},
    )
    assert (r.status_code, r.json()) == (404, {"detail": "recipient_unavailable"})
    sent = send_draft(client, owner, ambiguous["draft_id"], recipient_id=jones.id)
    assert sent["draft"]["edited"] is False
    assert sent["message"]["recipient"]["id"] == jones.id
    send_draft(client, owner, unknown["draft_id"])
    assert [n["content"] for n in notices(client, owner, world.session_id)] == [
        _sent_text("Ambiguous", f"Anna{tag} Jones ({jones.email})"),
        _sent_text("Unknown", bob.email),
    ]
    assert list_messages(client, jones)["count"] == 1
    assert list_messages(client, bob)["count"] == 1
    assert list_messages(client, smith)["count"] == 0


# ── 4. Send limits pass through ─────────────────────────────────────


def test_send_service_refusals_leave_the_draft_pending(
    client: TestClient, world: AgentWorld, bob: Person
) -> None:
    """
    1. A ``client_ref`` the owner already used for another message → 409
       ``client_ref_conflict``.
    2. At the hourly limit → 429 with ``Retry-After``.
    3. The draft is still pending after both, and sends once the limit allows.
    """
    owner = world.owner
    draft_id = create_agent_draft(client, world, bob.email)["draft_id"]
    ref = uuid.uuid4().hex
    direct = send_message(client, owner, bob, client_ref=ref, title="Direct")

    r = post_draft_send(client, owner, draft_id, client_ref=ref)
    assert (r.status_code, r.json()) == (409, {"detail": "client_ref_conflict"})
    with patch.object(settings, "USER_MESSAGE_SENDS_PER_HOUR", 1):
        r = post_draft_send(client, owner, draft_id)
        assert (r.status_code, r.json()) == (429, {"detail": "rate_limited"})
        assert 3500 < int(r.headers["retry-after"]) <= 3600

    draft = get_draft(client, owner, draft_id)
    assert (draft["status"], draft["message_id"]) == ("pending", None)
    assert notices(client, owner, world.session_id) == []
    assert ids(list_messages(client, bob)) == [direct["id"]]
    sent = send_draft(client, owner, draft_id)
    assert ids(list_messages(client, bob)) == [sent["message"]["id"], direct["id"]]


# ── 5. Races ────────────────────────────────────────────────────────


def test_racing_sends_and_an_edit_during_a_send(
    client: TestClient, world: AgentWorld, bob: Person
) -> None:
    """
    1. A second send (another ``client_ref``) commits while the first is in
       flight: the first answers 409 ``draft_not_pending``; Bob has one message;
       the winner's ref replays.
    2. An edit commits while a send is in flight: 409 ``draft_changed``, nothing
       sent, the draft keeps the edit; a new send delivers the edited text.
    """
    owner = world.owner
    answers = _turn(
        client, world,
        draft_call(world.session_id, bob.email, title="Race"),
        draft_call(world.session_id, bob.email, title="Edit"),
    )
    race, edit = (body["draft_id"] for _, body in answers)

    # ── Phase 1: two sends ────────────────────────────────────────────
    winner_ref = uuid.uuid4().hex
    with during_draft_send(send_draft_now(winner_ref)):
        r = post_draft_send(client, owner, race)
    assert (r.status_code, r.json()) == NOT_PENDING
    draft = get_draft(client, owner, race)
    assert draft["status"] == "sent"
    assert ids(list_messages(client, bob)) == [draft["message_id"]]
    replay = send_draft(client, owner, race, expect=200, client_ref=winner_ref)
    assert replay["message"]["id"] == draft["message_id"]

    # ── Phase 2: an edit during a send ────────────────────────────────
    with during_draft_send(edit_draft_now(title="Edited meanwhile")):
        r = post_draft_send(client, owner, edit)
    assert (r.status_code, r.json()) == (409, {"detail": "draft_changed"})
    draft = get_draft(client, owner, edit)
    assert (draft["status"], draft["title"], draft["edited"]) == (
        "pending", "Edited meanwhile", True
    )
    assert len(list_messages(client, bob)["data"]) == 1
    sent = send_draft(client, owner, edit)
    assert sent["message"]["title"] == "Edited meanwhile"
    assert len(list_messages(client, bob)["data"]) == 2


# ── 6. Workspace files ──────────────────────────────────────────────


def test_workspace_files_follow_the_send_rules(
    client: TestClient, world: AgentWorld, bob: Person, workspace: Callable[..., None]
) -> None:
    """
    1. ``app-data/storage/`` is allowed; ``.env``, credentials, other
       ``app-data/``, a folder and a missing path are refused, each draft-less.
    2. A ``reply_to`` in a chat that opened nothing → 400 ``reply_to_not_opened``.
    3. At the pending-draft cap → 429 ``too_many_drafts``.
    """
    owner = world.owner
    workspace("app-data/storage/ok.csv", b"ok")
    workspace(".env", b"SECRET=1")
    workspace("app-data/db.sqlite", b"db")
    workspace("reports/site", _zip({"index.html": b"<p>"}), folder=True)

    def call(*files: str) -> dict:
        return draft_call(world.session_id, bob.email, files=list(files))

    answers = _turn(
        client, world,
        call("app-data/storage/ok.csv"),
        call(".env"),
        call("credentials/credentials.json"),
        call("app-data/db.sqlite"),
        call("reports/site"),
        call("reports/missing.csv"),
        call("../outside.txt"),
        draft_call(world.session_id, bob.email, reply_to=str(uuid.uuid4())),
    )
    statuses = [status for status, _ in answers]
    assert statuses == [201, 400, 400, 400, 400, 404, 400, 400], answers
    details = [body["detail"] for _, body in answers[1:]]
    assert details[0].startswith("These files cannot be uploaded"), details
    assert details[1].startswith("These files cannot be uploaded"), details
    assert details[2].startswith("These files cannot be uploaded"), details
    assert details[3] == "Folders can't be attached: reports/site"
    assert details[4] == "reports/missing.csv was not found in the workspace"
    assert details[5].startswith("Invalid workspace path"), details
    assert details[6] == "reply_to_not_opened"
    [draft] = list_drafts(client, owner)["data"]
    assert [f["name"] for f in draft["files"]] == ["app-data/storage/ok.csv"]

    with patch.object(settings, "USER_MESSAGE_MAX_PENDING_DRAFTS", 1):
        [(status, body)] = _turn(client, world, call())
    assert (status, body) == (429, {"detail": "too_many_drafts"})
    assert drafts_pending_count(client, owner) == 1


# ── 7. W9: expiry ───────────────────────────────────────────────────


def test_expired_drafts_refuse_every_write_with_one_notice_and_no_turn(
    client: TestClient, db: Session, world: AgentWorld, bob: Person
) -> None:
    """
    1. With a TTL of 0 the agent drafts twice: both read as expired at once,
       neither is pending nor counted.
    2. A send expires the first on the way: 409 ``draft_expired``, its notice,
       no turn.
    3. The job expires the second (database only, no event): its notice, no turn.
    4. Every later write to either: 409 ``draft_expired``; no second notice.
    """
    owner = world.owner
    with patch.object(settings, "USER_MESSAGE_DRAFT_TTL_SECONDS", 0):
        answers = _turn(
            client, world,
            draft_call(world.session_id, bob.email, title="Lazy"),
            draft_call(world.session_id, bob.email, title="Job"),
        )
    lazy, job = (body["draft_id"] for _, body in answers)
    assert get_draft(client, owner, lazy)["status"] == "expired"
    assert get_draft(client, owner, lazy)["candidates"] == []
    assert list_drafts(client, owner)["count"] == 0
    assert drafts_pending_count(client, owner) == 0
    assert [d["status"] for d in list_drafts(client, owner, status="all")["data"]] == [
        "expired", "expired"
    ]
    expired_text = (
        '"{}" was not approved within 7 days and has expired; it was not sent. '
        "Prepare it again only if the user asks."
    )

    # ── Phase 2: lazily, on a send ────────────────────────────────────
    r = post_draft_send(client, owner, lazy)
    assert (r.status_code, r.json()) == EXPIRED
    [notice] = notices(client, owner, world.session_id)
    assert notice["content"] == f"{CINNA}Your message " + expired_text.format("Lazy")
    assert notice["message_metadata"]["system_notice"]["state"] == "expired"
    assert drain_turns().stream_calls == []
    assert {"type": "user_message_draft_updated",
            "meta": {"draft_id": lazy, "session_id": world.session_id, "status": "expired"}
            } in heard_draft_events(owner)

    # ── Phase 3: by the job ───────────────────────────────────────────
    heard = len(heard_draft_events(owner))
    expire_due_drafts(db)
    assert len(heard_draft_events(owner)) == heard, "the job's scheduler emits, not expire_due"
    assert get_draft(client, owner, job)["decided_at"] is not None
    assert [n["content"] for n in notices(client, owner, world.session_id)][1:] == [
        f"{CINNA}Your message " + expired_text.format("Job")
    ]
    assert drain_turns().stream_calls == []

    # ── Phase 4: every write refused ──────────────────────────────────
    for draft_id in (lazy, job):
        for r in (
            post_draft_send(client, owner, draft_id),
            post_draft_decline(client, owner, draft_id),
            client.patch(f"{DRAFTS}/{draft_id}", headers=owner.headers, json={"title": "x"}),
        ):
            assert (r.status_code, r.json()) == EXPIRED
    assert len(notices(client, owner, world.session_id)) == 2
    assert list_messages(client, bob)["count"] == 0


# ── 8. W8: step-1 payloads ──────────────────────────────────────────


def test_step1_payloads_only_gain_fields(
    client: TestClient, alice: Person, bob: Person
) -> None:
    """``POST /messages``, the list and PATCH keep every step-1 field; the
    only additions are ``origin_session_id``, ``reply_to_origin_session_id``
    and the list's ``drafts_pending_count``, all empty for a direct message."""
    step1_item = {
        "id", "thread_id", "reply_to", "sender", "recipient", "title", "summary",
        "files", "created_at", "updated_at", "read_at", "handled_at", "archived",
    }
    added = {"origin_session_id", "reply_to_origin_session_id"}

    sent = send_message(client, alice, bob)
    assert set(sent) == step1_item | {"body"} | added
    assert (sent["origin_session_id"], sent["reply_to_origin_session_id"]) == (None, None)

    page = list_messages(client, bob)
    assert set(page) == {"data", "count", "waiting_count", "drafts_pending_count"}
    assert page["drafts_pending_count"] == 0
    assert set(page["data"][0]) == step1_item | added

    patched = patch_message(client, bob, sent["id"], read=True, handled=True)
    assert set(patched) == step1_item | {"body"} | added
    assert patched["handled_at"] is not None

    r = client.get(f"{MESSAGES}/drafts/{uuid.uuid4()}", headers=alice.headers)
    assert (r.status_code, r.json()) == DRAFT_NOT_FOUND
    r = client.post(AGENT_DRAFTS, headers=alice.headers, json={})
    assert r.status_code in (401, 403)
