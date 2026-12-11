"""An agent's requests to its plugins' MCP servers, through Cinna
(plugin-requirements-cloud §5.4, §5.6).

``POST|GET|DELETE /agent/plugin-mcp/{link_id}/{server}`` is called from inside the
agent's container with its environment token; Cinna adds the owner's token. The
servers are fakes (``tests/utils/fake_mcp.py``). What streams is driven through
raw ASGI: ``TestClient`` reads a whole answer before it returns.

Scenarios:
  1. A call: what passes each way, nothing secret in a log or an answer, no
     database connection held
  2. The token: refreshed while the run goes on, replaced once after a 401, and
     a second 401 ends the sign-in
  3. Answers that don't pass: redirects, packed, too large, unreachable
  4. Limits on requests: size (whatever its header says), how many, idle
  5. Who may: the environment's token, its own plugins, managed servers, signed
     in, not switched off
  6. The gate, per method
  7. A stream passes unbuffered, and is let go of when the environment hangs up,
     before the answer too
  8. What is open when the gate closes is cut; a standing stream outlives the
     owner's run, the answer to a call doesn't
  9. The plugin manifest, and what a turn is told
"""
import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.core import security
from app.core.config import settings
from app.models import Credential, PluginMcpConnection
from app.services.agents import run_gate
from app.services.plugins import plugin_mcp_proxy, plugin_mcp_service
from app.services.plugins.llm_plugin_service import LLMPluginService
from tests.stubs.agent_env_stub import StubAgentEnvConnector
from tests.utils.agent import create_agent_via_api
from tests.utils.agent_env import create_env_with_token
from tests.utils.ai_credential import create_random_ai_credential
from tests.utils.background_tasks import drain_tasks
from tests.utils.fake_mcp import SECRET, FakeMcp, fake_mcp, finish_sign_in
from tests.utils.message import send_message
from tests.utils.plugin_needs import (
    allow_again,
    get_needs,
    install,
    needs_manifest,
    needs_url,
    sync_needs_plugin,
)
from tests.utils.run_gate import close_gate, live_leases, reset_leases
from tests.utils.session import create_session_via_api
from tests.utils.user import create_random_user_with_headers, promote_to_developer

API = settings.API_V1_STR
URL = "https://mcp.acme.test/v1/mcp"
OPEN_URL = "https://open.acme.test/mcp"
ISSUER = "https://auth.acme.test"
CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "echo"}}
RESULT = {"jsonrpc": "2.0", "id": 1, "result": {"content": []}}
SSE = {"content-type": "text/event-stream"}

OTHERS = (
    "Someone other than the owner has used this agent, so Cinna doesn't connect "
    "it to this server. The owner can allow it again in the agent's Addons tab."
)
NO_RUN = (
    "Cinna connects this agent to this server only while its owner is running "
    "it. Ask the owner to say continue in a chat."
)


@pytest.fixture(autouse=True)
def nothing_is_left(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every request gives back its place, its watcher and the leases."""
    reset_leases()
    monkeypatch.setattr(run_gate, "_started_at", datetime.now(UTC) - timedelta(days=1))
    yield
    left = live_leases(), dict(run_gate._watchers), dict(plugin_mcp_proxy._open)
    reset_leases()
    run_gate._watchers.clear()
    plugin_mcp_proxy._open.clear()
    assert left == ({}, {}, {})


@pytest.fixture
def mcp(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeMcp]:
    with fake_mcp(monkeypatch) as fake:
        monkeypatch.setattr(plugin_mcp_service, "_sync_agents_later", lambda *_: None)
        yield fake


class World:
    """An owner, signed in to ``acme``, whose agent has a plugin that needs
    ``acme`` and, without a sign-in, ``open``."""

    def __init__(
        self, client: TestClient, db: Session, su: dict[str, str], mcp: FakeMcp
    ) -> None:
        self.client, self.db, self.su, self.mcp = client, db, su, mcp
        mcp.oauth_server(URL, issuer=ISSUER)
        mcp.respond("POST", OPEN_URL, 200, json={})
        self.owner, self.headers = create_random_user_with_headers(client)
        promote_to_developer(client, su, self.owner["id"])
        create_random_ai_credential(client, self.headers, set_default=True)
        servers = {
            "acme": {"type": "http", "url": URL},
            "open": {"type": "http", "url": OPEN_URL},
        }
        manifest = needs_manifest(mcp=[{"server": s, "description": s} for s in servers])
        _, plugin = sync_needs_plugin(
            client, su, f"mcp-{uuid.uuid4().hex[:6]}", manifest, mcp_servers=servers
        )
        self.plugin_id = plugin["id"]
        self.agent_id = create_agent_via_api(client, self.headers)["id"]
        drain_tasks()
        self.link_id = install(client, self.headers, self.agent_id, plugin["id"])[
            "plugin_link"
        ]["id"]
        _, self.env_headers = create_env_with_token(db, self.agent_id, self.owner["id"])
        get_needs(client, self.headers, self.agent_id)
        self.sign_in()
        self.seen: list[httpx.Request] = []
        self.serve(lambda _: httpx.Response(200, json=RESULT))

    @property
    def path(self) -> str:
        return f"{API}/agent/plugin-mcp/{self.link_id}/acme"

    @property
    def sign_in_url(self) -> str:
        return needs_url(self.agent_id, self.link_id, "mcp", "acme", "sign-in")

    def sign_in(self) -> None:
        r = self.client.post(self.sign_in_url, headers=self.headers)
        assert r.status_code == 200, r.text
        answer = self.mcp.consent(r.json()["authorize_url"])
        assert finish_sign_in(self.client, self.headers, answer).status_code == 200

    def serve(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        """What the server answers to a request with a token."""

        def answer(request: httpx.Request) -> httpx.Response:
            self.seen.append(request)
            return handler(request)

        for method in ("POST", "GET", "DELETE"):
            self.mcp.routes[f"{method} {URL}"] = answer

    def owner_runs(self) -> Any:
        return run_gate.owner_run(uuid.UUID(self.agent_id))

    def somebody_runs(self) -> Any:
        return run_gate.someone_else_run(uuid.UUID(self.agent_id))

    def ask(
        self,
        method: str = "POST",
        *,
        path: str | None = None,
        headers: dict[str, str] | None = None,
        owner_runs: bool = True,
        json: Any = CALL,
        **kwargs: Any,
    ) -> httpx.Response:
        if method == "POST" and "content" not in kwargs:
            kwargs["json"] = json
        with self.owner_runs() if owner_runs else nullcontext():
            r = self.client.request(
                method, path or self.path, headers=headers or self.env_headers, **kwargs
            )
        assert SECRET not in r.text
        return r

    def refused(self, method: str = "POST", **kwargs: Any) -> tuple[int, str]:
        r = self.ask(method, **kwargs)
        assert r.headers["x-cinna-plugin-mcp"] == "refused", r.text
        assert r.headers["cache-control"] == "no-store"
        assert "www-authenticate" not in r.headers
        assert r.json()["message"]
        return r.status_code, r.json()["code"]

    def tokens(self) -> list[str]:
        return [r.headers["authorization"] for r in self.seen]

    def edit_sign_in(self, **values: Any) -> None:
        self.db.expire_all()
        connection = self.db.exec(
            select(PluginMcpConnection).where(
                PluginMcpConnection.user_id == uuid.UUID(self.owner["id"]),
                PluginMcpConnection.server_url == URL,
            )
        ).one()
        credential = self.db.get(Credential, connection.credential_id)
        assert credential is not None
        data = json.loads(security.decrypt_field(credential.encrypted_data))
        credential.encrypted_data = security.encrypt_field(json.dumps({**data, **values}))
        self.db.add(credential)
        self.db.commit()

    def status(self) -> str:
        payload = get_needs(self.client, self.headers, self.agent_id)
        rows = {r["server"]: r for plugin in payload["plugins"] for r in plugin["mcp"]}
        return rows["acme"]["status"]


@pytest.fixture
def world(
    client: TestClient, db: Session, superuser_token_headers: dict[str, str], mcp: FakeMcp
) -> World:
    return World(client, db, superuser_token_headers, mcp)


# ── Raw ASGI ────────────────────────────────────────────────────────────────


class Server(httpx.AsyncByteStream):
    """An answer that comes in parts, when the test says so."""

    def __init__(self) -> None:
        self.parts: asyncio.Queue[bytes | Exception | None] = asyncio.Queue()
        self.closed = False

    def say(self, *parts: bytes | Exception | None) -> None:
        for part in parts:
            self.parts.put_nowait(part)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while (part := await self.parts.get()) is not None:
            if isinstance(part, Exception):
                raise part
            yield part

    async def aclose(self) -> None:
        self.closed = True


class Call:
    """One request in flight, on the running loop."""

    def __init__(self, world: World, method: str = "POST", *, path: str | None = None) -> None:
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.body = b""
        self.hang_up = asyncio.Event()
        #: Cleared: the environment doesn't take what it is sent.
        self.takes = asyncio.Event()
        self.takes.set()
        self._asked = False
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "path": path or world.path,
            "raw_path": (path or world.path).encode(),
            "root_path": "",
            "scheme": "http",
            "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in world.env_headers.items()],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "state": {},
        }
        content = json.dumps(CALL).encode() if method == "POST" else b""

        async def receive() -> dict:
            if not self._asked:
                self._asked = True
                return {"type": "http.request", "body": content, "more_body": False}
            await self.hang_up.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            await self.takes.wait()
            if message["type"] == "http.response.start":
                self.status = message["status"]
                self.headers = {k.decode(): v.decode() for k, v in message["headers"]}
            else:
                self.body += message.get("body", b"")

        self.task = asyncio.create_task(world.client.app(scope, receive, send))  # type: ignore[operator]

    async def until(self, true: Callable[[], Any]) -> None:
        async with asyncio.timeout(10):
            while not true():
                await asyncio.sleep(0.01)

    async def end(self) -> None:
        await asyncio.wait_for(asyncio.shield(self.task), 10)


async def _streaming(world: World, method: str = "POST") -> tuple[Server, Call]:
    """A stream under way."""
    server = Server()
    world.serve(lambda _: httpx.Response(200, headers=SSE, stream=server))
    call = Call(world, method)
    server.say(b"data: 1\n\n")
    await call.until(lambda: call.body or call.task.done())
    assert (call.status, call.body) == (200, b"data: 1\n\n")
    return server, call


# ── 1. A call ───────────────────────────────────────────────────────────────


def test_a_call_passes_with_the_owners_token_and_nothing_else_secret(
    world: World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    caplog.set_level(logging.DEBUG)
    w.serve(
        lambda _: httpx.Response(
            200,
            json=RESULT,
            headers={
                "mcp-session-id": "up-1",
                "set-cookie": "a=b",
                "www-authenticate": "Bearer",
                "x-other": "1",
            },
        )
    )
    w.mcp.watch_sessions(monkeypatch)
    w.mcp.sessions_during_calls.clear()
    with w.owner_runs():
        # Straight through: the lease's own sessions aren't the request's.
        r = w.client.post(
            w.path,
            headers={
                **w.env_headers,
                "accept": "application/json, text/event-stream",
                "mcp-session-id": "up-1",
                "mcp-protocol-version": "2025-06-18",
                "mcp-method": "tools/call",
                "last-event-id": "7",
                "cookie": "c=d",
                "x-forwarded-for": "10.0.0.1",
                "user-agent": "engine",
            },
            json=CALL,
        )
    assert r.status_code == 200 and r.json() == RESULT
    assert r.headers["mcp-session-id"] == "up-1"
    assert not {"set-cookie", "www-authenticate", "x-other", "x-cinna-plugin-mcp"} & set(
        r.headers
    )

    (sent,) = w.seen
    assert str(sent.url) == URL and json.loads(sent.content) == CALL
    assert sent.headers["authorization"] == f"Bearer {SECRET}-at-1"
    assert sent.headers["accept"] == "application/json, text/event-stream"
    assert sent.headers["mcp-session-id"] == "up-1"
    assert sent.headers["mcp-protocol-version"] == "2025-06-18"
    assert sent.headers["mcp-method"] == "tools/call"
    assert sent.headers["last-event-id"] == "7"
    assert sent.headers["accept-encoding"] == "identity"
    assert not {"cookie", "x-forwarded-for", "x-agent-env-id"} & set(sent.headers)
    assert "engine" not in sent.headers["user-agent"]

    assert w.mcp.sessions_during_calls == {0}
    env_token = w.env_headers["Authorization"].split()[1]
    assert env_token not in str(sent.headers)
    assert SECRET not in caplog.text and env_token not in caplog.text
    (line,) = [m for m in caplog.messages if m.startswith("plugin mcp: agent=")]
    for part in (w.agent_id, w.link_id, "server='acme'", "method=POST", "status=200"):
        assert part in line


def test_what_the_server_says_of_a_request_passes(world: World) -> None:
    for status in (202, 400, 404, 405):
        world.serve(lambda _, status=status: httpx.Response(status, content=b""))
        r = world.ask()
        assert r.status_code == status and "x-cinna-plugin-mcp" not in r.headers


# ── 2. The token ────────────────────────────────────────────────────────────


def test_the_token_is_renewed_within_a_run(world: World) -> None:
    w = world
    with w.owner_runs():
        assert w.ask().status_code == 200
        w.edit_sign_in(oauth_token_expires_at=time.time() + 30)
        assert w.ask().status_code == 200
    assert w.tokens() == [f"Bearer {SECRET}-at-1", f"Bearer {SECRET}-at-2"]

    # The server ends a token early: the engine doesn't notice.
    w.seen.clear()
    w.serve(
        lambda r: httpx.Response(401, text=f"{SECRET}-body")
        if r.headers["authorization"].endswith("at-2")
        else httpx.Response(200, json=RESULT)
    )
    assert w.ask().json() == RESULT
    assert w.tokens() == [f"Bearer {SECRET}-at-2", f"Bearer {SECRET}-at-3"]


def test_a_token_refused_twice_ends_the_sign_in(world: World) -> None:
    w = world
    w.serve(
        lambda _: httpx.Response(401, headers={"www-authenticate": "Bearer"}, text=SECRET)
    )
    assert w.refused() == (403, "sign_in")
    assert len(w.seen) == 2
    assert w.status() == "needs_sign_in"
    # No more requests to the server.
    assert w.refused() == (403, "sign_in")
    assert len(w.seen) == 2


def test_an_outage_of_the_sign_in_keeps_it(world: World) -> None:
    w = world
    w.edit_sign_in(oauth_token_expires_at=time.time() - 5)
    w.mcp.token_error = httpx.Response(503)
    assert w.refused() == (502, "unreachable")
    w.mcp.token_error = httpx.Response(400, json={"error": "invalid_grant"})
    assert w.refused() == (403, "sign_in")
    assert w.seen == []


# ── 3. Answers that don't pass ──────────────────────────────────────────────


def test_unusable_answers(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world
    monkeypatch.setattr(plugin_mcp_proxy, "MAX_ANSWER_BYTES", 1000)

    def unreachable(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"{SECRET} no route")

    answers: list[Callable[[httpx.Request], httpx.Response]] = [
        lambda _: httpx.Response(302, headers={"location": "https://evil.test/"}),
        lambda _: httpx.Response(307, headers={"location": URL}),
        lambda _: httpx.Response(
            200, headers={"content-encoding": "gzip", **SSE}, stream=httpx.ByteStream(b"x")
        ),
        # It says it is short.
        lambda _: httpx.Response(
            200, headers={"content-length": "2"}, stream=httpx.ByteStream(b"x" * 1001)
        ),
        unreachable,
    ]
    for answer in answers:
        w.serve(answer)
        assert w.refused() == (502, "unreachable")
    assert len(w.seen) == len(answers)
    w.serve(lambda _: httpx.Response(200, stream=httpx.ByteStream(b"x" * 1000)))
    assert w.ask().status_code == 200


# ── 4. Limits on requests ───────────────────────────────────────────────────


def test_a_request_too_large_is_not_sent(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    monkeypatch.setattr(plugin_mcp_proxy, "MAX_REQUEST_BYTES", 1000)

    def parts(count: int) -> Iterator[bytes]:
        for _ in range(count):
            yield b"x" * 100

    # In parts, so with no length.
    assert w.refused(content=parts(11)) == (413, "too_large")
    assert w.seen == []
    assert w.ask(content=parts(10)).status_code == 200


def test_only_so_many_at_once(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world
    monkeypatch.setattr(plugin_mcp_proxy, "MAX_OPEN_PER_ENVIRONMENT", 1)

    async def scenario() -> None:
        with w.owner_runs():
            server, first = await _streaming(w)
            second = Call(w)
            await second.end()
            assert second.status == 429 and json.loads(second.body)["code"] == "busy"
            server.say(None)
            await first.end()
            third = Call(w)
            server.say(None)
            await third.end()
            assert third.status == 200

    asyncio.run(scenario())


def test_a_stream_that_says_nothing_is_cut(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    monkeypatch.setattr(plugin_mcp_proxy, "IDLE_SECONDS", 1.0)

    async def scenario() -> None:
        with w.owner_runs():
            server, call = await _streaming(w)
            await call.end()
            assert call.body == b"data: 1\n\n" + plugin_mcp_proxy.CUT_COMMENT
            assert server.closed
            # Or never answers at all.
            never = Server()
            w.serve(lambda _: httpx.Response(200, stream=never))
            silent = Call(w)
            await silent.end()
            assert silent.status == 503 and never.closed

    asyncio.run(scenario())


def test_nothing_lasts_for_ever(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world
    monkeypatch.setattr(plugin_mcp_proxy, "TOTAL_SECONDS", 1.0)

    async def scenario() -> None:
        with w.owner_runs():
            server, call = await _streaming(w)

            async def talk() -> None:
                while True:
                    server.say(b": ping\n\n")
                    await asyncio.sleep(0.05)

            talking = asyncio.create_task(talk())
            await call.end()
            talking.cancel()
            assert call.body.endswith(plugin_mcp_proxy.CUT_COMMENT)

    asyncio.run(scenario())


# ── 5. Who may ──────────────────────────────────────────────────────────────


def test_who_may(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world
    nobody = {"X-Agent-Env-Id": w.env_headers["X-Agent-Env-Id"]}
    for headers in (nobody, {**nobody, "Authorization": "Bearer x"}, w.headers):
        assert w.refused(headers=headers) == (401, "unauthorized")

    # Another agent of the same owner, without the plugin.
    other_id = create_agent_via_api(w.client, w.headers)["id"]
    drain_tasks()
    _, other = create_env_with_token(w.db, other_id, w.owner["id"])
    with run_gate.owner_run(uuid.UUID(other_id)):
        assert w.refused(headers=other) == (403, "not_declared")
    mixed = {**other, "X-Agent-Env-Id": w.env_headers["X-Agent-Env-Id"]}
    assert w.refused(headers=mixed) == (403, "unauthorized")

    base = f"{API}/agent/plugin-mcp"
    for path in (
        f"{base}/{w.link_id}/nope",
        f"{base}/{w.link_id}/open",  # The agent reaches it by itself.
        f"{base}/{uuid.uuid4()}/acme",
        f"{base}/not-an-id/acme",
    ):
        assert w.refused(path=path) == (403, "not_declared")

    link = f"{API}/llm-plugins/agents/{w.agent_id}/plugins/{w.link_id}"
    r = w.client.put(link, headers=w.headers, json={"disabled": True})
    assert r.status_code == 200, r.text
    assert w.refused() == (403, "not_declared")
    w.client.put(link, headers=w.headers, json={"disabled": False})

    monkeypatch.setattr(settings, "PLUGIN_MCP_ENABLED", False)
    assert w.refused() == (403, "unavailable")
    monkeypatch.setattr(settings, "PLUGIN_MCP_ENABLED", True)

    # Signed out: from the database, whatever the environment has been told.
    assert w.client.delete(w.sign_in_url, headers=w.headers).status_code == 204
    assert w.refused() == (403, "sign_in")
    assert w.seen == []
    w.sign_in()
    w.serve(lambda _: httpx.Response(200, json=RESULT))
    assert w.ask().status_code == 200


def test_it_is_not_in_the_api_the_frontend_is_made_from(client: TestClient) -> None:
    paths = client.get(f"{API}/openapi.json").json()["paths"]
    assert not [path for path in paths if "/agent/plugin-mcp" in path]


# ── 6. The gate ─────────────────────────────────────────────────────────────


def test_the_gate_by_method(world: World) -> None:
    w = world

    def standing(method: str, *, owner_runs: bool) -> Any:
        r = w.ask(method, owner_runs=owner_runs)
        return r.status_code if r.status_code == 200 else r.json()["message"]

    everything = ("POST", "GET", "DELETE")
    assert [standing(m, owner_runs=True) for m in everything] == [200, 200, 200]
    assert [standing(m, owner_runs=False) for m in everything] == [NO_RUN, 200, 200]
    with w.somebody_runs():
        for owner_runs in (True, False):
            assert {standing(m, owner_runs=owner_runs) for m in everything} == {OTHERS}
    # And afterwards, until the owner allows it again.
    assert {standing(m, owner_runs=True) for m in everything} == {OTHERS}
    assert allow_again(w.client, w.headers, w.agent_id).status_code == 200
    assert standing("POST", owner_runs=True) == 200


def test_somebody_starts_while_the_token_is_fetched(world: World) -> None:
    w = world
    w.edit_sign_in(oauth_token_expires_at=time.time() - 5)
    token = w.mcp.routes[f"POST {ISSUER}/token"]

    def slow(request: httpx.Request) -> httpx.Response:
        close_gate(w.agent_id)
        return token(request)

    w.mcp.routes[f"POST {ISSUER}/token"] = slow
    status, _ = w.refused()
    assert status in (403, 503)
    assert w.seen == []


# ── 7. Streams ──────────────────────────────────────────────────────────────


def test_a_stream_passes_as_it_comes(world: World) -> None:
    w = world

    async def scenario() -> None:
        with w.owner_runs():
            server, call = await _streaming(w)
            assert call.headers["content-type"] == "text/event-stream"
            assert call.headers["cache-control"] == "no-store"
            assert "content-length" not in call.headers
            server.say(b"data: 2")
            await call.until(lambda: call.body.endswith(b"data: 2"))
            server.say(b"\n\n", None)
            await call.end()
            assert call.body == b"data: 1\n\ndata: 2\n\n"
            assert server.closed

            # One that breaks off says so.
            server, call = await _streaming(w)
            server.say(httpx.ReadError("gone"))
            await call.end()
            assert call.body == b"data: 1\n\n" + plugin_mcp_proxy.CUT_COMMENT

    asyncio.run(scenario())


def test_an_environment_that_hangs_up_leaves_nothing_behind(world: World) -> None:
    w = world

    async def scenario() -> None:
        with w.owner_runs():
            server, call = await _streaming(w)
            call.hang_up.set()
            await call.end()
            assert server.closed and not plugin_mcp_proxy._open

            # Before there is an answer ...
            waiting = asyncio.Event()
            asked = asyncio.Event()

            async def forever(request: httpx.Request) -> httpx.Response:
                asked.set()
                await waiting.wait()
                return httpx.Response(200)

            with patch(
                "app.services.common.pinned_http.transport", httpx.MockTransport(forever)
            ):
                call = Call(w)
                await call.until(asked.is_set)
                call.hang_up.set()
                await call.end()
            assert not plugin_mcp_proxy._open and not run_gate._watchers

            # ... and when it no longer reads, but stays.
            server, call = await _streaming(w)
            call.takes.clear()
            server.say(b"data: 2\n\n")
            await asyncio.sleep(0.1)
            with patch("app.api.routes.plugin_mcp_proxy._LAST_WORDS_SECONDS", 0.1):
                close_gate(w.agent_id)
                await call.end()
            assert server.closed and call.body == b"data: 1\n\n"

    asyncio.run(scenario())


def test_a_request_that_is_cancelled_leaves_nothing_behind(world: World) -> None:
    w = world

    async def scenario() -> None:
        with w.owner_runs():
            server, call = await _streaming(w)
            call.task.cancel()
            await asyncio.wait({call.task})
            assert server.closed and not plugin_mcp_proxy._open

    asyncio.run(scenario())


# ── 8. The gate closes while something is open ──────────────────────────────


@pytest.mark.parametrize("method", ["POST", "GET"])
def test_somebody_elses_run_cuts_what_is_open(world: World, method: str) -> None:
    w = world

    async def scenario() -> None:
        with w.owner_runs():
            server, call = await _streaming(w, method)
            with w.somebody_runs():
                server.say(b"data: secret\n\n")
                await call.end()
        assert call.body == b"data: 1\n\n" + plugin_mcp_proxy.CUT_COMMENT
        assert server.closed

    asyncio.run(scenario())


def test_the_end_of_the_owners_run_cuts_a_call_only(world: World) -> None:
    w = world

    async def scenario() -> None:
        with w.owner_runs():
            with w.owner_runs():  # Another of the owner's turns.
                to_call, call = await _streaming(w)
                standing, stream = await _streaming(w, "GET")
            to_call.say(b"data: 2\n\n")
            await call.until(lambda: call.body.endswith(b"2\n\n"))
        await call.end()
        assert call.body.endswith(plugin_mcp_proxy.CUT_COMMENT)
        standing.say(b"data: 2\n\n")
        await stream.until(lambda: stream.body.endswith(b"2\n\n"))
        # Even so it doesn't see somebody else's run.
        close_gate(w.agent_id)
        await stream.end()
        assert stream.body.endswith(plugin_mcp_proxy.CUT_COMMENT)

    asyncio.run(scenario())


# ── 9. What the environment is told ─────────────────────────────────────────


def _manifest(w: World) -> dict:
    w.db.expire_all()
    return LLMPluginService.build_plugin_manifest(w.db, uuid.UUID(w.agent_id))


def test_the_manifest_names_only_managed_servers(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    (entry,) = _manifest(w)["plugins"]
    assert entry["mcp"] == {"acme": {"mode": "proxy", "link_id": w.link_id}}
    w.client.delete(w.sign_in_url, headers=w.headers)
    (hidden,) = _manifest(w)["plugins"]
    assert hidden["mcp"] == {"acme": {"mode": "hidden", "link_id": w.link_id}}

    monkeypatch.setattr(settings, "PLUGIN_MCP_ENABLED", False)
    off = _manifest(w)
    del entry["mcp"]
    assert off["plugins"] == [entry] and set(off) == {"plugins", "allowed_tools", "github"}


def test_a_turn_is_told_that_the_servers_are_open(world: World) -> None:
    w = world
    session_id = create_session_via_api(w.client, w.headers, w.agent_id)["id"]

    def told() -> bool:
        stub = StubAgentEnvConnector(response_text="ok")
        with patch("app.services.sessions.message_service.agent_env_connector", stub):
            send_message(w.client, w.headers, session_id, "hi")
            drain_tasks()
        (call,) = stub.stream_calls
        state = call["payload"]["session_state"]
        assert state.get("plugin_mcp_open", True) is True
        return "plugin_mcp_open" in state

    assert told()
    close_gate(w.agent_id)
    assert not told()
    assert allow_again(w.client, w.headers, w.agent_id).status_code == 200
    assert told()
    w.client.delete(w.sign_in_url, headers=w.headers)
    assert not told()


# ── 10. Hostile and slow servers, memory ────────────────────────────────────


def test_a_header_that_cannot_be_passed_on_leaves_nothing_behind(world: World) -> None:
    w = world
    for headers in (
        [(b"content-type", "text/event-stream; x=\U0001f600".encode())],
        [(b"content-type", b"text/event-stream"), (b"mcp-session-id", "caf\u20ac".encode())],
    ):
        w.serve(lambda _, h=headers: httpx.Response(200, headers=h, content=b""))
        for _ in range(plugin_mcp_proxy.MAX_OPEN_PER_ENVIRONMENT + 1):
            assert w.refused() == (502, "unreachable")
    # The fixture checks that no place or watcher is left.


def test_a_whole_answer_keeps_its_place_until_it_is_sent(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api.routes import plugin_mcp_proxy as route

    def exchange_of() -> Any:
        target = plugin_mcp_proxy.ProxyTarget(
            agent_id=uuid.UUID(w.agent_id),
            owner_id=uuid.UUID(w.owner["id"]),
            environment_id=uuid.uuid4(),
            link_id=uuid.UUID(w.link_id),
            server="acme",
            url=URL,
        )
        exchange = plugin_mcp_proxy.PluginMcpExchange(target, "GET")
        exchange.status_code = 200
        return exchange

    async def receive() -> dict:
        return {"type": "http.disconnect"}

    async def scenario() -> None:
        # The place is held while the body goes out, and freed after.
        held: list[bool] = []

        async def send(message: dict) -> None:
            held.append(bool(plugin_mcp_proxy._open))

        answer = route._BufferedAnswer(exchange_of(), b"x")
        await answer({"type": "http"}, receive, send)
        assert held and all(held)
        assert not plugin_mcp_proxy._open

        # A client that never takes the body does not hold it for ever.
        monkeypatch.setattr(route, "_SEND_DEADLINE_SECONDS", 0.05)

        async def stuck(message: dict) -> None:
            await asyncio.sleep(60)

        answer = route._BufferedAnswer(exchange_of(), b"x")
        await answer({"type": "http"}, receive, stuck)
        assert not plugin_mcp_proxy._open

    w = world
    asyncio.run(scenario())


def test_get_and_delete_send_no_body(world: World) -> None:
    w = world
    for method in ("GET", "DELETE"):
        w.seen.clear()
        assert w.ask(method, content=b"smuggled").status_code == 200
        assert w.seen[-1].content == b""


def test_standing_streams_have_a_count_of_their_own(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    monkeypatch.setattr(plugin_mcp_proxy, "MAX_OPEN_PER_ENVIRONMENT", 1)

    async def scenario() -> None:
        with w.owner_runs():
            call_server, call = await _streaming(w)
            standing, stream = await _streaming(w, "GET")  # Not refused.
            more = Call(w, "GET")
            await more.end()
            assert more.status == 429
            call_server.say(None)
            standing.say(None)
            await call.end()
            await stream.end()

    asyncio.run(scenario())


def test_an_open_stream_is_cut_when_what_let_it_open_ends(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    monkeypatch.setattr(plugin_mcp_proxy, "RECHECK_SECONDS", 0.2)

    async def scenario() -> None:
        with w.owner_runs():
            server, call = await _streaming(w, "GET")
            # The flag goes off (as a sign-out or an uninstall would also do).
            monkeypatch.setattr(plugin_mcp_proxy, "mcp_enabled", lambda: False)
            await call.end()
            assert call.body.endswith(plugin_mcp_proxy.CUT_COMMENT)
            assert server.closed

    asyncio.run(scenario())


def test_buffered_answers_have_a_budget_for_all(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    monkeypatch.setattr(plugin_mcp_proxy, "MAX_BUFFERED_BYTES", 1000)

    async def scenario() -> None:
        with w.owner_runs():
            slow = Server()
            w.serve(lambda _: httpx.Response(200, stream=slow))
            first = Call(w)
            slow.say(b"x" * 600)
            await first.until(lambda: plugin_mcp_proxy._buffered_bytes == 600)
            fast = Server()
            w.serve(lambda _: httpx.Response(200, stream=fast))
            second = Call(w)
            fast.say(b"y" * 600)
            await second.end()
            assert second.status == 429 and json.loads(second.body)["code"] == "busy"
            slow.say(None)
            await first.end()
            assert first.status == 200 and len(first.body) == 600
            assert plugin_mcp_proxy._buffered_bytes == 0

    asyncio.run(scenario())


def test_one_environment_cannot_fill_the_budget_of_all(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    monkeypatch.setattr(plugin_mcp_proxy, "MAX_BUFFERED_BYTES_PER_ENVIRONMENT", 1000)

    async def scenario() -> None:
        with w.owner_runs():
            slow = Server()
            w.serve(lambda _: httpx.Response(200, stream=slow))
            first = Call(w)
            slow.say(b"x" * 600)
            await first.until(lambda: plugin_mcp_proxy._buffered_bytes == 600)
            fast = Server()
            w.serve(lambda _: httpx.Response(200, stream=fast))
            second = Call(w)
            fast.say(b"y" * 600)
            await second.end()
            assert second.status == 429 and json.loads(second.body)["code"] == "busy"
            slow.say(None)
            await first.end()
            assert first.status == 200
            assert plugin_mcp_proxy._buffered_bytes == 0
            assert not plugin_mcp_proxy._buffered_by_environment

    asyncio.run(scenario())


def test_a_whole_answer_is_sent_in_parts_and_the_first_is_under_the_deadline(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api.routes import plugin_mcp_proxy as route

    w = world

    def exchange_of() -> Any:
        target = plugin_mcp_proxy.ProxyTarget(
            agent_id=uuid.UUID(w.agent_id),
            owner_id=uuid.UUID(w.owner["id"]),
            environment_id=uuid.uuid4(),
            link_id=uuid.UUID(w.link_id),
            server="acme",
            url=URL,
        )
        exchange = plugin_mcp_proxy.PluginMcpExchange(target, "GET")
        exchange.status_code = 200
        return exchange

    async def receive() -> dict:
        return {"type": "http.disconnect"}

    async def scenario() -> None:
        sent: list[dict] = []

        async def send(message: dict) -> None:
            sent.append(message)

        content = b"x" * (route._SEND_CHUNK_BYTES * 2 + 5)
        await route._BufferedAnswer(exchange_of(), content)({"type": "http"}, receive, send)
        bodies = [m for m in sent if m["type"] == "http.response.body"]
        assert b"".join(m["body"] for m in bodies) == content
        assert all(len(m["body"]) <= route._SEND_CHUNK_BYTES for m in bodies)
        assert [m["more_body"] for m in bodies][-1] is False
        assert len(bodies) > 2

        # A stream whose first send never returns is still ended.
        monkeypatch.setattr(plugin_mcp_proxy, "TOTAL_SECONDS", 0.05)
        monkeypatch.setattr(route, "_LAST_WORDS_SECONDS", 0.05)

        async def stuck(message: dict) -> None:
            await asyncio.sleep(60)

        answer = route._StreamedAnswer(exchange_of())
        await asyncio.wait_for(answer({"type": "http"}, receive, stuck), 5)
        assert not plugin_mcp_proxy._open

    asyncio.run(scenario())


def test_an_answer_that_trickles_is_cut_off(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    monkeypatch.setattr(plugin_mcp_proxy, "ANSWER_SECONDS", 0.5)

    async def scenario() -> None:
        with w.owner_runs():
            slow = Server()
            w.serve(lambda _: httpx.Response(200, stream=slow))
            call = Call(w)

            async def trickle() -> None:
                while True:
                    slow.say(b".")
                    await asyncio.sleep(0.05)

            trickling = asyncio.create_task(trickle())
            await call.end()
            trickling.cancel()
            assert call.status == 502 and slow.closed
            assert plugin_mcp_proxy._buffered_bytes == 0

    asyncio.run(scenario())
