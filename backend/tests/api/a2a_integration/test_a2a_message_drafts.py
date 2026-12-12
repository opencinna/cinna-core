"""Message drafts over A2A (docs/plans/user_messages_step2_plan.md §8, §11 T5).

The owner's desktop chat is the owner's user token on
``/external/a2a/agent/{id}/`` (its messages carry the owner's stamp, so the
agent may draft there). The agent's ``messages_send`` calls are made from
inside the stream by ``ScriptedAgentEnvConnector`` against
``POST /agent/messages/drafts`` with the environment token.

Scenarios:
  1. Live and stored: a drafting turn ends with one non-final ``working``
     status update carrying its drafts (and only its own), right before the
     final event. ``tasks/get`` history places each draft after its matching
     ``messages_send`` tool part (§3.4 title rule, whitespace-normalised); a
     call that made no draft gets nothing; a draft no call matches is appended
     to the end of the agent row; user rows never carry one.
  2. Status in history after send, decline and expiry (lazy at turn end, then
     the expiry job), and the ``[Cinna]`` rows' ``cinna.system_notice``.
  3. J2: other people's A2A access never sees the owner's drafts: another
     user on either surface and a limited access token are refused the
     owner's task; an outsider's own run that tries to draft is refused and
     its stream and history carry no ``message_draft`` part.

Unit coverage of the part shape and the placement rule:
``tests/unit/test_a2a_message_draft_parts.py``.
"""
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.stubs.agent_env_stub import ScriptedAgentEnvConnector, StubAgentEnvConnector
from tests.utils.a2a import (
    a2a_headers,
    build_streaming_request,
    create_access_token,
    extract_task_id,
    parse_sse_events,
    part_metadata,
    part_text,
)
from tests.utils.agent import enable_a2a
from tests.utils.background_tasks import drain_tasks
from tests.utils.capabilities import AGENT_ENV_PATCH
from tests.utils.fixtures import patched_create_sessions
from tests.utils.run_gate import reset_leases
from tests.utils.user_message import (
    AgentWorld,
    agent_world,
    create_person,
    decline_draft,
    drain_turns,
    draft_call,
    expire_due_drafts,
    get_draft,
    list_drafts,
    list_messages,
    send_draft,
    set_full_name,
    update_draft,
    tool_answer,
)

API = settings.API_V1_STR
EXTERNAL = f"{API}/external/a2a/agent"
DRAFT_KIND = "message_draft"


@pytest.fixture(autouse=True)
def draft_side(db: Session) -> Iterator[None]:
    """The external route's own sessions; the run-gate leases are process-global."""
    reset_leases()
    with patched_create_sessions(db, ["app.api.routes.external_a2a.create_session"]):
        yield
    reset_leases()


@pytest.fixture
def world(client: TestClient, db: Session, superuser_token_headers: dict[str, str]) -> AgentWorld:
    return agent_world(client, db, superuser_token_headers)


# ── Helpers ─────────────────────────────────────────────────────────


def _desktop_turn(
    client: TestClient, world: AgentWorld, text: str, stub, task_id: str | None = None
) -> list[dict]:
    """The owner's desktop chat: one ``SendStreamingMessage`` with their user token."""
    request = build_streaming_request(text, task_id=task_id)
    with patch(AGENT_ENV_PATCH, stub):
        r = client.post(f"{EXTERNAL}/{world.agent_id}/", headers=world.owner.headers, json=request)
        drain_tasks()
    assert r.status_code == 200, r.text
    events = parse_sse_events(r.text)
    assert not any("error" in e for e in events), events
    return events


def _token_turn(
    client: TestClient, agent_id: str, token: str, text: str, stub, task_id: str | None = None
) -> list[dict]:
    """A run through ``/a2a/{id}/`` with an A2A access token."""
    request = build_streaming_request(text, task_id=task_id)
    with patch(AGENT_ENV_PATCH, stub):
        r = client.post(f"{API}/a2a/{agent_id}/", headers=a2a_headers(token), json=request)
        drain_tasks()
    assert r.status_code == 200, r.text
    events = parse_sse_events(r.text)
    assert not any("error" in e for e in events), events
    return events


def _drafting_stub(client: TestClient, world: AgentWorld, *steps: dict) -> ScriptedAgentEnvConnector:
    return ScriptedAgentEnvConnector(
        client=client,
        auth_headers=world.env_headers,
        call_in_thread=True,
        steps=[
            {"type": "assistant", "content": "On it."},
            *steps,
            {"type": "assistant", "content": "Done."},
        ],
    )


def _get_task_request(task_id: str) -> dict:
    return {
        "jsonrpc": "2.0", "id": "get", "method": "GetTask",
        "params": {"id": task_id, "historyLength": 100},
    }


def _desktop_task(client: TestClient, world: AgentWorld, task_id: str) -> dict:
    r = client.post(
        f"{EXTERNAL}/{world.agent_id}/", headers=world.owner.headers,
        json=_get_task_request(task_id),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert "result" in body, body
    return body["result"]


def _statuses(events: list[dict]) -> list[dict]:
    return [e["result"] for e in events if e.get("result", {}).get("kind") == "status-update"]


def _status_parts(status_event: dict) -> list[dict]:
    return (status_event["status"].get("message") or {}).get("parts", [])


def _draft_parts(parts: list[dict]) -> list[dict]:
    return [p for p in parts if part_metadata(p).get("cinna.content_kind") == DRAFT_KIND]


def _expected_part(draft_id: str, status: str, to: str, title: str) -> dict:
    prefix = {
        "pending": "Message to approve",
        "sent": "Message sent",
        "declined": "Message declined",
        "expired": "Message expired",
    }[status]
    return {
        "text": f"{prefix}: {title}",
        "metadata": {
            "cinna.content_kind": DRAFT_KIND,
            "cinna.message_draft": {
                "draft_id": draft_id, "status": status, "to": to, "title": title,
            },
        },
    }


def _shape(part: dict) -> dict:
    """A part as text + metadata, whichever A2A version shaped it."""
    if "kind" in part:
        assert part["kind"] == "text", part
    return {"text": part_text(part), "metadata": part_metadata(part)}


def _all_parts(task: dict) -> list[dict]:
    return [p for m in task.get("history", []) for p in m["parts"]]


# ── 1 + 2. Live part, stored placement, status after decisions ──────


def test_drafts_stream_at_turn_end_sit_by_their_calls_and_follow_their_status(
    client: TestClient, db: Session, world: AgentWorld
) -> None:
    """
    1. A plain desktop turn opens the task: no draft update in its stream.
    2. A drafting turn: Bob (named), a call that makes no draft, an unknown
       recipient whose title has extra whitespace, and a draft made outside a
       ``messages_send`` call. Its stream: one non-final ``working`` update
       with the three drafts, right before the final event.
    3. History: a draft right after the call with its title (pass 1); the
       call that matches no title takes the remaining draft (pass 2); no user
       row has one.
    4. A drafting turn with a TTL of 0: its update carries only its own
       draft, already ``expired``.
    5. Send Bob's, decline the unknown one, run the expiry job: history shows
       each current status, the untouched draft still pending, and one
       ``[Cinna]`` row per decision with its ``cinna.system_notice``.
    """
    owner = world.owner
    bob = create_person(client)
    set_full_name(client, bob, "Bob Stone")
    carol = create_person(client)

    # ── Phase 1: the task exists; a turn without messages_send ────────
    events = _desktop_turn(client, world, "Hi", StubAgentEnvConnector(response_text="Hello"))
    task_id = extract_task_id(events)
    assert task_id is not None
    assert all(not _draft_parts(_status_parts(s)) for s in _statuses(events))

    # ── Phase 2: the drafting turn ────────────────────────────────────
    ghost_call = {
        "type": "tool",
        "tool_name": "mcp__cinna__messages_send",
        "content": "Error: recipient_unavailable",
        "metadata": {"tool_input": {"session_id": task_id, "to": "x", "title": "Ghost note"}},
    }
    side_call = {
        **draft_call(task_id, carol.email, title="Side note"),
        "tool_name": "Bash",
    }
    stub = _drafting_stub(
        client, world,
        draft_call(task_id, bob.email, title="Q3 summary"),
        ghost_call,
        draft_call(task_id, "Zed Nobody", title="  Budget   plan "),
        side_call,
    )
    events = _desktop_turn(client, world, "Send Bob the Q3 summary", stub, task_id=task_id)
    answers = [tool_answer(r) for r in stub.tool_results]
    assert [status for status, _ in answers] == [201, 201, 201], answers
    q3_id, budget_id, side_id = (body["draft_id"] for _, body in answers)

    statuses = _statuses(events)
    assert statuses[-1]["final"] is True
    with_drafts = [i for i, s in enumerate(statuses) if _draft_parts(_status_parts(s))]
    assert with_drafts == [len(statuses) - 2], "one update, right before the final event"
    update = statuses[-2]
    assert update["final"] is False and update["status"]["state"] == "working"
    assert [_shape(p) for p in _status_parts(update)] == [
        _expected_part(q3_id, "pending", "Bob Stone", "Q3 summary"),
        _expected_part(budget_id, "pending", "Zed Nobody", "Budget plan"),
        _expected_part(side_id, "pending", carol.email, "Side note"),
    ]

    # ── Phase 3: stored placement ─────────────────────────────────────
    drafts = list_drafts(client, owner, session_id=task_id, status="all")["data"]
    [agent_message_id] = {d["agent_message_id"] for d in drafts}
    task = _desktop_task(client, world, task_id)
    [agent_row] = [m for m in task["history"] if m["messageId"] == agent_message_id]
    assert agent_row["role"] == "agent"
    parts = agent_row["parts"]
    kinds = [part_metadata(p).get("cinna.content_kind") for p in parts]
    sends = [
        i for i, p in enumerate(parts)
        if kinds[i] == "tool"
        and str(part_metadata(p).get("cinna.tool_name", "")).endswith("messages_send")
    ]
    assert len(sends) == 3, kinds
    q3_call, ghost_at, budget_call = sends
    assert _shape(parts[q3_call + 1]) == _expected_part(q3_id, "pending", "Bob Stone", "Q3 summary")
    # The ghost call matches no title, so it takes the remaining draft (pass 2).
    assert _shape(parts[ghost_at + 1]) == _expected_part(side_id, "pending", carol.email, "Side note")
    assert _shape(parts[budget_call + 1]) == _expected_part(
        budget_id, "pending", "Zed Nobody", "Budget plan"
    )
    assert kinds.count(DRAFT_KIND) == 3
    assert not any(_draft_parts(m["parts"]) for m in task["history"] if m["role"] == "user")

    # ── Phase 4: a TTL of 0; the live part has only this turn's draft ─
    with patch.object(settings, "USER_MESSAGE_DRAFT_TTL_SECONDS", 0):
        stub = _drafting_stub(client, world, draft_call(task_id, bob.email, title="Late note"))
        events = _desktop_turn(client, world, "And a late note", stub, task_id=task_id)
    [(status, body)] = [tool_answer(r) for r in stub.tool_results]
    assert status == 201, body
    late_id = body["draft_id"]
    statuses = _statuses(events)
    assert [_shape(p) for p in _status_parts(statuses[-2])] == [
        _expected_part(late_id, "expired", "Bob Stone", "Late note"),
    ]
    assert statuses[-2]["final"] is False and statuses[-1]["final"] is True

    # ── Phase 5: decisions ────────────────────────────────────────────
    sent = send_draft(client, owner, q3_id)
    message_id = sent["message"]["id"]
    # The desktop chat is "external": the notice starts a turn at once.
    assert len(drain_turns().stream_calls) == 1
    assert [m["id"] for m in list_messages(client, bob)["data"]] == [message_id]
    assert decline_draft(client, owner, budget_id)["status"] == "declined"
    expire_due_drafts(db)
    assert get_draft(client, owner, late_id)["status"] == "expired"

    task = _desktop_task(client, world, task_id)
    by_id = {
        part_metadata(p)["cinna.message_draft"]["draft_id"]: _shape(p)
        for p in _draft_parts(_all_parts(task))
    }
    assert by_id == {
        q3_id: _expected_part(q3_id, "sent", "Bob Stone", "Q3 summary"),
        budget_id: _expected_part(budget_id, "declined", "Zed Nobody", "Budget plan"),
        side_id: _expected_part(side_id, "pending", carol.email, "Side note"),
        late_id: _expected_part(late_id, "expired", "Bob Stone", "Late note"),
    }
    notices = [
        m for m in task["history"]
        if ((m.get("metadata") or {}).get("cinna.system_notice") or {}).get("kind") == DRAFT_KIND
    ]
    assert all(m["role"] == "user" for m in notices)
    assert all(part_text(m["parts"][0]).startswith("[Cinna] ") for m in notices)
    assert [m["metadata"]["cinna.system_notice"] for m in notices] == [
        {"kind": DRAFT_KIND, "draft_id": q3_id, "state": "sent", "title": "Q3 summary",
         "message_id": message_id},
        {"kind": DRAFT_KIND, "draft_id": budget_id, "state": "declined", "title": "Budget plan",
         "message_id": None},
        {"kind": DRAFT_KIND, "draft_id": late_id, "state": "expired", "title": "Late note",
         "message_id": None},
    ]
    assert not any(_draft_parts(m["parts"]) for m in notices)


def test_an_owner_edited_title_keeps_each_draft_by_its_call(
    client: TestClient, world: AgentWorld
) -> None:
    """
    1. One turn: two calls, "Q3 report" then "Budget".
    2. The owner retitles the first draft to "Budget" and the second to "Q3 report".
    3. History still places each draft after its own call, and the list items
       keep the agent's ``call_title``.
    """
    bob = create_person(client)
    events = _desktop_turn(client, world, "Two notes", StubAgentEnvConnector(response_text="Hi"))
    task_id = extract_task_id(events)
    stub = _drafting_stub(
        client, world,
        draft_call(task_id, bob.email, title="Q3 report"),
        draft_call(task_id, bob.email, title="Budget"),
    )
    _desktop_turn(client, world, "Two notes", stub, task_id=task_id)
    [(_, first), (_, second)] = [tool_answer(r) for r in stub.tool_results]
    update_draft(client, world.owner, first["draft_id"], title="Budget")
    update_draft(client, world.owner, second["draft_id"], title="Q3 report")
    items = {d["id"]: d for d in list_drafts(client, world.owner, session_id=task_id, status="all")["data"]}
    assert items[first["draft_id"]]["call_title"] == "Q3 report"
    assert items[second["draft_id"]]["call_title"] == "Budget"
    task = _desktop_task(client, world, task_id)
    placed = [
        part_metadata(p)["cinna.message_draft"]["draft_id"]
        for p in _draft_parts(_all_parts(task))
    ]
    assert placed == [first["draft_id"], second["draft_id"]]


# ── 3. J2: nobody else's A2A access sees the drafts ─────────────────


def test_other_peoples_a2a_access_never_sees_the_owners_drafts(
    client: TestClient, world: AgentWorld
) -> None:
    """
    1. The owner's desktop turn prepares a draft.
    2. Another user: their token on the external surface and on ``/a2a/``
       is refused the owner's task.
    3. A limited access token is refused the owner's task.
    4. That token's own run, whose agent tries to draft: 403
       ``not_owner_run``; no draft update in its stream, no draft part in its
       history; the owner's drafts are unchanged.
    """
    owner = world.owner
    bob = create_person(client)

    # ── Phase 1: the owner's draft ────────────────────────────────────
    events = _desktop_turn(client, world, "Hi", StubAgentEnvConnector(response_text="Hello"))
    task_id = extract_task_id(events)
    stub = _drafting_stub(client, world, draft_call(task_id, bob.email, title="Secret plan"))
    _desktop_turn(client, world, "Send Bob the plan", stub, task_id=task_id)
    [(status, body)] = [tool_answer(r) for r in stub.tool_results]
    assert status == 201, body
    draft_id = body["draft_id"]
    assert _draft_parts(_all_parts(_desktop_task(client, world, task_id)))

    def refused(r) -> None:
        assert "Secret plan" not in r.text and draft_id not in r.text, r.text
        if r.status_code == 200:
            assert "result" not in r.json(), r.text

    # ── Phase 2: another user ─────────────────────────────────────────
    refused(client.post(
        f"{EXTERNAL}/{world.agent_id}/", headers=bob.headers, json=_get_task_request(task_id)
    ))
    enable_a2a(client, owner.headers, world.agent_id)
    refused(client.post(
        f"{API}/a2a/{world.agent_id}/", headers=bob.headers, json=_get_task_request(task_id)
    ))

    # ── Phase 3: a limited access token ───────────────────────────────
    token = create_access_token(client, owner.headers, world.agent_id)["token"]
    refused(client.post(
        f"{API}/a2a/{world.agent_id}/", headers=a2a_headers(token),
        json=_get_task_request(task_id),
    ))

    # ── Phase 4: the token's own run tries to draft ───────────────────
    events = _token_turn(
        client, world.agent_id, token, "Hi", StubAgentEnvConnector(response_text="Hello")
    )
    outsider_task = extract_task_id(events)
    assert outsider_task != task_id
    stub = _drafting_stub(client, world, draft_call(outsider_task, bob.email, title="Forged"))
    events = _token_turn(
        client, world.agent_id, token, "Send Bob a note", stub, task_id=outsider_task
    )
    [(status, body)] = [tool_answer(r) for r in stub.tool_results]
    assert (status, body) == (403, {"detail": "not_owner_run"})
    assert all(not _draft_parts(_status_parts(s)) for s in _statuses(events))
    r = client.post(
        f"{API}/a2a/{world.agent_id}/", headers=a2a_headers(token),
        json=_get_task_request(outsider_task),
    )
    assert r.status_code == 200 and "result" in r.json(), r.text
    assert not _draft_parts(_all_parts(r.json()["result"]))
    assert "Secret plan" not in r.text
    assert [d["id"] for d in list_drafts(client, owner, status="all")["data"]] == [draft_id]
