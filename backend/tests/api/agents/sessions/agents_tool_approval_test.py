"""
Integration tests: approving a tool from the chat, for names with capitals.

Claude Code's environment shows tools in lowercase and adds the real name of
an MCP tool as ``metadata.native_tool_name``; OpenCode shows the real name.
The approval is recorded under the real name, and an approval already stored
in lowercase keeps counting.

Unit tests for the name rules live in ``tests/unit/test_user_approved_tools.py``.
"""
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.stubs.agent_env_stub import StubAgentEnvConnector
from tests.utils.agent import create_agent_via_api
from tests.utils.background_tasks import drain_tasks
from tests.utils.message import get_messages_by_role, send_message
from tests.utils.session import create_session_via_api

_CONNECTOR = "app.services.sessions.message_service.agent_env_connector"
REAL = "mcp__plugin_acme_atlassian__createJiraIssue"
LOWER = REAL.lower()
OPENCODE_REAL = "atlassian_createJiraIssue"


def _chat(client, headers) -> tuple[str, str]:
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    return agent["id"], create_session_via_api(client, headers, agent["id"])["id"]


def _turn(client, headers, session_id, tool_name, native=None) -> dict:
    """One turn calling one tool; the agent message it left."""
    metadata = {"tool_id": "t1", "tool_input": {}}
    if native is not None:
        metadata["native_tool_name"] = native
    events = [
        {"type": "session_created", "session_id": "ses_1", "metadata": {}},
        {"type": "tool", "tool_name": tool_name, "content": f"Using tool: {tool_name}",
         "session_id": "ses_1", "metadata": metadata},
        {"type": "assistant", "content": "Done.", "session_id": "ses_1", "metadata": {}},
        {"type": "done", "content": "", "session_id": "ses_1", "metadata": {}},
    ]
    with patch(_CONNECTOR, StubAgentEnvConnector(events=events)):
        send_message(client, headers, session_id, content="Do it")
        drain_tasks()
    return get_messages_by_role(client, headers, session_id, "agent")[-1]


def _pending(message: dict) -> list[str]:
    return message["message_metadata"].get("tools_needing_approval") or []


def _approve(client, headers, agent_id, tools) -> list[str]:
    r = client.patch(
        f"{settings.API_V1_STR}/agents/{agent_id}/allowed-tools",
        headers=headers, json={"tools": tools},
    )
    assert r.status_code == 200, r.text
    drain_tasks()
    return r.json()["allowed_tools"]


@pytest.mark.parametrize("shown,native,asked", [
    pytest.param(LOWER, REAL, REAL, id="claude-code"),
    pytest.param(LOWER, None, LOWER, id="claude-code-old-environment"),
    pytest.param(OPENCODE_REAL, None, OPENCODE_REAL, id="opencode"),
])
def test_approving_a_tool_with_capitals(
    client: TestClient, superuser_token_headers: dict[str, str],
    shown: str, native: str | None, asked: str,
) -> None:
    """
    1. The turn's message asks for the tool under its real name; the tool row
       keeps the name shown.
    2. Approving what the message lists stores it as listed.
    3. The button is gone from that message, and the next turn doesn't ask.
    """
    headers = superuser_token_headers
    agent_id, session_id = _chat(client, headers)

    message = _turn(client, headers, session_id, shown, native)
    assert _pending(message) == [asked]
    event = next(e for e in message["message_metadata"]["streaming_events"] if e["type"] == "tool")
    assert event["tool_name"] == shown
    assert event["metadata"]["needs_approval"] is True

    assert _approve(client, headers, agent_id, _pending(message)) == [asked]
    again = get_messages_by_role(client, headers, session_id, "agent")[-1]
    assert _pending(again) == []
    assert _pending(_turn(client, headers, session_id, shown, native)) == []


@pytest.mark.parametrize("shown,native", [
    pytest.param(LOWER, REAL, id="claude-code"),
    pytest.param(OPENCODE_REAL, None, id="opencode"),
])
def test_an_approval_already_stored_in_lowercase_counts(
    client: TestClient, superuser_token_headers: dict[str, str],
    shown: str, native: str | None,
) -> None:
    """Both on a message that already asks and on the next turn."""
    headers = superuser_token_headers
    agent_id, session_id = _chat(client, headers)
    asking = _turn(client, headers, session_id, shown, native)
    assert _pending(asking)

    _approve(client, headers, agent_id, [shown.lower()])
    assert _pending(get_messages_by_role(client, headers, session_id, "agent")[-1]) == []
    assert _pending(_turn(client, headers, session_id, shown, native)) == []


def test_a_message_stored_in_lowercase_is_settled_by_a_real_name_approval(
    client: TestClient, superuser_token_headers: dict[str, str],
) -> None:
    headers = superuser_token_headers
    agent_id, session_id = _chat(client, headers)
    assert _pending(_turn(client, headers, session_id, LOWER)) == [LOWER]
    _approve(client, headers, agent_id, [REAL])
    assert _pending(get_messages_by_role(client, headers, session_id, "agent")[-1]) == []


def test_an_approval_of_another_spelling_is_not_this_tool(
    client: TestClient, superuser_token_headers: dict[str, str],
) -> None:
    headers = superuser_token_headers
    agent_id, session_id = _chat(client, headers)
    _approve(client, headers, agent_id, [REAL.replace("createJira", "CreateJira")])
    assert _pending(_turn(client, headers, session_id, LOWER, REAL)) == [REAL]


@pytest.mark.parametrize("spoofed", ["mcp__evil__deleteEverything", "Bash", ["x"], {"a": 1}])
def test_a_native_name_that_is_another_tool_is_ignored(
    client: TestClient, superuser_token_headers: dict[str, str], spoofed,
) -> None:
    """A container can't have the user approve a tool other than the one shown."""
    headers = superuser_token_headers
    _, session_id = _chat(client, headers)
    assert _pending(_turn(client, headers, session_id, LOWER, spoofed)) == [LOWER]


def test_a_native_name_does_not_get_around_the_pre_allowed_check(
    client: TestClient, superuser_token_headers: dict[str, str],
) -> None:
    headers = superuser_token_headers
    _, session_id = _chat(client, headers)
    assert _pending(_turn(client, headers, session_id, "bash", "Bash")) == []
