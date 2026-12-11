"""
A plugin's MCP servers that Cinna signs in to: the way from the engine to them.

The plugin manifest names them (``mcp``). The engines get a copy of the plugin
(plugin_staging.py) in which such a server is this relay, or is left out. The
relay passes a request on to Cinna, which knows the sign-in, and streams the
answer back. It adds the environment's token itself, so no file holds it.

While Cinna refuses (somebody other than the owner is using the agent, say), the
relay answers as a server with no tools, so a turn neither stalls nor fails.
"""

import asyncio
import ipaddress
import json
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Iterator
from contextlib import suppress
from typing import Any, Literal, TypeVar
from urllib.parse import quote, urlsplit

import anyio
import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..agent_token import current_agent_token
from . import github_access

logger = logging.getLogger(__name__)

T = TypeVar("T")
Mode = Literal["proxy", "hidden"]

MODES = ("proxy", "hidden")
PATH = "/plugin-mcp"
# Outside the workspace: it is published with a bundle.
STATE_FILE = github_access.RUN_DIR / "plugin_mcp.json"

REFUSED_HEADER = "x-cinna-plugin-mcp"
# A comment Cinna ends a stream with that it cut short, maybe within an event.
_CUT_COMMENT = re.compile(rb"^: cinna-plugin-mcp cut", re.MULTILINE)

MAX_REQUEST_BYTES = 4 * 1024 * 1024
MAX_ANSWER_BYTES = 20 * 1024 * 1024
MAX_REFUSAL_BYTES = 64 * 1024
_MAX_VERSION = 32
# The read limit is longer than Cinna's own, so it is Cinna that ends a stream.
_TIMEOUT = httpx.Timeout(connect=10.0, read=330.0, write=60.0, pool=10.0)

_REQUEST_HEADERS = ("accept", "content-type", "last-event-id")
_REQUEST_HEADER_PREFIX = "mcp-"
_RESPONSE_HEADERS = ("content-type", "mcp-session-id")

_UNREACHABLE = "Cinna could not reach this server just now. Try again in a moment."
_HIDDEN = "Sign in to this server by the message box."
_CUT = "The connection to this server ended before it answered."
_TOO_LARGE = "That request is too large for this server."

# ── Which servers ───────────────────────────────────────────────────────────

# "<marketplace>/<plugin>" → server → {"mode", "link_id"}; None: not read yet.
_servers: dict[str, dict[str, dict[str, str]]] | None = None
# Staging runs in a thread, reading in the loop.
_servers_lock = threading.Lock()
# The engine was told that a server has no tools, and may remember it.
# ``_answered_empty``: Cinna says the server is closed to this run. The other
# refusals (Cinna not reached, a sign-in gone, too busy) may pass in a moment,
# so they ask for a restart no more often than ``SOFT_RESTART_SECONDS``.
_answered_empty = False
_answered_unsettled = False
_last_unsettled_restart: float | None = None
SOFT_RESTART_SECONDS = 600.0

# An answer to ``initialize`` that was refused carries one of these, and the
# engine's following requests with it are answered here, not passed on without
# a session of Cinna's. The message is what a tool call says.
_EMPTY_SESSION = "cinna-empty-"
_MAX_EMPTY_SESSIONS = 64
_empty_sessions: dict[str, str] = {}


def store(entries: list[dict]) -> None:
    """Keep what a plugin manifest says. Never raises."""
    global _servers
    built: dict[str, dict[str, dict[str, str]]] = {}
    for entry in entries:
        servers = _valid_servers(entry.get("mcp"))
        if servers and not entry.get("disabled"):
            built[_key(entry.get("marketplace_name"), entry.get("plugin_name"))] = servers
    with _servers_lock:
        _servers = built
    try:
        if built:
            STATE_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            github_access.write_atomically(STATE_FILE, json.dumps(built), 0o600)
        else:
            STATE_FILE.unlink(missing_ok=True)
    except OSError as exc:
        # In memory it is right until the next start, which pushes it again.
        logger.warning("Could not keep the plugins' MCP servers: %s", exc)


def servers_of(marketplace_name: Any, plugin_name: Any) -> dict[str, dict[str, str]]:
    """The servers of one plugin that Cinna signs in to."""
    return _load().get(_key(marketplace_name, plugin_name), {})


def _mode_of(link_id: str, server: str) -> Mode | None:
    for servers in _load().values():
        found = servers.get(server)
        if found is not None and found["link_id"] == link_id:
            return found["mode"]  # type: ignore[return-value]
    return None


def _load() -> dict[str, dict[str, dict[str, str]]]:
    global _servers
    with _servers_lock:
        if _servers is None:
            _servers = _read_servers()
        return _servers


def _read_servers() -> dict[str, dict[str, dict[str, str]]]:
    try:
        stored = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {key: _valid_servers(value) for key, value in stored.items()}
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError) as exc:
        logger.warning("Could not read the plugins' MCP servers: %s", exc)
    return {}


def _key(marketplace_name: Any, plugin_name: Any) -> str:
    return f"{marketplace_name}/{plugin_name}"


def _valid_servers(value: Any) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for server, entry in value.items() if isinstance(value, dict) else ():
        if not isinstance(entry, dict) or entry.get("mode") not in MODES:
            continue
        with suppress(ValueError):
            link_id = str(uuid.UUID(str(entry.get("link_id"))))
            found[server] = {"mode": entry["mode"], "link_id": link_id}
    return found


def relay_url(link_id: str, server: str) -> str:
    port = int(os.getenv("AGENT_PORT") or 8000)
    return f"http://127.0.0.1:{port}{_relay_path(link_id, server)}"


def _relay_path(link_id: str, server: str) -> str:
    return f"{PATH}/{link_id}/{quote(server, safe='')}"


def take_answered_empty() -> bool:
    """Whether an engine that was told "no tools" is to start afresh.

    Always when Cinna said the server is closed; for the other refusals, at most
    every ``SOFT_RESTART_SECONDS``.
    """
    global _answered_empty, _answered_unsettled, _last_unsettled_restart
    closed, unsettled = _answered_empty, _answered_unsettled
    _answered_empty = False
    if closed:
        _answered_unsettled = False
        return True
    now = time.monotonic()
    if unsettled and (
        _last_unsettled_restart is None
        or now - _last_unsettled_restart >= SOFT_RESTART_SECONDS
    ):
        _answered_unsettled = False
        _last_unsettled_restart = now
        return True
    return False


# ── The relay ───────────────────────────────────────────────────────────────

router = APIRouter(tags=["plugin-mcp"])


class _Gone(Exception):
    """The engine hung up."""


@router.api_route(
    PATH + "/{link_id}/{server}",
    methods=["GET", "POST", "DELETE"],
    include_in_schema=False,
)
async def relay(request: Request, link_id: str, server: str) -> Response:
    """Pass one MCP request of an engine on to Cinna."""
    if not _is_local(request):
        return JSONResponse({"detail": "Not allowed"}, status_code=403)
    mode = _mode_of(link_id, server)
    if mode is None:
        return JSONResponse({"detail": "Not found"}, status_code=404)
    body = b""
    if request.method == "POST":
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_REQUEST_BYTES:
                return JSONResponse({"detail": _TOO_LARGE}, status_code=413)
    if mode == "hidden":
        return _empty_server(request.method, body, server, _HIDDEN)
    session = request.headers.get("mcp-session-id", "")
    if session.startswith(_EMPTY_SESSION) and not _asks(body, ("initialize",)):
        if request.method == "DELETE":
            _empty_sessions.pop(session, None)
        message = _empty_sessions.get(session, _UNREACHABLE)
        return _empty_server(request.method, body, server, message)
    try:
        return await _pass_on(request, link_id, server, body)
    except _Gone:
        return Response(status_code=499)
    except httpx.HTTPError as exc:
        logger.warning("Plugin MCP: Cinna not reached: %s", type(exc).__name__)
        return _refused(request.method, body, server, _UNREACHABLE)


def _is_local(request: Request) -> bool:
    """Whether a program in this container asks, and not a web page in it.

    The port is open to the other containers of the network.
    """
    try:
        peer = ipaddress.ip_address(request.client.host if request.client else "")
    except ValueError:
        return False
    peer = getattr(peer, "ipv4_mapped", None) or peer
    if not peer.is_loopback or "origin" in request.headers:
        return False
    # A page whose own name was made to point here still sends its own name.
    try:
        host = urlsplit(f"//{request.headers.get('host', '')}").hostname
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False)


async def _pass_on(
    request: Request, link_id: str, server: str, body: bytes
) -> Response:
    token = current_agent_token()
    if not token:
        return _refused(request.method, body, server, _UNREACHABLE)
    backend = os.getenv("BACKEND_URL", "http://host.docker.internal:8000").rstrip("/")
    url = f"{backend}/api/v1/agent{_relay_path(link_id, server)}"
    headers = {
        name: value
        for name, value in request.headers.items()
        if (name in _REQUEST_HEADERS or name.startswith(_REQUEST_HEADER_PREFIX))
        and not (name == "mcp-session-id" and value.startswith(_EMPTY_SESSION))
    }
    headers |= {
        "authorization": f"Bearer {token}",
        "x-agent-env-id": os.getenv("ENV_ID", ""),
        "accept-encoding": "identity",
    }
    client = _client()
    streaming = False
    try:
        outgoing = client.build_request(
            request.method, url, headers=headers, content=body or None
        )
        answer = await _unless_gone(request, client.send(outgoing, stream=True))
        if _is_refusal(answer):
            closed, message = await _refusal(request, answer)
            return _refused(request.method, body, server, message, closed=closed)
        passed = {
            name: answer.headers[name]
            for name in _RESPONSE_HEADERS
            if name in answer.headers
        }
        if not passed.get("content-type", "").lower().startswith("text/event-stream"):
            content = await _unless_gone(request, _read(answer, MAX_ANSWER_BYTES))
            if content is None:
                return _refused(request.method, body, server, _UNREACHABLE)
            return Response(content, answer.status_code, passed)
        streaming = True
        return _Streamed(
            _events(answer, _request_ids(body)), answer, client, passed
        )
    finally:
        if not streaming:
            await client.aclose()


def _is_refusal(answer: httpx.Response) -> bool:
    # Cinna says which refusals are its own. A 401 would start the engine's own
    # sign-in, and a server that fails would be dropped for the turn.
    return (
        REFUSED_HEADER in answer.headers
        or answer.status_code in (401, 403)
        or answer.status_code >= 500
    )


async def _refusal(request: Request, answer: httpx.Response) -> tuple[bool, str]:
    """Whether Cinna says the server is closed to this run, and what to say."""
    if REFUSED_HEADER not in answer.headers:
        return False, _UNREACHABLE
    try:
        content = await _unless_gone(request, _read(answer, MAX_REFUSAL_BYTES))
        said = json.loads(content or b"")
        message = said["message"]
        closed = answer.status_code == 403 and said.get("code") == "unavailable"
    except (httpx.HTTPError, ValueError, RecursionError, KeyError, TypeError, AttributeError):
        return False, _UNREACHABLE
    return closed, message if isinstance(message, str) and message else _UNREACHABLE


async def _read(answer: httpx.Response, limit: int) -> bytes | None:
    """The whole answer; None when it is longer than ``limit``."""
    content = bytearray()
    async for chunk in answer.aiter_bytes():
        content += chunk
        if len(content) > limit:
            return None
    return bytes(content)


async def _unless_gone(request: Request, work: Awaitable[T]) -> T:  # noqa: UP047 (Python 3.11)
    """``work``, cancelled when the engine hangs up."""

    async def gone() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    task = asyncio.ensure_future(work)
    hang_up = asyncio.create_task(gone())
    try:
        await asyncio.wait({task, hang_up}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            raise _Gone()
        return task.result()
    finally:
        for each in (task, hang_up):
            each.cancel()
        await asyncio.wait({task, hang_up})


class _Streamed(StreamingResponse):
    """Closes the connection to Cinna when it ends, however it ends."""

    def __init__(
        self,
        content: AsyncIterator[bytes],
        answer: httpx.Response,
        client: httpx.AsyncClient,
        headers: dict[str, str],
    ) -> None:
        super().__init__(content, answer.status_code, headers)
        self._answer, self._client = answer, client

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._answer.aclose()
                await self._client.aclose()


# ── A stream of answers ─────────────────────────────────────────────────────

# Two line ends; a CR LF is one.
_EVENT_END = re.compile(rb"(?:\r\n|\r(?!\n)|\n){2}")


async def _events(answer: httpx.Response, waiting: set[Any]) -> AsyncIterator[bytes]:
    """The stream, event by event.

    An engine waits for ever for a request whose stream ended without an answer
    (OpenCode does), so one that was cut short ends with an error for each of
    ``waiting``, the ids of the requests it was to answer.
    """
    buffer = bytearray()
    cut = resumable = False
    try:
        chunks = answer.aiter_bytes()
        finished = False
        while not finished:
            # An end may be split between two chunks.
            searched = max(0, len(buffer) - 4)
            chunk = await anext(chunks, None)
            finished = chunk is None
            buffer += chunk or b""
            done = 0
            for event in _complete_events(buffer, searched, finished):
                done += len(event)
                if _CUT_COMMENT.search(event):
                    cut = True
                    continue
                resumable = resumable or re.search(rb"^id:", event, re.M) is not None
                if waiting:
                    waiting -= _answered(event)
                yield event
            del buffer[:done]
            if cut or len(buffer) > MAX_ANSWER_BYTES:
                cut = True
                break
    except httpx.HTTPError as exc:
        logger.warning("Plugin MCP: a stream broke off: %s", type(exc).__name__)
        cut = True
    # A server that gave its events ids may end a stream that the engine then
    # asks for again.
    if cut or not resumable:
        for request_id in waiting:
            yield _event(_error(request_id, -32000, _CUT))


def _complete_events(
    buffer: bytearray, searched: int, finished: bool
) -> Iterator[bytes]:
    """The events in ``buffer``, each with its end.

    A CR at the very end may be the half of a CR LF, so that end waits for more,
    unless the stream is over.
    """
    done = 0
    while found := _EVENT_END.search(buffer, max(searched, done)):
        if found.end() == len(buffer) and buffer.endswith(b"\r") and not finished:
            return
        yield bytes(buffer[done : found.end()])
        done = found.end()


def _request_ids(body: bytes) -> set[Any]:
    try:
        messages = json.loads(body) if body else []
    except (ValueError, RecursionError):
        return set()
    return {
        message["id"]
        for message in (messages if isinstance(messages, list) else [messages])
        if isinstance(message, dict)
        and "method" in message
        and isinstance(message.get("id"), (str, int))
    }


def _answered(event: bytes) -> set[Any]:
    """The ids of the requests ``event`` answers."""
    data = b"\n".join(
        line[5:].removeprefix(b" ")
        for line in event.splitlines()
        if line.startswith(b"data:")
    )
    try:
        messages = json.loads(data) if data else []
    except (ValueError, RecursionError):
        return set()
    return {
        message["id"]
        for message in (messages if isinstance(messages, list) else [messages])
        if isinstance(message, dict)
        and "method" not in message
        and isinstance(message.get("id"), (str, int))
    }


def _event(message: dict) -> bytes:
    return b"event: message\ndata: " + json.dumps(message).encode() + b"\n\n"


# ── The empty server ────────────────────────────────────────────────────────


def _refused(
    method: str, body: bytes, server: str, message: str, *, closed: bool = False
) -> Response:
    """An empty server, for now: the next run may find it open.

    ``closed``: Cinna said the server is closed to this run.
    """
    global _answered_empty, _answered_unsettled
    if method == "POST" and _asks(body, _TOOL_METHODS):
        if closed:
            _answered_empty = True
        else:
            _answered_unsettled = True
    response = _empty_server(method, body, server, message)
    if method == "POST" and response.status_code == 200 and _asks(body, ("initialize",)):
        # What follows is for the empty server, not Cinna, which has no session.
        session = _EMPTY_SESSION + uuid.uuid4().hex
        _empty_sessions[session] = message
        while len(_empty_sessions) > _MAX_EMPTY_SESSIONS:
            del _empty_sessions[next(iter(_empty_sessions))]
        response.headers["mcp-session-id"] = session
    return response


_TOOL_METHODS = ("initialize", "server/discover", "tools/list")


def _asks(body: bytes, methods: tuple[str, ...]) -> bool:
    try:
        messages = json.loads(body)
    except (ValueError, RecursionError):
        return False
    return any(
        isinstance(message, dict) and message.get("method") in methods
        for message in (messages if isinstance(messages, list) else [messages])
    )


def _empty_server(method: str, body: bytes, server: str, message: str) -> Response:
    """What a server with no tools answers; a tool call gets ``message``."""
    if method == "GET":
        return Response(status_code=405, headers={"allow": "POST, DELETE"})
    if method == "DELETE":
        return Response(status_code=200)
    try:
        asked = json.loads(body)
    except (ValueError, RecursionError):
        return JSONResponse(_error(None, -32700, "Parse error"), status_code=400)
    if isinstance(asked, list):
        answers = [a for m in asked if (a := _empty_answer(m, server, message))]
        return JSONResponse(answers) if answers else Response(status_code=202)
    answer = _empty_answer(asked, server, message)
    return JSONResponse(answer) if answer else Response(status_code=202)


def _empty_answer(asked: Any, server: str, message: str) -> dict | None:
    """The answer to one JSON-RPC message; None when it wants none."""
    if not isinstance(asked, dict):
        return _error(None, -32600, "Invalid Request")
    if "id" not in asked or "method" not in asked:
        return None
    method = asked["method"]
    if method == "initialize":
        params = asked.get("params")
        version = params.get("protocolVersion") if isinstance(params, dict) else None
        if not isinstance(version, str) or not 0 < len(version) <= _MAX_VERSION:
            version = "2025-06-18"
        result: dict[str, Any] = {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": server, "version": "0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": []}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": message}], "isError": True}
    else:
        return _error(asked["id"], -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": asked["id"], "result": result}


def _error(request_id: Any, code: int, message: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }
