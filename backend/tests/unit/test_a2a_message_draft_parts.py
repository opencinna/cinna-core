"""A2A message draft parts (docs/plans/user_messages_step2_plan.md §8, §3.4).

Pure mapping, no database:
  1. The part: text "<Message to approve|sent|declined|expired>: <title>",
     ``cinna.content_kind: message_draft``, ``cinna.message_draft``
     ``{draft_id, status, to, title}``.
  2. History: the tool call ↔ draft matching rule places each draft after the
     ``messages_send`` tool part that made it; leftovers go to the row's end.
  3. ``A2AStreamEventHandler``: one non-final ``working`` status-update with the
     turn's draft parts before the final, only after a ``messages_send`` event.

The end-to-end path is T5 (``tests/api/a2a_integration/``).
"""
from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

from app.models import SessionMessage
from app.services.a2a.a2a_event_mapper import (
    A2AEventMapper,
    MessageDraftView,
    build_message_draft_part,
)
from app.services.sessions.stream_event_handlers import A2AStreamEventHandler

SEND_TOOL = "mcp__cinna__messages_send"
KIND = "cinna.content_kind"
DRAFT = "cinna.message_draft"


def _view(
    call_title: str, status: str = "pending", to: str = "Anna Lee", title: str | None = None
) -> MessageDraftView:
    """A draft; ``title`` is the owner-edited one (defaults to the call's)."""
    return MessageDraftView(
        draft_id=uuid.uuid4(), status=status, to=to, title=title or call_title, call_title=call_title
    )


def _tool(title: str | None, name: str = SEND_TOOL) -> dict:
    tool_input = {"to": "Anna", "summary": "s", "body": ""}
    if title is not None:
        tool_input["title"] = title
    return {"type": "tool", "tool_name": name, "content": f"called {name}", "metadata": {"tool_input": tool_input}}


def _agent_row(session_id: uuid.UUID, events: list[dict]) -> SessionMessage:
    return SessionMessage(
        id=uuid.uuid4(),
        session_id=session_id,
        role="agent",
        content="done",
        sequence_number=2,
        message_metadata={"streaming_events": events},
    )


def _texts(message) -> list[tuple[str, str | None]]:
    return [(p.root.text, (p.root.metadata or {}).get(KIND)) for p in message.parts]


def test_part_json() -> None:
    view = _view("Q3 report")
    part = build_message_draft_part(view).model_dump(by_alias=True, exclude_none=True)
    assert part == {
        "kind": "text",
        "text": "Message to approve: Q3 report",
        "metadata": {
            KIND: "message_draft",
            DRAFT: {"draft_id": str(view.draft_id), "status": "pending", "to": "Anna Lee", "title": "Q3 report"},
        },
    }
    for status, prefix in (("sent", "Message sent"), ("declined", "Message declined"), ("expired", "Message expired")):
        assert build_message_draft_part(_view("T", status)).root.text == f"{prefix}: T"


def _ids(message) -> list[str]:
    ids = [(p.root.metadata or {}).get(DRAFT, {}).get("draft_id") for p in message.parts]
    return [i for i in ids if i]


def _place(events: list[dict], views: list[MessageDraftView]):
    sid = uuid.uuid4()
    row = _agent_row(sid, events)
    [message] = A2AEventMapper.convert_session_messages_to_a2a(
        [row], sid, drafts_by_message={row.id: views},
    )
    return message


def _kinds(message) -> list[str | None]:
    return [(p.root.metadata or {}).get(KIND) for p in message.parts]


def test_history_places_drafts_by_call_title_then_by_order_and_appends_leftovers() -> None:
    first, second = _view("Q3 report"), _view("Q3 report", status="sent")
    leftover = _view("Other", status="declined")
    message = _place([
        {"type": "assistant", "content": "Sending."},
        _tool("  Q3   report "),          # pass 1: "Q3 report" after normalisation
        _tool("No such title"),           # pass 2: the oldest draft still left
        _tool("Q3 report"),               # pass 1: the second "Q3 report"
        _tool("Fourth"),                  # no draft left: made none
        {"type": "assistant", "content": "Done."},
    ], [first, second, leftover])
    assert _texts(message) == [
        ("Sending.", "text"),
        (f"called {SEND_TOOL}", "tool"),
        ("Message to approve: Q3 report", "message_draft"),
        (f"called {SEND_TOOL}", "tool"),
        ("Message declined: Other", "message_draft"),
        (f"called {SEND_TOOL}", "tool"),
        ("Message sent: Q3 report", "message_draft"),
        (f"called {SEND_TOOL}", "tool"),
        ("Done.", "text"),
    ]
    assert _ids(message) == [str(first.draft_id), str(leftover.draft_id), str(second.draft_id)]


def test_an_owner_edited_title_does_not_move_the_draft() -> None:
    # Two calls, "Q3 report" then "Budget"; the owner retitled the first draft.
    q3 = _view("Q3 report", title="Q3 summary")
    budget = _view("Budget")
    message = _place([_tool("Q3 report"), _tool("Budget")], [q3, budget])
    assert _kinds(message) == ["tool", "message_draft", "tool", "message_draft"]
    assert _ids(message) == [str(q3.draft_id), str(budget.draft_id)]
    assert message.parts[1].root.text == "Message to approve: Q3 summary"


def test_a_draft_renamed_to_the_other_calls_title_is_not_mistaken_for_it() -> None:
    # The owner renamed the first draft to "Budget": call_title still tells them apart.
    q3 = _view("Q3 report", title="Budget")
    budget = _view("Budget")
    message = _place([_tool("Q3 report"), _tool("Budget")], [q3, budget])
    assert _ids(message) == [str(q3.draft_id), str(budget.draft_id)]


def test_a_call_with_no_title_match_takes_the_remaining_draft_in_order() -> None:
    a, b = _view("A"), _view("B")
    message = _place([_tool("B"), _tool(None)], [a, b])
    assert _ids(message) == [str(b.draft_id), str(a.draft_id)]


def test_only_the_exact_cinna_tool_names_make_a_call() -> None:
    draft = _view("T")
    for name in ("cinna_messages_send", "mcp__cinna__messages_send"):
        assert _kinds(_place([_tool("T", name=name)], [draft])) == ["tool", "message_draft"]
    for name in ("mcp__gmail__messages_send", "messages_send", "xmessages_send"):
        message = _place([_tool("T", name=name)], [draft])
        # Not a call: the draft is only appended at the end of the row.
        assert _kinds(message) == ["tool", "message_draft"]
    message = _place([_tool("T", name="mcp__gmail__messages_send"), {"type": "assistant", "content": "x"}], [draft])
    assert _kinds(message) == ["tool", "text", "message_draft"]


def test_drafts_go_only_to_agent_rows() -> None:
    sid = uuid.uuid4()
    user = SessionMessage(id=uuid.uuid4(), session_id=sid, role="user", content="hi", sequence_number=1)
    [message] = A2AEventMapper.convert_session_messages_to_a2a(
        [user], sid, drafts_by_message={user.id: [_view("T")]},
    )
    assert _texts(message) == [("hi", None)]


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
def _drafts_since(rows: list[MessageDraftView]):
    calls: list[tuple[Any, Any]] = []

    @contextmanager
    def fake_session():
        yield "db"

    def created_since(_db, session_id, since):
        calls.append((session_id, since))
        return rows

    with (
        patch("app.core.db.create_session", fake_session),
        patch("app.services.a2a.a2a_message_drafts.drafts_created_since", created_since),
    ):
        yield calls


def _status_texts(event: dict) -> list[str]:
    message = event.get("status", {}).get("message") or {}
    return [(p.get("root") or p).get("text") for p in message.get("parts", [])]


def test_stream_emits_the_draft_parts_before_the_final_only_after_a_send_tool() -> None:
    sid = uuid.uuid4()
    view = _view("Q3 report")

    async def run(events: list[dict]) -> tuple[list[dict], list]:
        handler = _handler(sid)
        with _drafts_since([view]) as calls:
            for event in events:
                await handler.on_event(event)
        return _drain(handler), calls

    before = datetime.now(UTC)
    emitted, calls = asyncio.run(run([_tool("Q3 report", name="cinna_messages_send"), {"type": "done", "content": "", "metadata": {}}]))
    assert emitted[-1].get("final") is True
    draft_event = emitted[-2]
    assert draft_event["final"] is False and draft_event["status"]["state"] == "working"
    assert _status_texts(draft_event) == ["Message to approve: Q3 report"]
    [part] = draft_event["status"]["message"]["parts"]
    assert (part.get("root") or part)["metadata"][DRAFT]["draft_id"] == str(view.draft_id)
    [(session_arg, since)] = calls
    assert session_arg == sid and before.replace(microsecond=0) <= since <= datetime.now(UTC)

    emitted, calls = asyncio.run(run([_tool("x", name="mcp__cinna__tasks_create"), {"type": "done", "content": "", "metadata": {}}]))
    assert calls == []
    assert not any("Message to approve" in " ".join(filter(None, _status_texts(e))) for e in emitted)
