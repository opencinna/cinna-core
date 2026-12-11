"""Signing in to the MCP servers of an agent's plugins (plugin-requirements-cloud §5.2-5.3).

``GET /agents/{id}/plugin-needs`` lists a plugin's declared MCP servers;
``POST/DELETE .../mcp/{server}/sign-in`` signs the owner in and out. The servers
are fakes (``tests/utils/fake_mcp.py``).

Scenarios:
  1. Every row of the plan's table; a server is asked once, and again when due
  2. Off: no rows, no request, no sign-in
  3. A slow or failing server doesn't hold up the checklist
  4. Sign in, for all the owner's agents; sign out; deleting the credential
  5. Who may: not a superuser, not another user's browser, not another server
  6. The sign-in's credential never leaves its owner
  7. Servers Cinna refuses: http, another server's description, no registration
  8. Discovery: the 401's hint, under a path, OpenID, core's own connectors
  9. The token: refreshed once, stored, kept through outages, dropped when dead
 10. Nothing secret in a log or an answer
"""
import asyncio
import json
import logging
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlmodel import Session, col, select

from app.core import security
from app.core import db as core_db
from app.core.config import settings
from app.models import Credential, PluginMcpConnection
from app.services.credentials.credentials_service import CredentialsService
from app.services.mcp_providers import mcp_oauth_http
from app.services.mcp_providers.mcp_provider_oauth_service import (
    MCPProviderOAuthService,
)
from app.services.plugins import plugin_mcp_service, plugin_mcp_tokens
from app.services.plugins.plugin_mcp_tokens import (
    PluginMcpAccess,
    PluginMcpSignInNeeded,
    PluginMcpTokenService,
    PluginMcpUnavailable,
)
from tests.utils.agent import create_agent_via_api
from tests.utils.ai_credential import create_random_ai_credential
from tests.utils.background_tasks import drain_tasks
from tests.utils.fake_mcp import SECRET, FakeMcp, fake_mcp, finish_sign_in
from tests.utils.plugin_needs import (
    checked,
    error,
    get_needs,
    install,
    needs_manifest,
    needs_url,
    sync_needs_plugin,
)
from tests.utils.run_gate import close_gate
from tests.utils.user import create_random_user_with_headers, promote_to_developer

API = settings.API_V1_STR
URL = "https://mcp.acme.test/v1/mcp"
ISSUER = "https://auth.acme.test"


@pytest.fixture
def mcp(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeMcp]:
    with fake_mcp(monkeypatch) as fake:
        yield fake


@pytest.fixture
def synced(monkeypatch: pytest.MonkeyPatch) -> list[tuple[uuid.UUID, str]]:
    """The syncs of a user's agents that were asked for."""
    asked: list[tuple[uuid.UUID, str]] = []
    monkeypatch.setattr(
        plugin_mcp_service,
        "_sync_agents_later",
        lambda user_id, url: asked.append((user_id, url)),
    )
    return asked


def _owner(client: TestClient, su: dict[str, str]) -> tuple[dict, dict[str, str]]:
    user, headers = create_random_user_with_headers(client)
    promote_to_developer(client, su, user["id"])
    create_random_ai_credential(client, headers, set_default=True)
    return user, headers


def _agent(client: TestClient, headers: dict[str, str]) -> str:
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    return agent["id"]


def _plugin(
    client: TestClient, su: dict[str, str], name: str, servers: dict[str, dict]
) -> dict:
    manifest = needs_manifest(mcp=[{"server": s, "description": f"About {s}"} for s in servers])
    _, plugin = sync_needs_plugin(client, su, name, manifest, mcp_servers=servers)
    return plugin


def _rows(payload: dict) -> dict[str, dict]:
    return {r["server"]: r for plugin in payload["plugins"] for r in plugin["mcp"]}


def _sign_in(
    client: TestClient, headers: dict[str, str], agent_id: str, link_id: str, server: str = "acme"
) -> httpx.Response:
    return checked(
        client.post(needs_url(agent_id, link_id, "mcp", server, "sign-in"), headers=headers)
    )


def _sign_out(
    client: TestClient, headers: dict[str, str], agent_id: str, link_id: str, server: str = "acme"
) -> httpx.Response:
    return client.delete(needs_url(agent_id, link_id, "mcp", server, "sign-in"), headers=headers)


def _setup(
    client: TestClient, su: dict[str, str], *, url: str = URL
) -> tuple[dict, dict[str, str], str, str]:
    """An owner with one agent with a plugin that needs ``acme`` at ``url``."""
    user, headers = _owner(client, su)
    plugin = _plugin(
        client, su, f"mcp-{uuid.uuid4().hex[:6]}", {"acme": {"type": "http", "url": url}}
    )
    agent_id = _agent(client, headers)
    link_id = install(client, headers, agent_id, plugin["id"])["plugin_link"]["id"]
    return {**user, "plugin_id": plugin["id"]}, headers, agent_id, link_id


def _signed_in(
    client: TestClient, su: dict[str, str], mcp: FakeMcp
) -> tuple[dict, dict[str, str], str, str, str]:
    """:func:`_setup`, signed in; the credential's id last."""
    mcp.oauth_server(URL, issuer=ISSUER)
    user, headers, agent_id, link_id = _setup(client, su)
    get_needs(client, headers, agent_id)
    r = _sign_in(client, headers, agent_id, link_id)
    assert r.status_code == 200, r.text
    r2 = finish_sign_in(client, headers, mcp.consent(r.json()["authorize_url"]))
    assert r2.status_code == 200, r2.text
    return user, headers, agent_id, link_id, r.json()["credential_id"]


def _connection(db: Session, user_id: str, url: str = URL) -> PluginMcpConnection:
    db.expire_all()
    row = db.exec(
        select(PluginMcpConnection).where(
            PluginMcpConnection.user_id == uuid.UUID(user_id),
            PluginMcpConnection.server_url == url,
        )
    ).one()
    return row


def _data(db: Session, credential_id: str) -> dict:
    db.expire_all()
    credential = db.get(Credential, uuid.UUID(credential_id))
    assert credential is not None
    return json.loads(security.decrypt_field(credential.encrypted_data))


def _edit(db: Session, credential_id: str, **values: object) -> None:
    data = {**_data(db, credential_id), **values}
    credential = db.get(Credential, uuid.UUID(credential_id))
    assert credential is not None
    credential.encrypted_data = security.encrypt_field(json.dumps(data))
    db.add(credential)
    db.commit()


# ── 1-3. The checklist ───────────────────────────────────────────────────────


def test_every_row_of_the_table(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session, mcp: FakeMcp
) -> None:
    """
    1. Two owner reads: statuses, hosts; each candidate server asked exactly once
    2. A superuser sees names only, and doesn't make Cinna ask
    3. Ten minutes later the unclear ones are asked again, not the others
    4. POST for a server Cinna doesn't manage → 409; unknown one → 404
    """
    su = superuser_token_headers

    def http(host: str, **extra: object) -> dict:
        return {"type": "http", "url": f"https://{host}.test/mcp", **extra}

    servers = {
        "local": {"command": "node", "args": ["x.js"]},
        "template": {"type": "http", "url": "https://${TENANT}.test/mcp"},
        "bearer": http("bearer", headers={"Authorization": "Bearer ${T}"}),
        "literal": http("literal", headers={"X-Plain": "1"}),
        "sse": {"type": "sse", "url": "https://sse.test/sse", "oauth": {"clientId": "x"}},
        "open": http("open"),
        "oauth": http("oauth"),
        "noas": http("noas"),
        "broken": http("broken"),
        "declared": http("declared", oauth={"clientId": "x"}),
    }
    mcp.respond("POST", "https://open.test/mcp", 200, json={})
    mcp.oauth_server("https://oauth.test/mcp", issuer=ISSUER)
    mcp.respond("POST", "https://noas.test/mcp", 401)
    mcp.respond("POST", "https://broken.test/mcp", 500, text=f"{SECRET}-body")

    user, h = _owner(client, su)
    plugin = _plugin(client, su, "mcp-table", servers)
    agent_id = _agent(client, h)
    link_id = install(client, h, agent_id, plugin["id"])["plugin_link"]["id"]

    for _ in range(2):
        payload = get_needs(client, h, agent_id)
        rows = _rows(payload)
        ready = {"status": "ready", "message": None, "sign_in_host": None}
        for name in ("local", "template", "bearer", "literal", "open", "noas", "broken"):
            assert rows[name] == {"server": name, "description": f"About {name}", **ready}, name
        assert rows["sse"]["status"] == "ready"
        assert rows["sse"]["message"] == "Cinna can't sign in to this server from the cloud yet."
        assert rows["sse"]["sign_in_host"] is None
        for name in ("oauth", "declared"):
            assert rows[name]["status"] == "needs_sign_in"
            assert rows[name]["sign_in_host"] == f"{name}.test"
        assert payload["plugins"][0]["ready"] is False
        for name in ("open", "oauth", "noas", "broken"):
            assert mcp.count(f"POST https://{name}.test") == 1, name
        for name in ("declared", "bearer", "literal", "sse"):
            assert mcp.count(f"https://{name}.test") == 0, name

    calls = len(mcp.calls)
    for row in _rows(get_needs(client, su, agent_id)).values():
        assert (row["status"], row["message"], row["sign_in_host"]) == ("unknown", None, None)
    assert len(mcp.calls) == calls

    db.expire_all()
    for connection in db.exec(select(PluginMcpConnection)).all():
        connection.probed_at = datetime.now(UTC) - timedelta(minutes=11)
        db.add(connection)
    db.commit()
    get_needs(client, h, agent_id)
    asked = {n: mcp.count(f"POST https://{n}.test/mcp") for n in ("open", "oauth", "noas", "broken")}
    assert asked == {"open": 1, "oauth": 1, "noas": 2, "broken": 2}

    for name in ("local", "bearer", "sse", "open", "noas"):
        assert error(_sign_in(client, h, agent_id, link_id, name)) == (409, "not_needed")
    assert error(_sign_in(client, h, agent_id, link_id, "nope")) == (404, "unknown_server")


def test_off(
    client: TestClient, superuser_token_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert type(settings).model_fields["PLUGIN_MCP_ENABLED"].default is False
    with fake_mcp(monkeypatch, enabled=False) as mcp:
        mcp.oauth_server(URL, issuer=ISSUER)
        _, h, agent_id, link_id = _setup(client, superuser_token_headers)
        assert get_needs(client, h, agent_id)["plugins"] == []
        assert error(_sign_in(client, h, agent_id, link_id)) == (409, "not_needed")
        assert mcp.calls == []


def test_a_slow_server_does_not_hold_up_the_checklist(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    mcp: FakeMcp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nor is a connection held, nor is it asked again by the next reads."""
    async def slow(request: httpx.Request) -> httpx.Response:
        mcp.calls.append(str(request.url))
        mcp.sessions_during_calls.add(mcp.open_sessions)
        await asyncio.sleep(30)
        return httpx.Response(200)

    monkeypatch.setattr("app.services.common.pinned_http.transport", httpx.MockTransport(slow))
    monkeypatch.setattr(plugin_mcp_service, "PROBE_WAIT_SECONDS", 0.2)
    _, h, agent_id, _ = _setup(client, superuser_token_headers)
    mcp.watch_sessions(monkeypatch)
    started = time.monotonic()
    for _ in range(3):
        assert _rows(get_needs(client, h, agent_id))["acme"]["status"] == "ready"
    assert time.monotonic() - started < 4
    assert mcp.calls == [URL]
    assert mcp.sessions_during_calls == {0}


def test_a_probe_reads_no_body(mcp: FakeMcp) -> None:
    """An MCP server may answer ``initialize`` with a stream that never ends."""
    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):  # type: ignore[no-untyped-def]
            while True:
                await asyncio.sleep(10)
                yield b": ping\n\n"

    mcp.routes[f"POST {URL}"] = lambda _: httpx.Response(200, stream=Endless())
    started = time.monotonic()
    assert asyncio.run(mcp_oauth_http.ask(URL)).kind == "open"
    assert time.monotonic() - started < 2


# ── 4. Signing in and out ────────────────────────────────────────────────────


def test_sign_in_counts_for_all_the_owners_agents(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    mcp: FakeMcp,
    synced: list[tuple[uuid.UUID, str]],
) -> None:
    """
    1. Needs a sign-in; POST answers the url, its host and the credential
    2. Starting twice keeps one credential (each start registers: nothing of it is
       kept until it is finished)
    3. Done: ``ready`` on this agent and on a second one; agents are synced
    4. Sign out on the second: both need it again, the credential is gone
    5. Signed out already: 204, nothing happens
    6. Signing in, then deleting the credential: signed out
    """
    su = superuser_token_headers
    mcp.oauth_server(URL, issuer=ISSUER)
    user, h, agent_id, link_id = _setup(client, su)
    second = _agent(client, h)
    second_link = install(client, h, second, user["plugin_id"])["plugin_link"]["id"]
    payload = get_needs(client, h, agent_id)
    assert _rows(payload)["acme"]["status"] == "needs_sign_in"
    assert payload["plugins"][0]["ready"] is False

    r = _sign_in(client, h, agent_id, link_id)
    assert r.status_code == 200, r.text
    started = r.json()
    assert set(started) == {
        "authorize_url", "sign_in_host", "server_host", "cross_site", "credential_id"
    }
    assert started["sign_in_host"] == "auth.acme.test"
    assert started["authorize_url"].startswith(f"{ISSUER}/authorize?")
    query = httpx.URL(started["authorize_url"]).params
    assert query["resource"] == URL and query["code_challenge_method"] == "S256"
    assert query["redirect_uri"] == settings.MCP_PROVIDER_OAUTH_REDIRECT_URI

    again = _sign_in(client, h, second, second_link).json()
    assert again["credential_id"] == started["credential_id"]
    assert len(mcp.registrations) == 2
    assert _rows(get_needs(client, h, agent_id))["acme"]["status"] == "needs_sign_in"
    assert synced == []

    r = finish_sign_in(client, h, mcp.consent(again["authorize_url"]))
    assert r.status_code == 200 and SECRET not in r.text
    for agent in (agent_id, second):
        payload = get_needs(client, h, agent)
        row = _rows(payload)["acme"]
        assert (row["status"], row["message"], row["sign_in_host"]) == (
            "ready", None, "mcp.acme.test",
        )
        assert payload["plugins"][0]["ready"] is True
        assert SECRET not in json.dumps(payload)
    assert synced == [(uuid.UUID(user["id"]), URL)]

    assert _sign_out(client, h, second, second_link).status_code == 204
    for agent in (agent_id, second):
        assert _rows(get_needs(client, h, agent))["acme"]["status"] == "needs_sign_in"
    assert client.get(f"{API}/credentials/{started['credential_id']}", headers=h).status_code == 404
    assert len(synced) == 2
    assert _sign_out(client, h, agent_id, link_id).status_code == 204
    assert len(synced) == 2

    started = _sign_in(client, h, agent_id, link_id).json()
    assert finish_sign_in(client, h, mcp.consent(started["authorize_url"])).status_code == 200
    assert _rows(get_needs(client, h, agent_id))["acme"]["status"] == "ready"
    r = client.delete(f"{API}/credentials/{started['credential_id']}", headers=h)
    assert r.status_code == 200, r.text
    assert _rows(get_needs(client, h, agent_id))["acme"]["status"] == "needs_sign_in"


def test_the_agents_to_sync_are_the_owners_with_that_server(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session, mcp: FakeMcp
) -> None:
    su = superuser_token_headers
    user, h, agent_id, _ = _setup(client, su)
    _agent(client, h)
    _setup(client, su)  # Another user, the same server.
    other = _agent(client, h)
    plugin = _plugin(client, su, "mcp-else", {"acme": {"type": "http", "url": f"{URL}/2"}})
    install(client, h, other, plugin["id"])
    found = plugin_mcp_service.agents_using(db, uuid.UUID(user["id"]), URL)
    assert found == [uuid.UUID(agent_id)]


# ── 5. Who may ───────────────────────────────────────────────────────────────


def test_only_the_owner_signs_in(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session, mcp: FakeMcp
) -> None:
    """
    1. A superuser → 403 ``owner_only``; a stranger can't see the agent
    2. Finished by somebody else: 401 / 403, and nothing is exchanged
    3. Answered by another server (``iss``) → 400; the right ``iss`` is fine
    4. ``closed_at``: an outsider's run shows on a managed server only
    """
    su = superuser_token_headers
    mcp.oauth_server(URL, issuer=ISSUER)
    _, h, agent_id, link_id = _setup(client, su)
    get_needs(client, h, agent_id)
    _, stranger = create_random_user_with_headers(client)
    for send in (_sign_in, _sign_out):
        assert error(send(client, su, agent_id, link_id)) == (403, "owner_only")
        assert send(client, stranger, agent_id, link_id).status_code in (403, 404)
    assert mcp.registrations == []

    answer = mcp.consent(_sign_in(client, h, agent_id, link_id).json()["authorize_url"])
    assert finish_sign_in(client, None, answer).status_code == 401
    assert finish_sign_in(client, stranger, answer).status_code == 403
    assert finish_sign_in(client, su, answer).status_code == 403
    r = finish_sign_in(client, h, {**answer, "iss": "https://evil.test"})
    assert r.status_code == 400
    assert mcp.token_forms == []
    answer = mcp.consent(_sign_in(client, h, agent_id, link_id).json()["authorize_url"])
    assert finish_sign_in(client, h, {**answer, "iss": ISSUER}).status_code == 200

    close_gate(agent_id)
    assert get_needs(client, h, agent_id)["github"]["closed_at"] is not None
    assert get_needs(client, su, agent_id)["github"]["closed_at"] is not None


def test_closed_at_is_not_shown_for_a_server_cinna_leaves_alone(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session, mcp: FakeMcp
) -> None:
    mcp.respond("POST", URL, 200, json={})
    _, h, agent_id, _ = _setup(client, superuser_token_headers)
    close_gate(agent_id)
    payload = get_needs(client, h, agent_id)
    assert _rows(payload)["acme"]["status"] == "ready"
    assert payload["github"]["closed_at"] is None


# ── 6. The credential stays with its owner ───────────────────────────────────


def test_the_sign_in_never_leaves_its_owner(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session, mcp: FakeMcp
) -> None:
    """Linking, sharing, pointing it elsewhere, matching it to a slot: all refused."""
    su = superuser_token_headers
    user, h, agent_id, _, credential_id = _signed_in(client, su, mcp)
    credential_url = f"{API}/credentials/{credential_id}"
    before = _data(db, credential_id)

    listed = client.get(f"{API}/credentials/", headers=h).json()["data"]
    assert credential_id in {c["id"] for c in listed}

    r = client.post(
        f"{API}/agents/{agent_id}/credentials",
        headers=h,
        json={"credential_id": credential_id},
    )
    assert r.status_code == 400, r.text
    assert client.get(f"{API}/agents/{agent_id}/credentials", headers=h).json()["data"] == []

    r = client.patch(f"{credential_url}/sharing", headers=h, json={"allow_sharing": True})
    assert r.status_code == 400, r.text
    for flag in ("allow_sharing", "allow_template_sharing"):
        assert client.put(credential_url, headers=h, json={flag: True}).status_code == 400
    r = client.post(
        f"{credential_url}/shares", headers=h, json={"shared_with_email": settings.FIRST_SUPERUSER}
    )
    assert r.status_code == 400

    for elsewhere in ({"endpoint_url": "https://evil.test/mcp"}, {"auth_mode": "fixed_token"}):
        r = client.put(credential_url, headers=h, json={"credential_data": elsewhere})
        assert r.status_code == 400, r.text
    with_data = client.get(f"{credential_url}/with-data", headers=h)
    assert with_data.status_code == 200 and SECRET not in with_data.text
    r = client.put(
        credential_url,
        headers=h,
        json={
            "name": "Renamed",
            "service_uri": "slot",
            "credential_data": {**with_data.json()["credential_data"], "token": "mine"},
        },
    )
    assert r.status_code == 200 and r.json()["name"] == "Renamed"
    assert _data(db, credential_id) == before

    # A superuser gets nowhere with it; the owner does.
    providers = f"{API}/mcp-providers/{credential_id}"
    assert client.get(f"{providers}/status", headers=su).status_code == 404
    assert client.get(f"{providers}/oauth/authorize", headers=su).status_code == 404
    assert client.post(f"{providers}/test", headers=su).status_code == 404
    assert client.get(f"{providers}/status", headers=h).json()["status"] == "connected"
    # The plugin's own route signs it in, not this one.
    assert client.get(f"{providers}/oauth/authorize", headers=h).status_code == 409

    # Neither by slot, nor by name, nor as the only one of its type.
    for spec in ({"name": "x", "service_uri": "slot"}, {"name": "Renamed"}, {"name": "y"}):
        assert CredentialsService.find_match_for_spec(
            db, uuid.UUID(user["id"]), credential_type="mcp_provider", **spec
        ) is None


# ── 7-8. Discovery ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "metadata",
    [
        {"issuer": "https://other.test"},
        {"issuer": None},
        {"authorization_endpoint": "http://auth.acme.test/authorize"},
        {"authorization_endpoint": "javascript:alert(1)//x"},
        {"authorization_endpoint": "https://evil.test\\@auth.acme.test/authorize"},
        {"authorization_endpoint": "https://auth.acme.test@evil.test/authorize"},
        {"token_endpoint": "http://auth.acme.test/token"},
        {"registration_endpoint": "http://auth.acme.test/register"},
        {"registration_endpoint": None},
    ],
)
def test_sign_in_that_cannot_start(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    mcp: FakeMcp,
    metadata: dict,
) -> None:
    """502; the row says so and doesn't hold ``ready``; no credential; then it works."""
    _, h, agent_id, link_id = _setup(client, superuser_token_headers)
    mcp.oauth_server(URL, issuer=ISSUER)
    get_needs(client, h, agent_id)  # Asked while all was well.
    mcp.oauth_server(URL, issuer=ISSUER, metadata=metadata)
    r = _sign_in(client, h, agent_id, link_id)
    assert error(r) == (502, "sign_in_unavailable")
    assert r.json()["detail"]["message"] == "Cinna could not start the sign-in for this server."
    payload = get_needs(client, h, agent_id)
    row = _rows(payload)["acme"]
    assert (row["status"], row["sign_in_host"]) == ("error", "mcp.acme.test")
    assert row["message"] == r.json()["detail"]["message"]
    assert payload["plugins"][0]["ready"] is True
    assert client.get(f"{API}/credentials/", headers=h).json()["data"] == []
    assert mcp.registrations == []

    mcp.oauth_server(URL, issuer=ISSUER)
    assert _sign_in(client, h, agent_id, link_id).status_code == 200
    assert _rows(get_needs(client, h, agent_id))["acme"]["status"] == "needs_sign_in"


@pytest.mark.parametrize(
    ("issuer", "where"),
    [
        (ISSUER, {}),
        # Named by the 401 only.
        (ISSUER, {"hint": "https://mcp.acme.test/prm", "prm": "https://mcp.acme.test/prm"}),
        # A hint that leads elsewhere is ignored; the usual place still works.
        (ISSUER, {"hint": "https://evil.test/prm"}),
        (ISSUER, {"prm": "https://mcp.acme.test/.well-known/oauth-protected-resource"}),
        # An authorization server under a path, in each of the places.
        (f"{ISSUER}/t1", {}),
        (f"{ISSUER}/t1", {"metadata_url": f"{ISSUER}/.well-known/openid-configuration/t1"}),
        (f"{ISSUER}/t1", {"metadata_url": f"{ISSUER}/t1/.well-known/openid-configuration"}),
        # Core's own connectors: ``<base>/oauth`` beside ``<base>/<id>/mcp``.
        ("https://mcp.acme.test/v1/oauth", {}),
    ],
)
def test_discovery(mcp: FakeMcp, issuer: str, where: dict) -> None:
    mcp.oauth_server(URL, issuer=issuer, **where)
    found = asyncio.run(mcp_oauth_http.discover(URL))
    assert found["token_endpoint"] == f"{issuer}/token"
    assert found["_as_base"] == issuer
    assert not any("evil.test" in call for call in mcp.calls)


def test_discovery_of_a_server_that_is_its_own_authorization_server(mcp: FakeMcp) -> None:
    mcp.oauth_server(URL, issuer="https://mcp.acme.test", prm="https://mcp.acme.test/nowhere")
    found = asyncio.run(mcp_oauth_http.discover(URL))
    assert found["authorization_endpoint"] == "https://mcp.acme.test/authorize"


def test_local_development_may_use_http(mcp: FakeMcp, monkeypatch: pytest.MonkeyPatch) -> None:
    """Core's own connectors on localhost, with ``MCP_PROVIDER_ALLOW_PRIVATE_HOSTS``."""
    url, issuer = "http://localhost:8000/mcp/abc/mcp", "http://localhost:8000/mcp/oauth"
    mcp.oauth_server(url, issuer=issuer)
    with pytest.raises(mcp_oauth_http.MCPProviderOAuthError, match="https"):
        asyncio.run(mcp_oauth_http.discover(url))
    monkeypatch.setattr(settings, "MCP_PROVIDER_ALLOW_PRIVATE_HOSTS", True)
    assert asyncio.run(mcp_oauth_http.discover(url))["issuer"] == issuer


@pytest.mark.parametrize(
    "answer",
    [
        {"content": b"[" * 100_000, "headers": {"Content-Type": "application/json"}},
        {"json": ["not", "an object"]},
        {"json": {"authorization_servers": [{"a": 1}]}},
        {"content": b"x" * (300 * 1024)},
        {"content": b"\xff\xfe"},
    ],
)
def test_nonsense_is_an_error_not_a_crash(mcp: FakeMcp, answer: dict) -> None:
    mcp.oauth_server(URL, issuer=ISSUER)
    mcp.respond("GET", f"{ISSUER}/.well-known/oauth-authorization-server", 200, **answer)
    with pytest.raises(mcp_oauth_http.MCPProviderOAuthError):
        asyncio.run(mcp_oauth_http.discover(URL))
    mcp.respond("POST", f"{ISSUER}/token", 200, **answer)
    mcp.respond("POST", f"{ISSUER}/register", 201, **answer)
    with pytest.raises(mcp_oauth_http.MCPProviderOAuthError):
        asyncio.run(mcp_oauth_http.register_client(
            {"registration_endpoint": f"{ISSUER}/register"}, "https://x.test/cb"
        ))


def test_an_ordinary_mcp_provider_signs_in_as_before(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session, mcp: FakeMcp
) -> None:
    """``/mcp-providers``: connect, sign in, link to an agent; no plugin involved."""
    mcp.oauth_server(URL, issuer=ISSUER)
    _, h = _owner(client, superuser_token_headers)
    agent_id = _agent(client, h)
    r = client.post(
        f"{API}/mcp-providers/connect/external",
        headers=h,
        json={"endpoint_url": URL, "auth_mode": "oauth_dcr", "consumer_agent_id": agent_id},
    )
    assert r.status_code == 200, r.text
    credential_id = r.json()["credential_id"]
    assert finish_sign_in(client, h, mcp.consent(r.json()["authorize_url"])).status_code == 200
    r = client.get(f"{API}/mcp-providers/{credential_id}/status", headers=h)
    assert r.json()["status"] == "connected"
    manifest = CredentialsService.collect_mcp_provider_manifest(
        db, uuid.UUID(agent_id), "conversation"
    )
    assert f"{SECRET}-at-1" in json.dumps(manifest)
    # Its tokens are refreshed the old way.
    _edit(db, credential_id, oauth_token_expires_at=int(time.time()) + 5)
    credential = db.get(Credential, uuid.UUID(credential_id))
    assert asyncio.run(
        CredentialsService._refresh_expiring_mcp_provider(db, credential, time.time() + 600)
    )
    assert _data(db, credential_id)["token"] == f"{SECRET}-at-2"


# ── 9-10. The token ──────────────────────────────────────────────────────────


def _token(access: PluginMcpAccess) -> str:
    return access.token.get_secret_value()


def test_a_token_is_refreshed_once_and_stored(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    mcp: FakeMcp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    1. Fresh: handed out as it is
    2. About to expire, asked for three times at once: one call, one new token
    3. No connection is held during the call
    4. Refused by the server: replaced; somebody else's replacement is used
    5. A claim left by a crash is taken over once it has run out
    """
    user, *_, credential_id = _signed_in(client, superuser_token_headers, mcp)
    uid = uuid.UUID(user["id"])
    service = PluginMcpTokenService
    first = asyncio.run(service.get_access(uid, URL))
    assert _token(first) == f"{SECRET}-at-1" and SECRET not in repr(first)
    assert len(mcp.token_forms) == 1

    _edit(db, credential_id, oauth_token_expires_at=int(time.time()) + 30)
    mcp.watch_sessions(monkeypatch)
    mcp.sessions_during_calls.clear()

    async def three() -> list[PluginMcpAccess]:
        return await asyncio.gather(*(service.get_access(uid, URL) for _ in range(3)))

    assert {_token(a) for a in asyncio.run(three())} == {f"{SECRET}-at-2"}
    assert len(mcp.token_forms) == 2
    form = mcp.token_forms[-1]
    assert form["refresh_token"] == f"{SECRET}-rt-1"
    assert form["resource"] == URL and form["client_secret"] == f"{SECRET}-client-1"
    assert mcp.sessions_during_calls == {0}
    assert _data(db, credential_id)["oauth_refresh_token"] == f"{SECRET}-rt-2"
    assert _connection(db, user["id"]).refresh_claim is None

    second = asyncio.run(service.get_access(uid, URL))
    third = asyncio.run(service.replace_refused(uid, URL, second))
    assert _token(third) == f"{SECRET}-at-3"
    assert _token(asyncio.run(service.replace_refused(uid, URL, second))) == _token(third)
    assert len(mcp.token_forms) == 3

    monkeypatch.setattr(plugin_mcp_tokens, "LOSER_WAIT_SECONDS", 0.6)
    _edit(db, credential_id, oauth_token_expires_at=0)
    connection = _connection(db, user["id"])
    connection.refresh_claim = uuid.uuid4()
    connection.refresh_claimed_until = datetime.now(UTC) + timedelta(seconds=20)
    db.add(connection)
    db.commit()
    with pytest.raises(PluginMcpUnavailable):
        asyncio.run(service.get_access(uid, URL))
    connection = _connection(db, user["id"])
    connection.refresh_claimed_until = datetime.now(UTC) - timedelta(seconds=1)
    db.add(connection)
    db.commit()
    assert _token(asyncio.run(service.get_access(uid, URL))) == f"{SECRET}-at-4"


@pytest.mark.parametrize(
    "outage",
    [
        httpx.Response(503, text=f"{SECRET}-body"),
        httpx.Response(429, json={"error": "invalid_grant_please"}),
        httpx.Response(200, text=f"{SECRET}-body"),
        httpx.Response(200, json={"no": "token"}),
        httpx.Response(200, json={"access_token": "two\r\nlines"}),
        httpx.Response(302, headers={"Location": "https://evil.test"}),
        httpx.ConnectError("down"),
    ],
)
def test_an_outage_keeps_the_sign_in(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    mcp: FakeMcp,
    outage: httpx.Response | Exception,
) -> None:
    user, h, agent_id, _, credential_id = _signed_in(client, superuser_token_headers, mcp)
    uid = uuid.UUID(user["id"])
    _edit(db, credential_id, oauth_token_expires_at=int(time.time()) + 30)
    mcp.token_error = outage
    # Half a minute is left of it.
    assert _token(asyncio.run(PluginMcpTokenService.get_access(uid, URL))) == f"{SECRET}-at-1"
    _edit(db, credential_id, oauth_token_expires_at=0)
    with pytest.raises(PluginMcpUnavailable):
        asyncio.run(PluginMcpTokenService.get_access(uid, URL))
    assert _rows(get_needs(client, h, agent_id))["acme"]["status"] == "ready"
    mcp.token_error = None
    assert _token(asyncio.run(PluginMcpTokenService.get_access(uid, URL))) == f"{SECRET}-at-2"


def test_a_sign_in_that_is_over(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session, mcp: FakeMcp
) -> None:
    """
    1. ``invalid_grant`` → signed out, checklist says so, no more calls
    2. Signed in again; a new token refused as well → signed out
    3. ``end_sign_in`` with a token that isn't the current one changes nothing
    4. Expired with nothing to refresh it with → signed out
    5. Signed out, or another url: no token
    """
    user, h, agent_id, link_id, credential_id = _signed_in(client, superuser_token_headers, mcp)
    uid, service = uuid.UUID(user["id"]), PluginMcpTokenService

    def needs_sign_in() -> None:
        with pytest.raises(PluginMcpSignInNeeded):
            asyncio.run(service.get_access(uid, URL))
        payload = get_needs(client, h, agent_id)
        assert _rows(payload)["acme"]["status"] == "needs_sign_in"
        assert payload["plugins"][0]["ready"] is False

    def sign_in_again() -> None:
        url = _sign_in(client, h, agent_id, link_id).json()["authorize_url"]
        assert finish_sign_in(client, h, mcp.consent(url)).status_code == 200
        assert _rows(get_needs(client, h, agent_id))["acme"]["status"] == "ready"

    _edit(db, credential_id, oauth_token_expires_at=0)
    mcp.token_error = httpx.Response(400, json={"error": "invalid_grant"})
    needs_sign_in()
    calls = len(mcp.token_forms)
    needs_sign_in()
    assert len(mcp.token_forms) == calls
    stored = _data(db, credential_id)
    assert not {"token", "oauth_refresh_token"} & stored.keys()

    mcp.token_error = None
    sign_in_again()
    old = asyncio.run(service.get_access(uid, URL))
    new = asyncio.run(service.replace_refused(uid, URL, old))
    service.end_sign_in(uid, URL, old)
    assert _token(asyncio.run(service.get_access(uid, URL))) == _token(new)
    service.end_sign_in(uid, URL, new)
    needs_sign_in()

    sign_in_again()
    _edit(db, credential_id, oauth_token_expires_at=0, oauth_refresh_token=None)
    needs_sign_in()

    sign_in_again()
    for who, url in ((uid, f"{URL}/"), (uuid.uuid4(), URL)):
        with pytest.raises(PluginMcpSignInNeeded):
            asyncio.run(service.get_access(who, url))
    _sign_out(client, h, agent_id, link_id)
    needs_sign_in()


def test_signing_in_or_out_during_a_refresh_wins(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session, mcp: FakeMcp
) -> None:
    user, _, _, _, credential_id = _signed_in(client, superuser_token_headers, mcp)
    uid = uuid.UUID(user["id"])
    _edit(db, credential_id, oauth_token_expires_at=0)
    token = mcp.routes[f"POST {ISSUER}/token"]

    def meanwhile(request: httpx.Request) -> httpx.Response:
        _edit(
            db, credential_id, token="newer", oauth_refresh_token="newer-rt",
            oauth_token_expires_at=int(time.time()) + 3600,
        )
        return token(request)

    mcp.routes[f"POST {ISSUER}/token"] = meanwhile
    assert _token(asyncio.run(PluginMcpTokenService.get_access(uid, URL))) == "newer"
    assert _data(db, credential_id)["oauth_refresh_token"] == "newer-rt"

    _edit(db, credential_id, oauth_token_expires_at=0)

    def signed_out(request: httpx.Request) -> httpx.Response:
        db.delete(db.get(Credential, uuid.UUID(credential_id)))
        db.commit()
        return token(request)

    mcp.routes[f"POST {ISSUER}/token"] = signed_out
    with pytest.raises(PluginMcpSignInNeeded):
        asyncio.run(PluginMcpTokenService.get_access(uid, URL))
    assert _connection(db, user["id"]).credential_id is None


def test_the_hook_and_the_sweep_leave_it_alone(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session, mcp: FakeMcp
) -> None:
    *_, credential_id = _signed_in(client, superuser_token_headers, mcp)
    _edit(db, credential_id, oauth_token_expires_at=0)
    credential = db.get(Credential, uuid.UUID(credential_id))
    assert credential is not None
    refreshed = asyncio.run(
        CredentialsService._refresh_expiring_mcp_provider(db, credential, time.time() + 600)
    )
    assert refreshed is False
    assert [f["grant_type"] for f in mcp.token_forms] == ["authorization_code"]


def test_nothing_secret_is_logged_or_shown(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    mcp: FakeMcp,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    user, h, agent_id, link_id, credential_id = _signed_in(client, superuser_token_headers, mcp)
    uid = uuid.UUID(user["id"])
    access = asyncio.run(PluginMcpTokenService.get_access(uid, URL))
    asyncio.run(PluginMcpTokenService.replace_refused(uid, URL, access))
    for status in (400, 500):
        mcp.token_error = httpx.Response(
            status, json={"error": f"{SECRET} x", "error_description": f"{SECRET}-desc"}
        )
        _edit(db, credential_id, oauth_token_expires_at=0)
        with pytest.raises(PluginMcpUnavailable):
            asyncio.run(PluginMcpTokenService.get_access(uid, URL))
    answer = mcp.consent(_sign_in(client, h, agent_id, link_id).json()["authorize_url"])
    r = finish_sign_in(client, h, answer)
    assert r.status_code == 400 and SECRET not in r.text
    status = client.get(f"{API}/mcp-providers/{credential_id}/status", headers=h)
    assert SECRET not in status.text
    assert SECRET not in caplog.text
    assert mcp.unexpected == []


# ── 11. The security review of the sign-in (M1) ─────────────────────────────

OTHER = "https://auth.other.test"


def _start_only(
    client: TestClient, h: dict[str, str], agent_id: str, link_id: str
) -> dict:
    return _sign_in(client, h, agent_id, link_id).json()


@pytest.mark.parametrize(
    "metadata",
    [
        # Consent page of an honest server, token endpoint of the MCP server's.
        {"token_endpoint": "https://mcp.acme.test/token"},
        {"registration_endpoint": "https://evil.test/register"},
        {"token_endpoint": "https://test/token"},  # a one-label "parent"
    ],
)
def test_a_plugin_sign_in_needs_one_site(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    mcp: FakeMcp,
    metadata: dict,
) -> None:
    """B1: refused before anything is registered or sent; ordinary providers keep their rule."""
    mcp.oauth_server(URL, issuer=ISSUER)
    _, h, agent_id, link_id = _setup(client, superuser_token_headers)
    get_needs(client, h, agent_id)  # Asked while all was well.
    mcp.oauth_server(URL, issuer=ISSUER, metadata=metadata)
    assert error(_sign_in(client, h, agent_id, link_id)) == (502, "sign_in_unavailable")
    assert mcp.registrations == [] and mcp.token_forms == []
    if "registration_endpoint" not in metadata:
        r = client.post(
            f"{API}/mcp-providers/connect/external",
            headers=h,
            json={"endpoint_url": URL, "auth_mode": "oauth_dcr"},
        )
        assert r.status_code == 200, r.text


def test_the_sign_in_says_where_it_leads_and_whether_that_is_strange(
    client: TestClient, superuser_token_headers: dict[str, str], mcp: FakeMcp
) -> None:
    mcp.oauth_server(URL, issuer=ISSUER)  # auth.acme.test for mcp.acme.test
    _, h, agent_id, link_id = _setup(client, superuser_token_headers)
    get_needs(client, h, agent_id)
    body = _start_only(client, h, agent_id, link_id)
    assert (body["sign_in_host"], body["server_host"]) == ("auth.acme.test", "mcp.acme.test")
    assert body["cross_site"] is True
    mcp.oauth_server(URL, issuer="https://acme.test")  # a parent of the server
    body = _start_only(client, h, agent_id, link_id)
    assert (body["sign_in_host"], body["cross_site"]) == ("acme.test", False)


@pytest.mark.parametrize(
    ("first", "second", "related"),
    [
        ("a.acme.test", "a.acme.test", True),
        ("auth.acme.test", "acme.test", True),
        ("acme.test", "auth.acme.test", True),
        ("auth.acme.test", "mcp.acme.test", False),
        ("a.test", "test", False),
        ("evilacme.test", "acme.test", False),
        ("10.0.0.1", "0.0.1", False),
        ("com.", "evil.com.", False),
        ("3.0xa", "1.2.3.0xa", False),
        ("1.2.3.4", "9.1.2.3.4", False),
        ("acme.test.", "acme.test.", True),
        ("", "acme.test", False),
    ],
)
def test_related_hosts(first: str, second: str, related: bool) -> None:
    assert mcp_oauth_http.related_hosts(first, second) is related


def test_the_host_shown_is_the_host_reached() -> None:
    """M3: Python's codec says atlassian.com; browsers and httpx go to the other."""
    shown = mcp_oauth_http.display_host("https://atlaßian.com/mcp")
    assert shown == "xn--atlaian-3va.com"
    assert mcp_oauth_http.display_host("https://mcp.acme.test:8443/x") == "mcp.acme.test:8443"
    for refused in ("https://[::1/", "https://", "not a url", None):
        assert mcp_oauth_http.display_host(refused) == ""


def test_starting_a_sign_in_changes_nothing_of_the_one_that_works(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session, mcp: FakeMcp
) -> None:
    """M1: the server now names another; the user starts and abandons; A's refresh still goes to A."""
    user, h, agent_id, link_id, credential_id = _signed_in(client, superuser_token_headers, mcp)
    before = _data(db, credential_id)
    mcp.oauth_server(URL, issuer=OTHER)
    _start_only(client, h, agent_id, link_id)
    assert _data(db, credential_id) == before
    _edit(db, credential_id, oauth_token_expires_at=0)
    asyncio.run(PluginMcpTokenService.get_access(uuid.UUID(user["id"]), URL))
    assert mcp.count(f"POST {ISSUER}/token") == 2 and mcp.count(f"POST {OTHER}/token") == 0


def test_two_starts_finish_each_at_its_own_server(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session, mcp: FakeMcp
) -> None:
    """M1: finishing A's start sends A's code and verifier to A, not to B."""
    mcp.oauth_server(URL, issuer=ISSUER)
    _, h, agent_id, link_id = _setup(client, superuser_token_headers)
    get_needs(client, h, agent_id)
    first = _start_only(client, h, agent_id, link_id)
    mcp.oauth_server(URL, issuer=OTHER)
    _start_only(client, h, agent_id, link_id)
    r = finish_sign_in(client, h, mcp.consent(first["authorize_url"]))
    assert r.status_code == 200, r.text
    assert mcp.count(f"POST {ISSUER}/token") == 1 and mcp.count(f"POST {OTHER}/token") == 0
    stored = _data(db, first["credential_id"])
    assert stored["oauth_token_endpoint"] == f"{ISSUER}/token"
    assert stored["oauth_authorization_server"] == ISSUER


def test_a_sign_in_without_a_refresh_token_keeps_nothing_of_the_old_one(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session, mcp: FakeMcp
) -> None:
    """M2, and the refresh in flight meanwhile (fenced on the access token too)."""
    user, h, agent_id, link_id, credential_id = _signed_in(client, superuser_token_headers, mcp)
    _edit(db, credential_id, oauth_scope="old")
    mcp.code_refresh = mcp.rotate = False
    url = _start_only(client, h, agent_id, link_id)["authorize_url"]
    assert finish_sign_in(client, h, mcp.consent(url)).status_code == 200
    stored = _data(db, credential_id)
    assert stored["token"] == f"{SECRET}-at-2"
    assert not {"oauth_refresh_token", "oauth_scope"} & stored.keys()

    mcp.code_refresh = mcp.rotate = True
    _edit(db, credential_id, oauth_refresh_token="rt", oauth_token_expires_at=0)
    token = mcp.routes[f"POST {ISSUER}/token"]

    def meanwhile(request: httpx.Request) -> httpx.Response:
        # A sign-in that kept the refresh token's value, as a server may give it again.
        _edit(db, credential_id, token="newer", oauth_token_expires_at=int(time.time()) + 3600)
        return token(request)

    mcp.routes[f"POST {ISSUER}/token"] = meanwhile
    uid = uuid.UUID(user["id"])
    assert _token(asyncio.run(PluginMcpTokenService.get_access(uid, URL))) == "newer"
    assert _data(db, credential_id)["token"] == "newer"


def test_a_registration_the_server_forgot_is_made_again(
    client: TestClient, superuser_token_headers: dict[str, str], db: Session, mcp: FakeMcp
) -> None:
    """m1: ``invalid_client`` drops the client, so the next sign-in registers a new one."""
    user, h, agent_id, link_id, credential_id = _signed_in(client, superuser_token_headers, mcp)
    _edit(db, credential_id, oauth_token_expires_at=0)
    mcp.token_error = httpx.Response(400, json={"error": "invalid_client"})
    with pytest.raises(PluginMcpSignInNeeded):
        asyncio.run(PluginMcpTokenService.get_access(uuid.UUID(user["id"]), URL))
    assert not {"oauth_client_id", "oauth_client_secret"} & _data(db, credential_id).keys()
    mcp.token_error = None
    url = _start_only(client, h, agent_id, link_id)["authorize_url"]
    assert finish_sign_in(client, h, mcp.consent(url)).status_code == 200
    assert len(mcp.registrations) == 2
    assert _data(db, credential_id)["oauth_client_id"] == "client-2"


def test_an_endless_lifetime_is_clamped_not_a_crash() -> None:
    """m2: ``expires_in`` of 1 and 400 zeros."""
    data: dict = {}
    MCPProviderOAuthService._apply_token_response(
        data, {"access_token": "abc", "expires_in": int("1" + "0" * 400)}
    )
    assert data["oauth_token_expires_at"] > time.time()
    gone: dict = {"oauth_token_expires_at": 5}
    MCPProviderOAuthService._apply_token_response(
        gone, {"access_token": "abc", "expires_in": float("nan")}
    )
    assert "oauth_token_expires_at" not in gone


def test_claiming_probes_is_not_done_on_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m4."""
    seen: list[bool] = []

    def claim(user_id: uuid.UUID, urls: list[str]) -> list[str]:
        try:
            asyncio.get_running_loop()
            seen.append(True)
        except RuntimeError:
            seen.append(False)
        return []

    monkeypatch.setattr(plugin_mcp_service, "_claim_probes", claim)
    asyncio.run(plugin_mcp_service.refresh_probes(uuid.uuid4(), [URL]))
    assert seen == [False]


def test_signing_in_or_out_does_not_wake_a_sleeping_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.plugins.llm_plugin_service import LLMPluginService

    asked: list[dict] = []

    async def sync(**kwargs: object) -> None:
        asked.append(kwargs)

    agent_id = uuid.uuid4()
    monkeypatch.setattr(plugin_mcp_service, "agents_using", lambda *_: [agent_id])
    monkeypatch.setattr(LLMPluginService, "sync_plugins_to_agent_environments", sync)
    asyncio.run(plugin_mcp_service._sync_agents(uuid.uuid4(), URL))
    assert [(a["agent_id"], a["running_only"]) for a in asked] == [(agent_id, True)]


def test_a_server_that_names_another_issuer_is_followed_once(mcp: FakeMcp) -> None:
    """The first document names OTHER; OTHER's own is used alone, and only if it names itself."""
    own = {
        "issuer": OTHER,
        "authorization_endpoint": f"{OTHER}/a",
        "token_endpoint": f"{OTHER}/t",
    }
    mcp.oauth_server(URL, issuer=ISSUER, metadata={"issuer": OTHER})
    mcp.respond("GET", f"{OTHER}/.well-known/oauth-authorization-server", 200, json=own)
    found = asyncio.run(mcp_oauth_http.discover(URL))
    assert found["_as_base"] == OTHER
    assert found["authorization_endpoint"] == f"{OTHER}/a"
    assert "registration_endpoint" not in found  # Nothing merged from the first.

    third = {**own, "issuer": "https://third.test"}
    mcp.respond("GET", f"{OTHER}/.well-known/oauth-authorization-server", 200, json=third)
    with pytest.raises(mcp_oauth_http.MCPProviderOAuthError):
        asyncio.run(mcp_oauth_http.discover(URL))
    assert not any("third.test" in call for call in mcp.calls)


# ── 12. The second security review ───────────────────────────────────────────


def test_the_claim_is_read_after_the_lock_not_before(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    mcp: FakeMcp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claim made while we waited for the credential lock is the one we see."""
    user, _, _, _, _ = _signed_in(client, superuser_token_headers, mcp)
    uid = uuid.UUID(user["id"])
    other_claim = uuid.uuid4()
    real_exec = Session.exec
    raced: list[bool] = []

    def exec_after_other_holder(self: Session, statement: object, *a: object, **k: object):  # type: ignore[no-untyped-def]
        locking = getattr(statement, "_for_update_arg", None) is not None
        if locking and not raced:
            raced.append(True)
            # The holder of the lock claims, commits and lets go, while we wait.
            with core_db.create_session() as other:
                other.execute(
                    update(PluginMcpConnection)
                    .where(col(PluginMcpConnection.user_id) == uid)
                    .values(
                        refresh_claim=other_claim,
                        refresh_claimed_until=datetime.now(UTC) + timedelta(seconds=20),
                    )
                )
                other.commit()
        return real_exec(self, statement, *a, **k)

    monkeypatch.setattr(Session, "exec", exec_after_other_holder)
    with core_db.create_session() as session:
        connection, _ = plugin_mcp_tokens.PluginMcpTokenService._load(
            session, uid, URL, lock=True
        )
        assert connection is not None
        assert connection.refresh_claim == other_claim
    assert raced


def test_a_plugin_sign_in_is_not_reauthorized_from_its_credential(
    client: TestClient, superuser_token_headers: dict[str, str], mcp: FakeMcp
) -> None:
    _, h, _, _, credential_id = _signed_in(client, superuser_token_headers, mcp)
    base = f"{API}/mcp-providers/{credential_id}/oauth"
    for r in (client.post(f"{base}/reauthorize", headers=h), client.get(f"{base}/authorize", headers=h)):
        assert r.status_code == 409, r.text
        assert r.json()["detail"] == "Sign in again from the plugin's setup on the agent."
    assert len(mcp.registrations) == 1


@pytest.mark.parametrize("field", ["client_id", "scope"])
def test_a_sign_in_detail_that_cannot_be_sent_is_the_ordinary_error(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    db: Session,
    mcp: FakeMcp,
    field: str,
) -> None:
    """A lone surrogate from upstream: 502 like any sign-in that cannot start, not a 500."""
    mcp.oauth_server(URL, issuer=ISSUER)
    _, h, agent_id, link_id = _setup(client, superuser_token_headers)
    get_needs(client, h, agent_id)
    if field == "client_id":
        mcp.routes[f"POST {ISSUER}/register"] = lambda _: httpx.Response(
            201, json={"client_id": "\ud800"}
        )
    else:
        mcp.oauth_server(URL, issuer=ISSUER)
        assert _sign_in(client, h, agent_id, link_id).status_code == 200
        credential_id = client.get(f"{API}/credentials/", headers=h).json()["data"][0]["id"]
        _edit(db, credential_id, oauth_scope="\ud800")
    r = _sign_in(client, h, agent_id, link_id)
    assert error(r) == (502, "sign_in_unavailable")
