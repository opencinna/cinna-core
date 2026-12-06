"""
Role gate for `configuration.mode == "building"` on `/a2a/{agent_id}/` with a user login JWT.

Scenarios:
  1. Owner with the non-developer `agent-user` role -> JSON-RPC -32004 on
     SendMessage and SendStreamingMessage (v1.0) and message/send (v0.3 path).
  2. Allowed owner (superuser counts as developer) gets a NEW building-mode session.
"""
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.config import settings
from tests.stubs.agent_env_stub import StubAgentEnvConnector
from tests.utils.a2a import parse_sse_events
from tests.utils.agent import create_agent_via_api, enable_a2a, get_agent
from tests.utils.ai_credential import create_random_ai_credential
from tests.utils.background_tasks import drain_tasks
from tests.utils.user import create_random_user_with_headers

_DENIED = "User is not allowed to use 'building' mode"


def _request(method: str, mode: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": "req-mode",
        "method": method,
        "params": {
            "message": {
                "role": "user",
                "parts": [{"text": "build something"}],
                "messageId": uuid.uuid4().hex,
            },
            "configuration": {"mode": mode},
        },
    }


def test_a2a_jwt_building_refused_for_agent_user_owner(
    client: TestClient,
    superuser_token_headers: dict,
) -> None:
    user, headers = create_random_user_with_headers(client)
    role_url = f"{settings.API_V1_STR}/users/{user['id']}/role"
    r = client.patch(role_url, headers=superuser_token_headers, json={"role": "agent-developer"})
    assert r.status_code == 200, r.text
    create_random_ai_credential(
        client, headers, credential_type="anthropic",
        api_key="sk-ant-api03-test-key", name="test-agent-cred", set_default=True,
    )
    agent = create_agent_via_api(client, headers, name="A2A agent-user owned")
    drain_tasks()
    agent = get_agent(client, headers, agent["id"])
    enable_a2a(client, headers, agent["id"])
    r = client.patch(role_url, headers=superuser_token_headers, json={"role": "agent-user"})
    assert r.status_code == 200, r.text

    base = f"{settings.API_V1_STR}/a2a/{agent['id']}/"
    v03 = f"{settings.API_V1_STR}/a2a/v0.3/{agent['id']}/"
    for url, method in (
        (base, "SendMessage"),
        (base, "SendStreamingMessage"),
        (v03, "message/send"),
        (v03, "message/stream"),
    ):
        resp = client.post(url, headers=headers, json=_request(method, "building"))
        assert resp.status_code == 200, resp.text
        err = resp.json()["error"]
        assert err["code"] == -32004, resp.text
        assert err["message"] == _DENIED

    r = client.get(f"{settings.API_V1_STR}/sessions/", headers=headers)
    assert [s for s in r.json()["data"] if s["agent_id"] == agent["id"]] == []


def test_a2a_jwt_building_creates_building_session_for_allowed_owner(
    client: TestClient,
    superuser_token_headers: dict,
) -> None:
    agent = create_agent_via_api(client, superuser_token_headers, name="A2A building agent")
    drain_tasks()
    agent = get_agent(client, superuser_token_headers, agent["id"])
    enable_a2a(client, superuser_token_headers, agent["id"])

    stub = StubAgentEnvConnector(response_text="Building reply.")
    with patch("app.services.sessions.message_service.agent_env_connector", stub):
        resp = client.post(
            f"{settings.API_V1_STR}/a2a/{agent['id']}/",
            headers=superuser_token_headers,
            json=_request("SendStreamingMessage", "building"),
        )
        drain_tasks()
    assert resp.status_code == 200, resp.text
    events = parse_sse_events(resp.text)
    task_id = next(
        (e["result"].get("id") or e["result"].get("taskId"))
        for e in events if e.get("result", {}).get("id") or e.get("result", {}).get("taskId")
    )

    r = client.get(f"{settings.API_V1_STR}/sessions/{task_id}", headers=superuser_token_headers)
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "building"
