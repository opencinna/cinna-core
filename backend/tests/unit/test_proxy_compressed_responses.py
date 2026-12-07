"""Unit tests: proxied responses, compressed and streamed.

``DockerEnvironmentAdapter`` and env-core's ``agent_api_proxy`` pass bodies on
decoded, so a compressed upstream's Content-Length must not be passed on with
them: the server then aborts the response ("peer closed connection without
sending complete message body"). Uncompressed and HEAD responses keep theirs.
Both agent API hops also pass each chunk on as it arrives (live event streams),
and env-core counts each one as activity.

No Docker daemon and no container: ``httpx.AsyncClient`` is given a
``MockTransport`` upstream, which serves the adapter and env-core alike.

Run: docker compose exec backend python -m pytest tests/unit/test_proxy_compressed_responses.py -q
"""

from __future__ import annotations

import asyncio
import functools
import gzip
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

# sys.path to app_core_base is set by tests/unit/conftest.py
from core.server import routes as env_routes

from app.services.environments.adapters.docker_adapter import DockerEnvironmentAdapter

BODY = b'{"rows": "' + b"x" * 2000 + b'"}'
EVENTS = [b"data: 1\n\n", b"data: 2\n\n"]


class _Upstream:
    """Answers every request with ``BODY``, gzipped when ``compress`` is set
    (whatever Accept-Encoding says). HEAD gets the same headers and no body.

    With ``gate`` set it streams ``EVENTS`` instead, and produces the second one
    only once the gate is opened."""

    def __init__(self) -> None:
        self.compress = False
        self.gate: asyncio.Event | None = None
        self.requests: list[httpx.Request] = []

    @property
    def wire(self) -> bytes:
        return gzip.compress(BODY, mtime=0) if self.compress else BODY

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.gate is not None:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=self._gated_events(self.gate),
            )
        wire = self.wire
        headers = {"Content-Type": "application/json", "Content-Length": str(len(wire))}
        if self.compress:
            headers["Content-Encoding"] = "gzip"

        async def body() -> AsyncIterator[bytes]:
            if request.method != "HEAD":
                yield wire

        return httpx.Response(200, headers=headers, content=body())

    @staticmethod
    async def _gated_events(gate: asyncio.Event) -> AsyncIterator[bytes]:
        yield EVENTS[0]
        await gate.wait()
        yield EVENTS[1]


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> _Upstream:
    fake = _Upstream()
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(fake.handle)),
    )
    return fake


@pytest.fixture
def adapter(upstream: _Upstream, monkeypatch: pytest.MonkeyPatch) -> DockerEnvironmentAdapter:
    monkeypatch.setattr("docker.from_env", lambda *args, **kwargs: MagicMock())
    return DockerEnvironmentAdapter(
        env_id=uuid.uuid4(), env_dir=Path("/nonexistent"), port=8000, auth_token="t"
    )


@pytest.fixture
def env_core(upstream: _Upstream, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """env-core's proxy route (no auth) with a running child."""
    supervisor = SimpleNamespace(
        boot_error=None,
        ensure_running=AsyncMock(return_value=True),
        mark_activity=MagicMock(),
    )
    monkeypatch.setattr(env_routes, "_AGENT_API_AVAILABLE", True)
    monkeypatch.setattr(env_routes, "_agent_api_supervisor", supervisor)
    monkeypatch.setattr(env_routes, "_AGENT_API_CHILD_BASE_URL", "http://child")
    app = FastAPI()
    app.add_api_route(
        "/proxy/{path:path}",
        env_routes.agent_api_proxy,
        methods=["GET", "HEAD"],
        response_model=None,
    )
    return TestClient(app)


def _proxy(
    adapter: DockerEnvironmentAdapter,
    *,
    stream: bool,
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> tuple[dict[str, str], bytes]:
    async def call() -> tuple[dict[str, str], bytes]:
        _, resp_headers, body = await adapter.proxy_agent_api(
            method, "orders", headers=headers, stream=stream
        )
        if stream:
            body = b"".join([chunk async for chunk in body])
        return resp_headers, body

    return asyncio.run(call())


# ── Adapter: proxy_agent_api ─────────────────────────────────────────────────


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "headers",
    [None, {"accept-encoding": "gzip"}, {"Accept-Encoding": "br", "ACCEPT-ENCODING": "gzip"}],
)
def test_agent_api_request_always_asks_for_identity(
    adapter: DockerEnvironmentAdapter,
    upstream: _Upstream,
    headers: dict[str, str] | None,
    stream: bool,
) -> None:
    """Exactly one Accept-Encoding, whatever the caller sent. This is what keeps
    containers on an older env-core working."""
    _proxy(adapter, stream=stream, headers=headers)
    [request] = upstream.requests
    assert request.headers.get_list("accept-encoding") == ["identity"]


@pytest.mark.parametrize("stream", [False, True])
def test_agent_api_content_length(
    adapter: DockerEnvironmentAdapter, upstream: _Upstream, stream: bool
) -> None:
    headers, body = _proxy(adapter, stream=stream)
    assert (headers["content-length"], body) == (str(len(BODY)), BODY)
    headers, body = _proxy(adapter, stream=stream, method="HEAD")
    assert (headers["content-length"], body) == (str(len(BODY)), b"")

    upstream.compress = True
    headers, body = _proxy(adapter, stream=stream)
    assert body == BODY
    assert headers == {"content-type": "application/json"}


# ── Adapter: webapp and workspace files ──────────────────────────────────────


def test_webapp_file_content_length(
    adapter: DockerEnvironmentAdapter, upstream: _Upstream
) -> None:
    _, headers, body = asyncio.run(adapter.get_webapp_file("app.js"))
    assert (headers["content-length"], body) == (str(len(BODY)), BODY)

    upstream.compress = True
    _, headers, body = asyncio.run(adapter.get_webapp_file("app.js"))
    assert body == BODY
    assert "content-length" not in headers


def test_workspace_item_size_is_unknown_when_compressed(
    adapter: DockerEnvironmentAdapter, upstream: _Upstream
) -> None:
    async def fetch() -> tuple[int | None, bytes]:
        meta, stream = await adapter.fetch_workspace_item_with_meta("a.json")
        return meta.size, b"".join([chunk async for chunk in stream])

    assert asyncio.run(fetch()) == (len(BODY), BODY)
    upstream.compress = True
    assert asyncio.run(fetch()) == (None, BODY)


# ── env-core: agent_api_proxy ────────────────────────────────────────────────


def test_env_core_keeps_an_uncompressed_content_length(env_core: TestClient) -> None:
    response = env_core.get("/proxy/orders")
    assert response.content == BODY
    assert response.headers["content-length"] == str(len(BODY))
    assert env_core.head("/proxy/orders").headers["content-length"] == str(len(BODY))


def test_env_core_serves_a_child_that_compresses_despite_identity(
    env_core: TestClient, upstream: _Upstream
) -> None:
    upstream.compress = True
    response = env_core.get("/proxy/orders", headers={"Accept-Encoding": "identity"})
    assert upstream.requests[0].headers["accept-encoding"] == "identity"
    assert response.content == BODY
    assert "content-length" not in response.headers

    head = env_core.head("/proxy/orders", headers={"Accept-Encoding": "identity"})
    assert (head.status_code, head.content) == (200, b"")
    assert "content-length" not in head.headers


# ── Both hops: live streams ──────────────────────────────────────────────────


async def _assert_first_event_is_not_held_back(
    upstream: _Upstream, open_stream: Callable[[], Awaitable[AsyncIterator[bytes]]]
) -> None:
    """The first event must come through while the second does not exist yet.
    A proxy that buffers waits for the closed gate, so the timeout fails it."""
    upstream.gate = asyncio.Event()
    async with asyncio.timeout(5):
        stream = await open_stream()
        assert await anext(stream) == EVENTS[0]
        upstream.gate.set()
        assert [chunk async for chunk in stream] == EVENTS[1:]


def test_adapter_passes_each_chunk_on_as_it_arrives(
    adapter: DockerEnvironmentAdapter, upstream: _Upstream
) -> None:
    async def open_stream() -> AsyncIterator[bytes]:
        _, _, stream = await adapter.proxy_agent_api("GET", "events", stream=True)
        return stream

    asyncio.run(_assert_first_event_is_not_held_back(upstream, open_stream))


async def _open_env_core_stream() -> AsyncIterator[bytes]:
    """Calls the route function: TestClient only returns finished bodies."""

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "server": ("env-core", 8000),
        "path": "/proxy/events",
        "query_string": b"",
        "headers": [],
    }
    response = await env_routes.agent_api_proxy("events", Request(scope, receive))
    return response.body_iterator


@pytest.mark.usefixtures("env_core")
def test_env_core_passes_each_chunk_on_as_it_arrives(upstream: _Upstream) -> None:
    asyncio.run(_assert_first_event_is_not_held_back(upstream, _open_env_core_stream))


@pytest.mark.usefixtures("env_core")
def test_env_core_marks_activity_while_a_stream_flows(upstream: _Upstream) -> None:
    """Otherwise the idle reaper stops the child in the middle of the stream."""
    mark_activity = env_routes._agent_api_supervisor.mark_activity

    async def run() -> None:
        upstream.gate = asyncio.Event()
        async with asyncio.timeout(5):
            stream = await _open_env_core_stream()
            for event in EVENTS:
                mark_activity.reset_mock()
                assert await anext(stream) == event
                mark_activity.assert_called_once_with()
                upstream.gate.set()

    asyncio.run(run())
