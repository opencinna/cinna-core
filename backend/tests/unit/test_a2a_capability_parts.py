"""A2A capability proposal parts (docs/plans/capability_discovery_p2_plan.md §6, §12 T8).

Pure mapping, no database:
  1. History: each proposal's ``capability_proposal`` part goes right after
     the first unmatched ``*capabilities_propose`` tool part with its ref, and
     is appended to the row when no tool part matches; refused proposals read
     "Proposal refused: …", a not_found one names "a capability".
  2. A ``[Cinna]`` user row's ``system_notice`` becomes
     ``metadata["cinna.system_notice"]``.
  3. ``A2AStreamEventHandler``: one non-final ``working`` status-update with
     the parts, just before the final event, only after a propose tool event.

The end-to-end path (stream, ``tasks/get`` history and pickup, P3b mode) is
``tests/api/a2a_integration/test_a2a_capability_proposals.py``.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

from app.models import CapabilityProposal, SessionMessage
from app.services.a2a.a2a_event_mapper import (
    A2AEventMapper,
    build_capability_proposal_part,
)
from app.services.sessions.stream_event_handlers import A2AStreamEventHandler

PROPOSE_TOOL = "mcp__cinna__capabilities_propose"
KIND = "cinna.content_kind"
PID = "cinna.proposal_id"


def _proposal(session_id: uuid.UUID, ref: str, title: str | None, state: str = "proposed") -> CapabilityProposal:
    return CapabilityProposal(
        id=uuid.uuid4(),
        session_id=session_id,
        agent_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        ref=ref,
        kind="agent",
        state=state,
        item={"title": title} if title else None,
    )


def _tool(ref: str, name: str = PROPOSE_TOOL) -> dict:
    return {
        "type": "tool",
        "tool_name": name,
        "content": f"called {name}",
        "metadata": {"tool_input": {"ref": ref, "reason": "r"}},
    }


def _agent_row(session_id: uuid.UUID, events: list[dict]) -> SessionMessage:
    return SessionMessage(
        id=uuid.uuid4(),
        session_id=session_id,
        role="agent",
        content="done",
        sequence_number=2,
        message_metadata={"streaming_events": events},
    )


def _texts(message) -> list[tuple[str, str | None, str | None]]:
    out = []
    for part in message.parts:
        meta = part.root.metadata or {}
        out.append((part.root.text, meta.get(KIND), meta.get(PID)))
    return out


def test_part_text_and_metadata() -> None:
    pid = uuid.uuid4()
    proposed = build_capability_proposal_part(pid, "Invoices agent", "proposed").root
    assert proposed.text == "Proposed: Invoices agent"
    assert proposed.metadata == {KIND: "capability_proposal", PID: str(pid)}
    assert build_capability_proposal_part(pid, "X", "refused").root.text == "Proposal refused: X"
    assert build_capability_proposal_part(pid, None, "refused").root.text == "Proposal refused: a capability"
    # Any non-refused state reads as a proposal (an auto install is "Proposed").
    assert build_capability_proposal_part(pid, "X", "installing").root.text == "Proposed: X"


def test_history_places_each_part_after_its_tool_part_and_appends_the_unmatched() -> None:
    sid = uuid.uuid4()
    row = _agent_row(sid, [
        {"type": "assistant", "content": "Looking."},
        _tool("agent:a"),
        _tool("agent:a"),  # the same ref proposed twice
        _tool("knowledge:k", name="mcp__cinna__capabilities_search"),  # not a propose call
        {"type": "assistant", "content": "Proposed."},
    ])
    first_a = _proposal(sid, "agent:a", "Alpha")
    second_a = _proposal(sid, "agent:a", "Alpha again")
    unmatched = _proposal(sid, "knowledge:k", None, state="refused")

    [message] = A2AEventMapper.convert_session_messages_to_a2a(
        [row], sid, proposals_by_message={row.id: [first_a, second_a, unmatched]},
    )
    assert _texts(message) == [
        ("Looking.", "text", None),
        (f"called {PROPOSE_TOOL}", "tool", None),
        ("Proposed: Alpha", "capability_proposal", str(first_a.id)),
        (f"called {PROPOSE_TOOL}", "tool", None),
        ("Proposed: Alpha again", "capability_proposal", str(second_a.id)),
        ("called mcp__cinna__capabilities_search", "tool", None),
        ("Proposed.", "text", None),
        ("Proposal refused: a capability", "capability_proposal", str(unmatched.id)),
    ]

    # No proposals for the row (or none passed): the parts are unchanged.
    [plain] = A2AEventMapper.convert_session_messages_to_a2a([row], sid)
    assert [p[1] for p in _texts(plain)] == ["text", "tool", "tool", "tool", "text"]


def test_a_row_without_events_gets_its_part_after_the_text() -> None:
    sid = uuid.uuid4()
    row = _agent_row(sid, [])
    proposal = _proposal(sid, "agent:a", "Alpha")
    [message] = A2AEventMapper.convert_session_messages_to_a2a(
        [row], sid, proposals_by_message={row.id: [proposal]},
    )
    assert _texts(message) == [("done", None, None), ("Proposed: Alpha", "capability_proposal", str(proposal.id))]


def test_system_notice_is_message_metadata_on_user_rows_only() -> None:
    sid = uuid.uuid4()
    notice = {
        "kind": "capability_proposal", "proposal_id": str(uuid.uuid4()),
        "state": "ready", "action": "delegate", "title": "Worker",
    }
    cinna = SessionMessage(
        id=uuid.uuid4(), session_id=sid, role="user", content="[Cinna] The user delegated…",
        sequence_number=3, message_metadata={"system_notice": notice},
    )
    plain = SessionMessage(
        id=uuid.uuid4(), session_id=sid, role="user", content="hi", sequence_number=1,
        message_metadata={},
    )
    agent = SessionMessage(
        id=uuid.uuid4(), session_id=sid, role="agent", content="ok", sequence_number=2,
        message_metadata={"system_notice": notice},
    )
    out = A2AEventMapper.convert_session_messages_to_a2a([plain, agent, cinna], sid)
    assert out[0].metadata is None
    assert "cinna.system_notice" not in (out[1].metadata or {})
    assert out[2].metadata == {"cinna.system_notice": notice}
    assert out[2].parts[0].root.text.startswith("[Cinna] ")


# ── Stream ───────────────────────────────────────────────────────────────


def _handler(session_id: uuid.UUID) -> A2AStreamEventHandler:
    return A2AStreamEventHandler(
        task_id=str(session_id),
        context_id=str(session_id),
        request_id="req-1",
        format_sse_event=lambda _rid, event: json.dumps(event, default=str),
    )


def _drain(handler: A2AStreamEventHandler) -> list[dict]:
    out = []
    while not handler.queue.empty():
        item = handler.queue.get_nowait()
        if item is not None:
            out.append(json.loads(item))
    return out


@contextmanager
def _proposals_since(rows: list[CapabilityProposal]):
    """Stub the DB read behind ``_load_proposal_parts``; yields the calls."""
    calls: list[tuple[Any, Any]] = []

    @contextmanager
    def fake_session():
        yield "db"

    def created_since(_db, session_id, since):
        calls.append((session_id, since))
        return rows

    with (
        patch("app.core.db.create_session", fake_session),
        patch(
            "app.services.addons.capability_proposal_service."
            "CapabilityProposalService.created_since",
            staticmethod(created_since),
        ),
    ):
        yield calls


def _status_texts(event: dict) -> list[str]:
    message = event.get("status", {}).get("message") or {}
    return [(p.get("root") or p).get("text") for p in message.get("parts", [])]


def test_stream_emits_the_parts_before_the_final_only_after_a_propose_tool() -> None:
    """A normal turn ends with the ``done`` event (``MessageService.
    stream_message_with_events``), which the mapper turns into the final
    ``completed`` status-update.
    """
    sid = uuid.uuid4()
    first = _proposal(sid, "agent:a", "Alpha")
    refused = _proposal(sid, "agent:b", "Beta", state="refused")

    async def run(events: list[dict]) -> tuple[list[dict], list]:
        handler = _handler(sid)
        with _proposals_since([first, refused]) as calls:
            for event in events:
                await handler.on_event(event)
        return _drain(handler), calls

    before = datetime.now(UTC)
    emitted, calls = asyncio.run(run([
        {"type": "assistant", "content": "Let me find one."},
        _tool("agent:a"),
        _tool("agent:b"),
        {"type": "done", "content": "", "metadata": {}},
    ]))
    finals = [e for e in emitted if e.get("final") is True]
    assert len(finals) == 1 and emitted[-1] is finals[0]
    proposal_event = emitted[-2]
    assert proposal_event["kind"] == "status-update" and proposal_event["final"] is False
    assert proposal_event["status"]["state"] == "working"
    assert proposal_event["taskId"] == str(sid) and proposal_event["contextId"] == str(sid)
    assert _status_texts(proposal_event) == ["Proposed: Alpha", "Proposal refused: Beta"]
    parts = proposal_event["status"]["message"]["parts"]
    assert [(p.get("root") or p)["metadata"][PID] for p in parts] == [str(first.id), str(refused.id)]
    [(session_arg, since)] = calls  # read once, for this session, since the handler started
    assert session_arg == sid and since <= datetime.now(UTC) and since >= before.replace(microsecond=0)

    # No propose tool event: nothing extra, no read.
    emitted, calls = asyncio.run(run([
        _tool("agent:a", name="mcp__cinna__capabilities_search"),
        {"type": "done", "content": "", "metadata": {}},
    ]))
    assert calls == []
    assert not any("Proposed" in " ".join(filter(None, _status_texts(e))) for e in emitted)

    # The turn ends with an error: the parts still precede the final event.
    emitted, calls = asyncio.run(run([_tool("agent:a"), {"type": "error", "content": "boom"}]))
    assert len(calls) == 1
    assert _status_texts(emitted[-2]) == ["Proposed: Alpha", "Proposal refused: Beta"]
    assert emitted[-1].get("final") is True


def test_stream_emits_nothing_when_no_proposal_was_stored() -> None:
    sid = uuid.uuid4()

    async def run() -> list[dict]:
        handler = _handler(sid)
        with _proposals_since([]):
            await handler.on_event(_tool("agent:a"))
            await handler.on_event({"type": "done", "content": "", "metadata": {}})
        return _drain(handler)

    emitted = asyncio.run(run())
    assert [e.get("final") for e in emitted if e.get("kind") == "status-update"][-1] is True
    assert not any(_status_texts(e) and "Proposed" in (_status_texts(e)[0] or "") for e in emitted)
