"""
Integration tests: the engine session protocol marker and the engine session
reset (core-engine-upgrade plan §1, E3).

An OpenCode 2 core stamps ``metadata.session_protocol = "acp"`` on every event
carrying a session id. The backend stores it as
``session_metadata["external_session_protocol"]`` next to
``external_session_id`` and sends it back with the next message as
``session_protocol`` (the key is always in the payload). An id stored without
the marker (OpenCode 1.x origin, or Claude Code) is sent with
``session_protocol: None``, which env-core never ``session/load``s; it opens a
new session and reports it with a SYSTEM ``engine_session_reset`` event. The
backend then stores the new id with the marker and writes one system notice row
per turn; the reset event itself is internal (not stored as a streaming event),
and the notice also goes out live as a ``system`` stream event. The stored id
is re-read before every LLM batch of a run, so a later batch resumes the id an
earlier batch stored.

The env-core side (when the reset is emitted) is covered in
``tests/unit/test_opencode_acp_client.py::TestSessionProtocol``;
``SessionService.set_external_session_id`` marker rules in
``tests/unit/test_session_protocol_marker.py``.
"""
import uuid
from contextlib import contextmanager
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.config import settings
from app.services.events.event_service import event_service
from tests.stubs.agent_env_stub import (
    StubAgentEnvConnector,
    build_command_stream_events,
)
from tests.stubs.environment_adapter_stub import EnvironmentTestAdapter
from tests.utils.agent import create_agent_via_api
from tests.utils.background_tasks import drain_tasks
from tests.utils.message import get_messages_by_role, list_messages, send_message
from tests.utils.session import create_session_via_api, get_session

_CONNECTOR = "app.services.sessions.message_service.agent_env_connector"
ACP = {"session_protocol": "acp"}
RESET_NOTICE = (
    "The agent's engine was upgraded and could not reopen this conversation. "
    "Earlier messages stay visible here, but the agent no longer remembers them."
)


def _opencode2_turn(session_id: str, text: str, *, created: bool = True) -> list[dict]:
    """A turn as an OpenCode 2 core streams it: every session event marked."""
    first = "session_created" if created else "session_resumed"
    return [
        {"type": first, "content": "", "session_id": session_id, "metadata": dict(ACP)},
        {"type": "assistant", "content": text, "session_id": session_id, "metadata": dict(ACP)},
        {"type": "done", "content": "", "session_id": session_id, "metadata": {**ACP, "engine": "opencode"}},
    ]


def _unmarked_turn(session_id: str, text: str) -> list[dict]:
    """A Claude Code (or OpenCode 1.x) turn: no protocol marker anywhere."""
    return [
        {"type": "session_created", "content": "", "session_id": session_id, "metadata": {}},
        {"type": "assistant", "content": text, "session_id": session_id, "metadata": {"model": "claude-x"}},
        {"type": "done", "content": "", "session_id": session_id, "metadata": {"engine": "claude-code"}},
    ]


def _reset(new_id: str, previous_id: str, reason: str = "pre_acp_session") -> dict:
    return {
        "type": "system",
        "subtype": "engine_session_reset",
        "content": "",
        "session_id": new_id,
        "metadata": {"session_protocol": "acp", "previous_session_id": previous_id, "reason": reason},
    }


def _turn(client, headers, session_id, content, events) -> dict:
    stub = StubAgentEnvConnector(events=events)
    with patch(_CONNECTOR, stub):
        send_message(client, headers, session_id, content=content)
        drain_tasks()
    assert len(stub.stream_calls) == 1
    return stub.stream_calls[0]["payload"]


def _new_session(client, headers) -> str:
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    return create_session_via_api(client, headers, agent["id"])["id"]


@contextmanager
def _record_stream_events():
    """Record every (event_type, event_data) emitted to the session room."""
    recorded: list[tuple[str, dict]] = []
    original = event_service.emit_stream_event

    async def _record(session_id, event_type, event_data):
        recorded.append((event_type, event_data))
        return await original(session_id, event_type, event_data)

    with patch.object(event_service, "emit_stream_event", _record):
        yield recorded


def _live_notices(recorded: list[tuple[str, dict]]) -> list[dict]:
    return [
        data for event_type, data in recorded
        if event_type == "system" and (data.get("metadata") or {}).get("notice") == "engine_session_reset"
    ]


def _notices(client, headers, session_id) -> list[dict]:
    return [
        m for m in list_messages(client, headers, session_id)
        if m["role"] == "system" and (m.get("message_metadata") or {}).get("notice") == "engine_session_reset"
    ]


def test_acp_marker_is_stored_and_sent_back(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    OpenCode 2 session from the first turn:
      1. First turn: payload has session_id=None and the session_protocol key (None)
      2. The captured id is stored with external_session_protocol="acp"
      3. Second turn: payload resumes that id with session_protocol="acp"
    """
    headers = superuser_token_headers
    session_id = _new_session(client, headers)

    first = _turn(client, headers, session_id, "Hello", _opencode2_turn("ses_acp_1", "Hi there"))
    assert first["session_id"] is None
    assert "session_protocol" in first and first["session_protocol"] is None

    stored = get_session(client, headers, session_id)
    assert stored["session_metadata"]["external_session_id"] == "ses_acp_1"
    assert stored["session_metadata"]["external_session_protocol"] == "acp"

    second = _turn(client, headers, session_id, "Again", _opencode2_turn("ses_acp_1", "Still here", created=False))
    assert second["session_id"] == "ses_acp_1"
    assert second["session_protocol"] == "acp"
    assert _notices(client, headers, session_id) == []


def test_unmarked_id_is_sent_without_protocol_and_reset_stores_the_new_id(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    A session whose id was stored by an old core is reset on the first 2.x turn:
      1. First turn without the marker → id stored, no external_session_protocol
      2. Second turn: payload carries that id with session_protocol=None
      3. Core answers with engine_session_reset (twice in one turn) →
         id overwritten, marker set, exactly one notice row with the §1 text
      4. The reset event is internal: not among the agent row's streaming
         events; the notice goes out live once as a system event with a seq
      5. Third turn resumes the new id with session_protocol="acp"
      6. A later reset writes its own notice row (one per turn, every time)
    """
    headers = superuser_token_headers
    session_id = _new_session(client, headers)

    # ── 1. An id from before the upgrade ─────────────────────────────────
    _turn(client, headers, session_id, "Hello", _unmarked_turn("ses_from_1x", "Hi"))
    stored = get_session(client, headers, session_id)
    assert stored["session_metadata"]["external_session_id"] == "ses_from_1x"
    assert "external_session_protocol" not in stored["session_metadata"]

    # ── 2-3. First turn on the upgraded core ─────────────────────────────
    events = [
        _reset("ses_new_2x", "ses_from_1x"),
        _reset("ses_new_2x", "ses_from_1x"),  # a second reset in the same turn
        {"type": "assistant", "content": "Fresh start", "session_id": "ses_new_2x", "metadata": dict(ACP)},
        {"type": "done", "content": "", "session_id": "ses_new_2x", "metadata": dict(ACP)},
    ]
    with _record_stream_events() as recorded:
        payload = _turn(client, headers, session_id, "Continue", events)
    assert payload["session_id"] == "ses_from_1x"
    assert payload["session_protocol"] is None

    stored = get_session(client, headers, session_id)
    assert stored["external_session_id"] == "ses_new_2x"
    assert stored["session_metadata"]["external_session_id"] == "ses_new_2x"
    assert stored["session_metadata"]["external_session_protocol"] == "acp"

    notices = _notices(client, headers, session_id)
    assert len(notices) == 1
    assert notices[0]["content"] == RESET_NOTICE
    assert notices[0]["message_metadata"] == {"notice": "engine_session_reset"}

    # ── 4. The reset is not stored as a streaming event ──────────────────
    agent_rows = get_messages_by_role(client, headers, session_id, "agent")
    assert "Fresh start" in agent_rows[-1]["content"]
    for row in agent_rows:
        streamed = (row.get("message_metadata") or {}).get("streaming_events") or []
        assert all(e.get("subtype") != "engine_session_reset" for e in streamed)
        assert all((e.get("metadata") or {}).get("notice") is None for e in streamed)
    live = _live_notices(recorded)
    assert len(live) == 1
    assert live[0]["content"] == RESET_NOTICE
    assert isinstance(live[0].get("event_seq"), int)

    # ── 5. The new id is resumed as an ACP session ───────────────────────
    payload = _turn(client, headers, session_id, "Next", _opencode2_turn("ses_new_2x", "Ok", created=False))
    assert payload["session_id"] == "ses_new_2x"
    assert payload["session_protocol"] == "acp"
    assert len(_notices(client, headers, session_id)) == 1

    # ── 6. A load failure later resets again: another notice ─────────────
    events = [
        _reset("ses_new_2x_b", "ses_new_2x", reason="load_failed"),
        {"type": "assistant", "content": "Again fresh", "session_id": "ses_new_2x_b", "metadata": dict(ACP)},
        {"type": "done", "content": "", "session_id": "ses_new_2x_b", "metadata": dict(ACP)},
    ]
    _turn(client, headers, session_id, "One more", events)
    assert get_session(client, headers, session_id)["external_session_id"] == "ses_new_2x_b"
    assert len(_notices(client, headers, session_id)) == 2


def test_claude_code_stream_never_sets_the_marker_and_clearing_drops_it(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
      1. A Claude Code stream stores its id without a marker; the next payload
         carries session_protocol=None
      2. An ACP-marked session whose id is cleared (corrupted-session error)
         loses the marker with it
    """
    headers = superuser_token_headers

    # ── 1. Claude Code ───────────────────────────────────────────────────
    claude_session = _new_session(client, headers)
    _turn(client, headers, claude_session, "Hello", _unmarked_turn("1070f9d3-claude", "Hi"))
    stored = get_session(client, headers, claude_session)
    assert stored["external_session_id"] == "1070f9d3-claude"
    assert "external_session_protocol" not in stored["session_metadata"]
    payload = _turn(client, headers, claude_session, "Again", _unmarked_turn("1070f9d3-claude", "Hi"))
    assert payload["session_id"] == "1070f9d3-claude"
    assert payload["session_protocol"] is None

    # ── 2. Clearing the id clears the marker ─────────────────────────────
    acp_session = _new_session(client, headers)
    _turn(client, headers, acp_session, "Hello", _opencode2_turn("ses_acp_9", "Hi"))
    assert get_session(client, headers, acp_session)["session_metadata"]["external_session_protocol"] == "acp"

    corrupted = [{
        "type": "error", "content": "session not found", "error_type": "SessionNotFound",
        "session_corrupted": True, "session_id": "ses_acp_9", "metadata": dict(ACP),
    }]
    _turn(client, headers, acp_session, "Again", corrupted)

    metadata = get_session(client, headers, acp_session)["session_metadata"]
    assert "external_session_id" not in metadata
    assert "external_session_protocol" not in metadata


class _PerCallStub(StubAgentEnvConnector):
    """Yields a different event list on each stream_chat call."""

    def __init__(self, per_call: list[list[dict]], command_events: list[dict]):
        super().__init__(command_events=command_events)
        self._per_call = per_call

    async def stream_chat(self, base_url, auth_headers, payload):
        self.stream_calls.append({"base_url": base_url, "payload": payload})
        for event in self._per_call[len(self.stream_calls) - 1]:
            yield event


def test_later_llm_batch_resumes_the_id_an_earlier_batch_stored(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    One processing run with LLM → command → LLM batches on a 1.x-origin session:
      1. Batch 1 sends the unmarked id and is reset to a new ACP id
      2. Batch 2 sends the new id with session_protocol="acp" (re-read from
         the session row), so the engine resumes instead of resetting again
      3. Exactly one notice row
    """
    headers = superuser_token_headers
    adapter = EnvironmentTestAdapter()
    adapter.workspace_files = {
        "docs/CLI_COMMANDS.yaml": (
            b"commands:\n"
            b"  - name: check\n"
            b"    command: uv run /app/workspace/scripts/check.py\n"
            b"    description: Run the check script\n"
        ),
    }
    patch_environment_adapter.get_adapter = lambda env: adapter

    session_id = _new_session(client, headers)
    client.get(f"{settings.API_V1_STR}/sessions/{session_id}/commands", headers=headers)
    drain_tasks()
    _turn(client, headers, session_id, "Hello", _unmarked_turn("ses_from_1x", "Hi"))

    stub = _PerCallStub(
        per_call=[
            [
                _reset("ses_new_2x", "ses_from_1x"),
                {"type": "assistant", "content": "Fresh start", "session_id": "ses_new_2x", "metadata": dict(ACP)},
                {"type": "done", "content": "", "session_id": "ses_new_2x", "metadata": dict(ACP)},
            ],
            _opencode2_turn("ses_new_2x", "Resumed", created=False),
        ],
        command_events=build_command_stream_events(
            exec_id=str(uuid.uuid4()),
            command="uv run /app/workspace/scripts/check.py",
            stdout_lines=["ok\n"],
            exit_code=0,
            duration_seconds=0.1,
        ),
    )
    with patch(_CONNECTOR, stub):
        send_message(client, headers, session_id, content="Continue")
        send_message(client, headers, session_id, content="/run:check")
        send_message(client, headers, session_id, content="And more")
        drain_tasks()

    assert len(stub.stream_command_calls) == 1
    assert len(stub.stream_calls) == 2
    first, second = (call["payload"] for call in stub.stream_calls)
    assert first["session_id"] == "ses_from_1x"
    assert first["session_protocol"] is None
    assert second["session_id"] == "ses_new_2x"
    assert second["session_protocol"] == "acp"
    assert len(_notices(client, headers, session_id)) == 1
