"""Who may draft (step 2, T2): docs/plans/user_messages_step2_plan.md §4.1-§4.4.

Only the owner's own conversation runs may prepare a message, and only while
the run is live. The signed ``session_context`` the stub receives offers
``messages_send`` exactly where the route would answer 201.

Scenarios:
  1. W2 (unattended): an owner's task run drafts; the draft waits in "To
     approve"; send and decline each post a notice but start no turn (Q2).
  2. §4.1 refusals: building mode → 403 ``building_mode``; a guest's chat →
     403 ``not_owner_run``; the owner's chat outside a live run → 403
     ``not_owner_run``; another agent's chat or an unknown one → 404
     ``invalid_session``. None of them is offered the tool or leaves a draft.

Not covered here: schedule runs (their stream opens ``DBSession(engine)``,
which the test transaction can't reach; the task run is the same unattended
case), identity-routed and other people's A2A/MCP runs (the stamp they carry
is covered by ``tests/api/agents/sessions/run_gate_test.py``).
"""
import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from tests.stubs.agent_env_stub import ScriptedAgentEnvConnector
from tests.utils.capabilities import drain_with_stub
from tests.utils.fixtures import patch_asyncio_to_thread, setup_default_credentials
from tests.utils.guest_share import create_guest_share, guest_headers
from tests.utils.input_task import create_task, execute_task, get_task
from tests.utils.run_gate import reset_leases
from tests.utils.session import create_session_via_api
from tests.utils.skill_catalog import make_agent_with_env
from tests.utils.user_message import (
    AGENT_DRAFTS,
    CINNA,
    AgentWorld,
    Person,
    agent_side_patches,
    agent_turn,
    agent_world,
    decline_draft,
    draft_call,
    drafts_pending_count,
    drain_turns,
    heard_draft_events,
    ids,
    list_drafts,
    list_messages,
    notices,
    send_draft,
    session_messages,
    tool_answer,
)

patch_asyncio_to_thread = patch_asyncio_to_thread
setup_default_credentials = setup_default_credentials


@pytest.fixture(autouse=True)
def agent_side(
    patch_notifications,  # noqa: ARG001 -- nests inside the conftest patches
    db: Session,
    tmp_path_factory,
) -> Iterator[None]:
    reset_leases()
    with agent_side_patches(db, tmp_path_factory):
        yield
    reset_leases()


@pytest.fixture
def world(client: TestClient, db: Session, superuser_token_headers: dict[str, str]) -> AgentWorld:
    return agent_world(client, db, superuser_token_headers)


def _context(stub: ScriptedAgentEnvConnector) -> dict:
    return stub.stream_calls[0]["payload"]["session_state"]["session_context"]


def _refused_turn(
    client: TestClient,
    world: AgentWorld,
    session_id: str,
    headers: dict[str, str],
) -> tuple[tuple[int, object], dict]:
    """A turn in ``session_id`` (said with ``headers``) that tries to draft."""
    stub = agent_turn(
        client, headers, world.env_headers, session_id,
        draft_call(session_id, "someone@example.com"),
    )
    [result] = stub.tool_results
    return tool_answer(result), _context(stub)


# ── 1. W2: an unattended run ────────────────────────────────────────


def test_task_run_drafts_wait_for_approval_and_decisions_start_no_turn(
    client: TestClient, world: AgentWorld, bob: Person
) -> None:
    """
    1. The owner runs a task; its turn drafts twice (the session id is only
       known once the run exists, so the calls are completed before draining).
    2. Both wait in "To approve"; the context offered the tool.
    3. Send: Bob gets it; the notice waits as a pending message; no turn.
    4. Decline: its notice waits too; no turn.
    """
    owner = world.owner
    task = create_task(
        client, owner.headers, selected_agent_id=world.agent_id,
        original_message="Prepare the weekly summary for Bob",
    )
    calls = [
        draft_call("pending", bob.email, title="Weekly summary"),
        draft_call("pending", bob.email, title="Extra note"),
    ]
    stub = ScriptedAgentEnvConnector(
        client=client, auth_headers=world.env_headers,
        steps=[{"type": "assistant", "content": "Drafting."}, *calls],
    )
    session_id = str(execute_task(client, owner.headers, task["id"])["session_id"])
    for call in calls:
        call["json"]["session_id"] = session_id
    drain_with_stub(stub)

    # ── Phase 2: waiting for approval ─────────────────────────────────
    context = _context(stub)
    assert (context["integration_type"], context["messages_send"]) == ("task", True)
    answers = [tool_answer(result) for result in stub.tool_results]
    assert [status for status, _ in answers] == [201, 201], answers
    send_id, decline_id = (body["draft_id"] for _, body in answers)
    assert ids(list_drafts(client, owner)) == [decline_id, send_id]
    assert ids(list_drafts(client, owner, session_id=session_id)) == [decline_id, send_id]
    assert drafts_pending_count(client, owner) == 2
    assert [e["meta"]["status"] for e in heard_draft_events(owner)] == ["pending", "pending"]
    assert list_messages(client, bob)["count"] == 0
    assert get_task(client, owner.headers, task["id"])["id"] == task["id"]

    # ── Phase 3: send, no turn ────────────────────────────────────────
    sent = send_draft(client, owner, send_id)
    assert sent["message"]["origin_session_id"] == session_id
    assert ids(list_messages(client, bob)) == [sent["message"]["id"]]
    [notice] = notices(client, owner, session_id)
    assert notice["content"] == f'{CINNA}The user sent your message "Weekly summary" to {bob.email}.'
    assert notice["sent_to_agent_status"] == "pending"
    assert drain_turns().stream_calls == [], "an unattended run is not woken up"

    # ── Phase 4: decline, no turn ─────────────────────────────────────
    decline_draft(client, owner, decline_id)
    assert [n["sent_to_agent_status"] for n in notices(client, owner, session_id)] == [
        "pending", "pending"
    ]
    assert drain_turns().stream_calls == []
    assert drafts_pending_count(client, owner) == 0
    assert list_messages(client, bob)["count"] == 1


# ── 2. §4.1 refusals ────────────────────────────────────────────────


def test_only_the_owners_live_conversation_may_draft(
    client: TestClient, world: AgentWorld
) -> None:
    """
    1. Building mode: 403 ``building_mode``; no tool in the context.
    2. A guest's chat with the owner's agent: 403 ``not_owner_run``; no tool.
    3. The owner's own conversation, called with no run live: 403
       ``not_owner_run`` (the lease rule), though the turn offered the tool.
    4. Another agent's chat and an unknown id: 404 ``invalid_session``.
    5. Nothing was drafted, and no draft event went out.
    """
    owner = world.owner
    body = draft_call(world.session_id, "someone@example.com")["json"]

    # ── Phase 1: building mode ────────────────────────────────────────
    building = create_session_via_api(client, owner.headers, world.agent_id, mode="building")["id"]
    answer, context = _refused_turn(client, world, building, owner.headers)
    assert answer == (403, {"detail": "building_mode"})
    assert "messages_send" not in context

    # ── Phase 2: a guest's chat ───────────────────────────────────────
    share = create_guest_share(client, owner.headers, world.agent_id)
    guest = guest_headers(client, share["token"], security_code=share["security_code"])
    guest_chat = create_session_via_api(
        client, guest, world.agent_id, guest_share_id=share["id"]
    )["id"]
    answer, context = _refused_turn(client, world, guest_chat, guest)
    assert answer == (403, {"detail": "not_owner_run"})
    assert "messages_send" not in context

    # ── Phase 3: the owner's chat, no live run ────────────────────────
    stub = agent_turn(client, owner.headers, world.env_headers, world.session_id)
    assert _context(stub)["messages_send"] is True
    r = client.post(AGENT_DRAFTS, headers=world.env_headers, json=body)
    assert (r.status_code, r.json()) == (403, {"detail": "not_owner_run"})

    # ── Phase 4: chats that aren't this agent's ───────────────────────
    other_agent, _ = make_agent_with_env(client, owner.headers, f"other-{uuid.uuid4().hex[:6]}")
    other_chat = create_session_via_api(client, owner.headers, other_agent)["id"]
    for session_id in (other_chat, str(uuid.uuid4())):
        r = client.post(
            AGENT_DRAFTS, headers=world.env_headers, json={**body, "session_id": session_id}
        )
        assert (r.status_code, r.json()) == (404, {"detail": "invalid_session"})
    r = client.post(AGENT_DRAFTS, headers=world.env_headers, json={**body, "extra": 1})
    assert r.status_code == 422
    r = client.post(AGENT_DRAFTS, headers=owner.headers, json=body)
    assert r.status_code in (401, 403)

    # ── Phase 5: nothing drafted ──────────────────────────────────────
    assert list_drafts(client, owner, status="all") == {"data": [], "count": 0}
    assert heard_draft_events(owner) == []
    assert all(
        "messages_send" not in str(m.get("message_metadata"))
        for m in session_messages(client, owner, building)
        if m["role"] == "user"
    )
