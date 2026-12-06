"""Capability proposals over A2A (docs/plans/capability_discovery_p2_plan.md §6, §12 T8).

  1. P3b: a new A2A session honours ``configuration.mode`` (``building``);
     without it the session is ``conversation``.
  2. A turn that calls ``capabilities_propose`` gets one non-final ``working``
     status-update with the ``capability_proposal`` parts just before its
     final event; ``tasks/get`` history places each part after its tool part.
  3. Pickup: after the user acts, a pending ``[Cinna]`` row makes ``tasks/get``
     report ``working``; the row carries ``cinna.system_notice``; once the
     server-started turn runs, ``tasks/get`` is ``completed`` with the reply.

The env-token proposals are made from inside the stream by
``ScriptedAgentEnvConnector`` (real HTTP calls back to the backend, as the
agent's MCP tool would). Unit coverage of the mapping and the stream handler:
``tests/unit/test_a2a_capability_parts.py``.
"""
import uuid
from dataclasses import dataclass
from unittest.mock import patch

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
    post_a2a_jsonrpc,
    setup_a2a_agent,
)
from tests.utils.agent import create_agent_via_api
from tests.utils.agent_env import create_env_with_token
from tests.utils.background_tasks import drain_tasks
from tests.utils.capabilities import (
    AGENT_ENV_PATCH,
    get_proposal,
    list_proposals,
    proposal_action,
)
from tests.utils.session import get_session

API = settings.API_V1_STR
PROPOSE_TOOL = "mcp__cinna__capabilities_propose"


def _stream(
    client: TestClient,
    agent_id: str,
    token: str,
    text: str,
    stub,
    *,
    task_id: str | None = None,
    mode: str | None = None,
) -> list[dict]:
    request = build_streaming_request(text, task_id=task_id)
    if mode is not None:
        request["params"]["configuration"] = {"mode": mode}
    with patch(AGENT_ENV_PATCH, stub):
        r = client.post(f"{API}/a2a/{agent_id}/", headers=a2a_headers(token), json=request)
        drain_tasks()
    assert r.status_code == 200, r.text
    return parse_sse_events(r.text)


def _get_task(client: TestClient, agent_id: str, token: str, task_id: str) -> dict:
    body = post_a2a_jsonrpc(client, agent_id, token, {
        "jsonrpc": "2.0", "id": "get", "method": "tasks/get",
        "params": {"id": task_id, "historyLength": 50},
    })
    assert "result" in body, body
    return body["result"]


def _proposal_parts(parts: list[dict]) -> list[tuple[str, str]]:
    return [
        (part_text(p), part_metadata(p)["cinna.proposal_id"])
        for p in parts
        if part_metadata(p).get("cinna.content_kind") == "capability_proposal"
    ]


@dataclass
class _ProposingTurn:
    agent_id: str
    token: str
    task_id: str
    tag: str
    events: list[dict]
    proposal: dict
    refused: dict


def _proposing_turn(client: TestClient, db: Session, h: dict[str, str]) -> _ProposingTurn:
    """P3b check, then one building-mode turn that proposes an own agent and
    an unknown ref (refused ``not_found``) through the env-token tool."""
    tag = uuid.uuid4().hex[:6]
    agent, _conversation_token = setup_a2a_agent(client, h, name=f"A2A Cap {tag}")
    agent_id = agent["id"]
    token = create_access_token(client, h, agent_id, mode="building")["token"]
    target = create_agent_via_api(client, h, name=f"Invoices {tag}")
    drain_tasks()
    me = client.get(f"{API}/users/me", headers=h).json()
    _, env_headers = create_env_with_token(db, agent_id=agent_id, owner_id=me["id"])

    # ── P3b: configuration.mode on a new session ──────────────────────
    events = _stream(client, agent_id, token, "Hi", StubAgentEnvConnector(response_text="Hello"))
    assert get_session(client, h, extract_task_id(events))["mode"] == "conversation"
    events = _stream(
        client, agent_id, token, "Build with me", StubAgentEnvConnector(response_text="Sure"),
        mode="building",
    )
    task_id = extract_task_id(events)
    assert get_session(client, h, task_id)["mode"] == "building"

    # ── The proposing turn ────────────────────────────────────────────
    def propose(ref: str, **extra) -> dict:
        return {
            "type": "tool_call",
            "endpoint": f"{API}/agent/capabilities/propose",
            "method": "POST",
            "json": {"session_id": task_id, "ref": ref, "reason": "Needed.", **extra},
            "tool_name": PROPOSE_TOOL,
        }

    stub = ScriptedAgentEnvConnector(
        client=client,
        auth_headers=env_headers,
        call_in_thread=True,
        steps=[
            {"type": "assistant", "content": "Let me hand this off."},
            propose(f"agent:{target['id']}", brief="Reconcile March invoices"),
            propose(f"agent:{uuid.uuid4()}"),
            {"type": "assistant", "content": "I proposed it."},
        ],
    )
    events = _stream(client, agent_id, token, "Do the invoices", stub, task_id=task_id)
    assert [r["body"].get("status") for r in stub.tool_results] == ["proposed", "refused"]
    [proposal, refused] = list_proposals(client, h, task_id)["data"]
    assert proposal["message_id"] is not None and refused["message_id"] == proposal["message_id"]
    return _ProposingTurn(agent_id, token, task_id, tag, events, proposal, refused)


def test_a_proposing_turn_streams_its_proposal_parts_before_the_final_event(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """One non-final ``working`` status-update carries both parts, right
    before the turn's final ``completed`` event.
    """
    turn = _proposing_turn(client, db, superuser_token_headers)
    statuses = [e["result"] for e in turn.events if e.get("result", {}).get("kind") == "status-update"]
    final_index = next(i for i, e in enumerate(statuses) if e.get("final"))
    assert final_index == len(statuses) - 1
    assert statuses[-1]["status"]["state"] == "completed"
    card_event = statuses[final_index - 1]
    assert card_event["final"] is False and card_event["status"]["state"] == "working"
    assert _proposal_parts((card_event["status"].get("message") or {}).get("parts", [])) == [
        (f"Proposed: Invoices {turn.tag}", turn.proposal["id"]),
        ("Proposal refused: a capability", turn.refused["id"]),
    ]
    # Exactly one such event in the stream.
    assert sum(
        bool(_proposal_parts((e["status"].get("message") or {}).get("parts", []))) for e in statuses
    ) == 1


def test_history_places_the_parts_and_a_cinna_row_is_picked_up(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str]
) -> None:
    """
    1. ``tasks/get`` history: each part right after its own tool part.
    2. dismiss -> a pending ``[Cinna]`` row: ``tasks/get`` is ``working`` and
       the row carries ``cinna.system_notice``.
    3. The server-started turn runs: ``completed``, the reply follows the row.
    """
    h = superuser_token_headers
    turn = _proposing_turn(client, db, h)
    agent_id, token, task_id, tag = turn.agent_id, turn.token, turn.task_id, turn.tag
    proposal = turn.proposal

    # History: each part right after its own tool part, in the proposing row.
    history = _get_task(client, agent_id, token, task_id)["history"]
    [agent_row] = [m for m in history if m["messageId"] == proposal["message_id"]]
    kinds = [(part_metadata(p).get("cinna.content_kind"), part_text(p)) for p in agent_row["parts"]]
    tool_at = [i for i, (k, _) in enumerate(kinds) if k == "tool"]
    assert len(tool_at) == 2
    assert kinds[tool_at[0] + 1] == ("capability_proposal", f"Proposed: Invoices {tag}")
    assert kinds[tool_at[1] + 1] == ("capability_proposal", "Proposal refused: a capability")
    assert _get_task(client, agent_id, token, task_id)["status"]["state"] == "completed"

    # ── Phase 3: pickup ───────────────────────────────────────────────
    dismissed = proposal_action(client, h, proposal["id"], "dismiss").json()
    assert dismissed["state"] == "dismissed"
    pending = _get_task(client, agent_id, token, task_id)
    assert pending["status"]["state"] == "working"
    [cinna] = [m for m in pending["history"] if (m.get("metadata") or {}).get("cinna.system_notice")]
    assert cinna["role"] == "user"
    assert part_text(cinna["parts"][0]).startswith("[Cinna] The user declined handing this work")
    assert cinna["metadata"]["cinna.system_notice"] == {
        "kind": "capability_proposal", "proposal_id": proposal["id"], "state": "dismissed",
        "action": None, "title": f"Invoices {tag}", "item_kind": "agent",
    }

    with patch(AGENT_ENV_PATCH, StubAgentEnvConnector(response_text="Understood, doing it myself.")):
        drain_tasks()
    done = _get_task(client, agent_id, token, task_id)
    assert done["status"]["state"] == "completed"
    after = [m for m in done["history"] if m["messageId"] == cinna["messageId"]]
    index = done["history"].index(after[0])
    assert any(
        m["role"] == "agent" and "Understood" in "".join(part_text(p) for p in m["parts"])
        for m in done["history"][index + 1:]
    )
    assert get_proposal(client, h, proposal["id"])["state"] == "dismissed"


def test_a_conversation_token_cannot_request_building_mode(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    """The route's token check runs before P3b: a conversation-only token asking
    for ``building`` is refused and no session is created."""
    agent, token_data = setup_a2a_agent(client, superuser_token_headers, name="A2A Cap Guard")
    request = build_streaming_request("Build")
    request["params"]["configuration"] = {"mode": "building"}
    with patch(AGENT_ENV_PATCH, StubAgentEnvConnector(response_text="no")):
        r = client.post(
            f"{API}/a2a/{agent['id']}/", headers=a2a_headers(token_data["token"]), json=request,
        )
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else None
    if body is None:
        events = parse_sse_events(r.text)
        assert any("error" in e for e in events), r.text
    else:
        assert "error" in body, body
    r = client.get(
        f"{API}/sessions/", headers=superuser_token_headers, params={"agent_id": agent["id"]},
    )
    assert r.status_code == 200
    payload = r.json()
    rows = payload["data"] if isinstance(payload, dict) else payload
    assert all(s.get("mode") != "building" for s in rows)
