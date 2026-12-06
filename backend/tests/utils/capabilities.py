"""Capability discovery (docs/plans/capability_discovery_plan.md): HTTP wrappers.

    GET    /capabilities/search, /capabilities/resolve      — user token
    GET    /capabilities/proposals?session_id=, /{id}       — owner only
    POST   /capabilities/proposals/{id}/<action>            — install, dismiss, retry,
                                                              skip-signin, refresh, undo
    POST   /capabilities/proposals/{id}/act                 — {action, remember_source?} (P2)
    GET    /capabilities/trusted-sources, DELETE /{id}
    POST   /agent/capabilities/search, /propose             — env token, always HTTP 200

``capability_world`` builds the usual cast: a developer who owns an agent with
an environment, an env token for that agent (``create_env_with_token``, the
documented DB seam) and a session in the requested mode.
"""
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from tests.stubs.agent_env_stub import StubAgentEnvConnector
from tests.utils.agent_env import create_env_with_token
from tests.utils.background_tasks import drain_tasks
from tests.utils.llm_plugin import (
    claude_repo,
    create_marketplace,
    stubbed_plugin_fetch,
    sync_marketplace,
)
from tests.utils.server_config import SERVER_CONFIG_URL
from tests.utils.session import create_session_via_api
from tests.utils.skill_catalog import make_agent_with_env, make_developer

API = settings.API_V1_STR
CAPABILITIES = f"{API}/capabilities"
AGENT_CAPABILITIES = f"{API}/agent/capabilities"
AGENT_ENV_PATCH = "app.services.sessions.message_service.agent_env_connector"
CONTINUATION_PREFIX = "[Cinna] "


@dataclass
class CapabilityWorld:
    owner_id: str
    headers: dict[str, str]
    agent_id: str
    env_id: str
    env_headers: dict[str, str]
    session_id: str


def capability_world(
    client: TestClient,
    db: Session,
    superuser_headers: dict[str, str],
    *,
    mode: str = "building",
) -> CapabilityWorld:
    user, headers = make_developer(client, superuser_headers)
    agent_id, env_id = make_agent_with_env(client, headers, f"cap-{uuid.uuid4().hex[:8]}")
    _, env_headers = create_env_with_token(db, agent_id=agent_id, owner_id=user["id"])
    chat = create_session_via_api(client, headers, agent_id, mode=mode)
    return CapabilityWorld(
        owner_id=user["id"],
        headers=headers,
        agent_id=agent_id,
        env_id=env_id,
        env_headers=env_headers,
        session_id=chat["id"],
    )


def new_session(client: TestClient, world: CapabilityWorld, mode: str = "building") -> str:
    return create_session_via_api(client, world.headers, world.agent_id, mode=mode)["id"]


# ── Sources ──────────────────────────────────────────────────────────────


def plugin_files(name: str, *, extra: dict | None = None) -> dict[str, str]:
    """A local claude plugin with one command (so it has components)."""
    return {f"plugins/{name}/commands/go.md": "# go\n", **(extra or {})}


def plugin_marketplace(
    client: TestClient,
    superuser_headers: dict[str, str],
    plugins: dict[str, dict],
    files: dict[str, str],
    *,
    public_discovery: bool = True,
    commit_hash: str = "abc123def456",
    market_id: str | None = None,
) -> dict:
    """A claude marketplace synced against local plugin trees.

    ``plugins`` maps a plugin name to extra marketplace.json fields
    (``description``, ``keywords``, ``category``…). Returns the marketplace row.
    Pass ``market_id`` to re-sync an existing marketplace.
    """
    if market_id is None:
        market = create_marketplace(
            client,
            superuser_headers,
            url=f"https://github.com/example/cap-{uuid.uuid4().hex[:8]}.git",
            public_discovery=public_discovery,
        )
        market_id = market["id"]
    entries = [
        {"name": name, "description": f"{name} plugin", "source": f"./plugins/{name}", **fields}
        for name, fields in plugins.items()
    ]
    with stubbed_plugin_fetch({}):
        synced = sync_marketplace(
            client,
            superuser_headers,
            market_id,
            populate=claude_repo(entries, files, name=f"cap-market-{uuid.uuid4().hex[:6]}"),
            commit_hash=commit_hash,
        )
    return synced


def set_agent_proposals(
    client: TestClient, superuser_headers: dict[str, str], value: str, **flags
) -> dict:
    r = client.put(
        SERVER_CONFIG_URL,
        headers=superuser_headers,
        json={"addons_agent_proposals": value, **flags},
    )
    assert r.status_code == 200, r.text
    return r.json()


# ── User routes ──────────────────────────────────────────────────────────


def search_capabilities(
    client: TestClient,
    headers: dict[str, str],
    *,
    expected_status: int = 200,
    **params,
) -> dict:
    r = client.get(f"{CAPABILITIES}/search", headers=headers, params=params)
    assert r.status_code == expected_status, (
        f"capability search: expected {expected_status}, got {r.status_code}: {r.text}"
    )
    return r.json()


def search_refs(payload: dict) -> list[str]:
    return [row["ref"] for row in payload["data"]]


def row_named(payload: dict, name: str) -> dict | None:
    return next((row for row in payload["data"] if row["name"] == name), None)


def list_proposals(client: TestClient, headers: dict[str, str], session_id: str) -> dict:
    r = client.get(f"{CAPABILITIES}/proposals", headers=headers, params={"session_id": session_id})
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["count"] == len(payload["data"])
    return payload


def get_proposal(client: TestClient, headers: dict[str, str], proposal_id: str) -> dict:
    r = client.get(f"{CAPABILITIES}/proposals/{proposal_id}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def act_on_proposal(
    client: TestClient,
    headers: dict[str, str],
    proposal_id: str,
    action: str,
    *,
    remember_source: str | None = None,
    expected_status: int = 202,
):
    """POST ``/capabilities/proposals/{id}/act {action, remember_source?}``; returns the response."""
    body: dict = {"action": action}
    if remember_source is not None:
        body["remember_source"] = remember_source
    r = client.post(f"{CAPABILITIES}/proposals/{proposal_id}/act", headers=headers, json=body)
    assert r.status_code == expected_status, (
        f"act {action}: expected {expected_status}, got {r.status_code}: {r.text}"
    )
    return r


def proposal_action(
    client: TestClient,
    headers: dict[str, str],
    proposal_id: str,
    action: str,
    *,
    json: dict | None = None,
    expected_status: int | None = None,
):
    """POST ``/capabilities/proposals/{id}/{action}``; returns the response.

    Without ``expected_status`` an install expects 202 and the rest 200.
    """
    r = client.post(f"{CAPABILITIES}/proposals/{proposal_id}/{action}", headers=headers, json=json)
    want = expected_status if expected_status is not None else (202 if action == "install" else 200)
    assert r.status_code == want, f"{action}: expected {want}, got {r.status_code}: {r.text}"
    return r


def list_trusted_sources(client: TestClient, headers: dict[str, str], **params) -> dict:
    """GET ``/capabilities/trusted-sources``; ``params``: ``agent_id``,
    ``local_agent_id``, ``include_local_agents``."""
    r = client.get(f"{CAPABILITIES}/trusted-sources", headers=headers, params=params)
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["count"] == len(payload["data"])
    return payload


# ── Agent (env) routes ───────────────────────────────────────────────────


def agent_search(client: TestClient, world: CapabilityWorld, q: str, *, session_id: str | None = None, **extra) -> dict:
    r = client.post(
        f"{AGENT_CAPABILITIES}/search",
        headers=world.env_headers,
        json={"session_id": session_id or world.session_id, "q": q, **extra},
    )
    assert r.status_code == 200, r.text
    assert r.headers["Cache-Control"] == "no-store"
    return r.json()


def agent_propose(
    client: TestClient,
    world: CapabilityWorld,
    ref: str,
    reason: str = "The task needs it.",
    *,
    session_id: str | None = None,
    brief: str | None = None,
) -> dict:
    """The agent's propose tool; ``brief`` is sent only when given (own_agent rows)."""
    body: dict = {"session_id": session_id or world.session_id, "ref": ref, "reason": reason}
    if brief is not None:
        body["brief"] = brief
    r = client.post(f"{AGENT_CAPABILITIES}/propose", headers=world.env_headers, json=body)
    assert r.status_code == 200, r.text
    assert r.headers["Cache-Control"] == "no-store"
    return r.json()


# ── Streams and events ───────────────────────────────────────────────────


@contextmanager
def agent_stub(connector=None) -> Iterator:
    """Patch the agent-env connector so a continuation stream never leaves the test."""
    stub = connector or StubAgentEnvConnector(response_text="Continuing.")
    with patch(AGENT_ENV_PATCH, stub):
        yield stub


def drain_with_stub(connector=None):
    """``drain_tasks()`` with the agent-env connector stubbed; returns the stub."""
    with agent_stub(connector) as stub:
        drain_tasks()
    return stub


@contextmanager
def recorded_proposal_events() -> Iterator:
    """Record ``capability_proposal_updated`` metas; every event still dispatches.

    Yields ``events() -> [meta.proposal]`` in emit order.
    """
    from app.services.events.event_service import event_service

    mock = AsyncMock(wraps=event_service.emit_event)
    with patch.object(event_service, "emit_event", mock):

        def events() -> list[dict]:
            out = []
            for call in mock.call_args_list:
                kind = call.kwargs.get("event_type")
                kind = getattr(kind, "value", kind)
                if kind == "capability_proposal_updated":
                    out.append(call.kwargs["meta"]["proposal"])
            return out

        yield events


def continuation_messages(messages: list[dict]) -> list[dict]:
    return [
        m for m in messages
        if m["role"] == "user" and (m.get("message_metadata") or {}).get("system_notice")
    ]


# ── Agent rows (P2 §2) ───────────────────────────────────────────────────


def create_a2a_connector(
    client: TestClient,
    headers: dict[str, str],
    agent_id: str,
    *,
    allowed_user_ids: list[str] | None = None,
) -> dict:
    """An active agent2agent MCP connector on ``agent_id`` (a ``discoverable_agent``
    for every user in ``allowed_user_ids``)."""
    r = client.post(
        f"{API}/agents/{agent_id}/mcp-connectors",
        headers=headers,
        json={
            "name": f"a2a-{uuid.uuid4().hex[:6]}",
            "mode": "conversation",
            "is_agent_to_agent": True,
            "allow_token_access": True,
            "allowed_user_ids": allowed_user_ids or [],
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def publish_catalog_agent(client: TestClient, headers: dict[str, str], name: str) -> str:
    """A new agent published as a public, listed cloud bundle; returns its ``bundle_id``."""
    from tests.utils.bundle import publish_bundle_and_make_public

    agent_id, _ = make_agent_with_env(client, headers, name)
    publish_bundle_and_make_public(client, headers, agent_id)
    r = client.get(f"{API}/agents/{agent_id}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["bundle_id"]
