"""
Integration tests: per-turn usage metadata is kept on the chat rows
(core-engine-upgrade plan §5, E6).

Both env-core adapters put one metadata shape on every DONE, ERROR and
INTERRUPTED event (``usage``, ``cost_usd``, ``cost_source``, ``model``,
``engine``, ``engine_version``, ``image_version``, ``duration_ms``,
``num_turns``). The backend forwards those keys to the top level of the agent
message's ``message_metadata`` — on a finished turn, an interrupted one, and
an errored one. Exactly one row per turn carries them: on an errored turn
that is the agent row already written (sealed with them), else the system
error row.

How the adapters build the keys is covered in
``tests/unit/test_turn_usage_metadata.py``,
``tests/unit/test_claude_code_event_transformer.py::TestTurnUsageMetadata`` and
``tests/unit/test_opencode_acp_client.py::TestTurnMetadata``.
"""
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests.stubs.agent_env_stub import StubAgentEnvConnector
from tests.utils.agent import create_agent_via_api
from tests.utils.background_tasks import drain_tasks
from tests.utils.message import get_messages_by_role, list_messages, send_message
from tests.utils.session import create_session_via_api

_CONNECTOR = "app.services.sessions.message_service.agent_env_connector"
SID = "ses_usage_1"


def _e6(**overrides) -> dict:
    meta = {
        "usage": {"input": 120, "output": 30, "cache_read": 50, "cache_write": 0, "reasoning": None},
        "cost_usd": 0.0042,
        "cost_source": "reported",
        "model": "openai/gpt-5.6-luna",
        "engine": "opencode",
        "engine_version": "2.2.5",
        "image_version": "2.0.0",
        "duration_ms": 1830,
        "num_turns": None,
    }
    meta.update(overrides)
    return meta


E6_KEYS = set(_e6())


def _session(client, headers) -> str:
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    return create_session_via_api(client, headers, agent["id"])["id"]


def _turn(client, headers, session_id, events) -> None:
    with patch(_CONNECTOR, StubAgentEnvConnector(events=events)):
        send_message(client, headers, session_id, content="Do the thing")
        drain_tasks()


def _assert_e6(metadata: dict, expected: dict) -> None:
    for key in E6_KEYS:
        assert key in metadata, key
        assert metadata[key] == expected[key], key


def test_usage_is_kept_on_a_finished_turn(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """DONE: the E6 keys land at the top level of the agent row, beside model."""
    headers = superuser_token_headers
    session_id = _session(client, headers)
    done_meta = {**_e6(), "stop_reason": "end_turn", "session_protocol": "acp"}

    _turn(client, headers, session_id, [
        {"type": "session_created", "session_id": SID, "metadata": {"session_protocol": "acp"}},
        {"type": "assistant", "content": "All done.", "session_id": SID, "metadata": {"session_protocol": "acp"}},
        {"type": "done", "content": "", "session_id": SID, "metadata": done_meta},
    ])

    agent_rows = get_messages_by_role(client, headers, session_id, "agent")
    assert len(agent_rows) == 1
    _assert_e6(agent_rows[0]["message_metadata"], _e6())


def test_usage_is_kept_on_an_interrupted_turn(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """INTERRUPTED: the keys arrive on the event that leaves the stream loop."""
    headers = superuser_token_headers
    session_id = _session(client, headers)
    interrupted_meta = _e6(usage={"input": None, "output": None, "cache_read": None,
                                  "cache_write": None, "reasoning": None}, cost_usd=None, cost_source=None)

    _turn(client, headers, session_id, [
        {"type": "session_created", "session_id": SID, "metadata": {}},
        {"type": "assistant", "content": "Working on it", "session_id": SID, "metadata": {}},
        {"type": "interrupted", "content": "Message interrupted by user", "session_id": SID,
         "metadata": {**interrupted_meta, "reason": "interrupt_requested"}},
    ])

    agent_rows = get_messages_by_role(client, headers, session_id, "agent")
    assert len(agent_rows) == 1
    _assert_e6(agent_rows[0]["message_metadata"], interrupted_meta)


def test_usage_is_kept_on_an_errored_turn(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """
    ERROR after the agent started answering:
      1. The system error row carries error_type but no E6 keys
      2. The agent row written so far is sealed with the E6 keys (the
         turn's single usage carrier, so telemetry never counts it twice)
    """
    headers = superuser_token_headers
    session_id = _session(client, headers)
    error_meta = _e6(engine="claude-code", engine_version="2.1.318", model="claude-haiku-5-5", num_turns=2)

    _turn(client, headers, session_id, [
        {"type": "session_created", "session_id": SID, "metadata": {}},
        {"type": "assistant", "content": "Partial answer\n", "session_id": SID, "metadata": {}},
        {"type": "error", "content": "Invalid API key", "error_type": "AuthError",
         "session_id": SID, "metadata": error_meta},
    ])

    system_errors = [
        m for m in list_messages(client, headers, session_id)
        if m["role"] == "system" and m.get("status") == "error"
    ]
    assert len(system_errors) == 1
    assert system_errors[0]["message_metadata"]["error_type"] == "AuthError"
    assert not E6_KEYS & set(system_errors[0]["message_metadata"])

    agent_rows = get_messages_by_role(client, headers, session_id, "agent")
    assert len(agent_rows) == 1
    sealed = agent_rows[0]["message_metadata"]
    assert sealed.get("streaming_in_progress") is False
    _assert_e6(sealed, error_meta)


def test_error_before_any_answer_keeps_usage_on_the_system_row(
    client: TestClient,
    superuser_token_headers: dict[str, str],
) -> None:
    """No agent row: the system error row alone carries the keys."""
    headers = superuser_token_headers
    session_id = _session(client, headers)
    error_meta = _e6(usage={"input": None, "output": None, "cache_read": None,
                            "cache_write": None, "reasoning": None}, cost_usd=None, cost_source=None)

    _turn(client, headers, session_id, [
        {"type": "error", "content": "OpenCode engine exited unexpectedly", "error_type": "OpenCodeExited",
         "metadata": error_meta},
    ])

    assert get_messages_by_role(client, headers, session_id, "agent") == []
    system_errors = [
        m for m in list_messages(client, headers, session_id)
        if m["role"] == "system" and m.get("status") == "error"
    ]
    assert len(system_errors) == 1
    _assert_e6(system_errors[0]["message_metadata"], error_meta)
