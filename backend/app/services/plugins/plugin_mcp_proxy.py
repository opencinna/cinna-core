"""The way from an agent's environment to the MCP servers of its plugins.

The environment never holds the owner's token for such a server: it sends the
request here, and Cinna adds the token. It does so under the same rule as it
hands out GitHub tokens (``run_gate``), asked for every request:

* A call (POST) needs a run by the owner, and nobody else to have used the agent.
* An engine's standing stream (GET) and the end of its session (DELETE) need
  only the latter, so a stream outlives the owner's turn.

What is open when that changes is cut: a standing stream when somebody else
starts a run, the answer to a call also when the owner's last run ends.
"""
import asyncio
import contextlib
import logging
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

import anyio
import httpx
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool

from app.models.agents.agent import Agent
from app.services.agents import run_gate
from app.services.common import pinned_http
from app.services.plugins.plugin_mcp_service import (
    SignIn,
    link_servers,
    load_sign_ins,
    mcp_enabled,
    state_of,
)
from app.services.plugins.plugin_mcp_tokens import (
    PluginMcpAccess,
    PluginMcpSignInNeeded,
    PluginMcpTokenService,
    PluginMcpUnavailable,
)
from app.services.plugins.plugin_repositories import enabled_links

logger = logging.getLogger(__name__)

T = TypeVar("T")

MAX_REQUEST_BYTES = 4 * 1024 * 1024
#: Of an answer that isn't a stream.
MAX_ANSWER_BYTES = 20 * 1024 * 1024
CONNECT_SECONDS = 10.0
IDLE_SECONDS = 300.0
TOTAL_SECONDS = 30 * 60.0
#: Calls, and apart from them standing streams and session ends.
MAX_OPEN_PER_ENVIRONMENT = 20
#: Of all answers that aren't streams, held in memory at once, in this process.
MAX_BUFFERED_BYTES = 100 * 1024 * 1024
#: The share of it that one environment may hold.
MAX_BUFFERED_BYTES_PER_ENVIRONMENT = 40 * 1024 * 1024
#: An answer that isn't a stream must be whole by then.
ANSWER_SECONDS = 120.0
#: How often what is open is checked again as a whole.
RECHECK_SECONDS = 30.0

#: Ends a stream that was cut short, maybe within an event: the environment
#: (``core/server/plugin_mcp.py``) drops that event and answers for the server.
CUT_COMMENT = b"\n: cinna-plugin-mcp cut\n\n"

# What passes; ``mcp-*`` are the protocol's own (session, version, method, ...).
_REQUEST_HEADERS = frozenset({"accept", "content-type", "last-event-id"})
_REQUEST_HEADER_PREFIX = "mcp-"
_RESPONSE_HEADERS = ("content-type", "mcp-session-id")

_OFF = "Signing in to MCP servers isn't available on this Cinna."
_NOT_DECLARED = "No plugin of this agent has a server of that name that Cinna signs in to."
_SIGN_IN = "Sign in to this server again by the message box."
_UNREACHABLE = "This server could not be reached. Try again in a moment."
_INTERRUPTED = "The connection to this server was closed before it answered."
_TOO_LARGE = "That request is too large for this server."
_BUSY = "Too many requests to plugins' servers at once. Try again in a moment."

_GATE_MESSAGES = {
    run_gate.RunRefusal.SOMEONE_ELSE: (
        "Someone other than the owner has used this agent, so Cinna doesn't connect "
        "it to this server. The owner can allow it again in the agent's Addons tab."
    ),
    run_gate.RunRefusal.NO_OWNER_RUN: (
        "Cinna connects this agent to this server only while its owner is running "
        "it. Ask the owner to say continue in a chat."
    ),
}

# Requests open now, by environment and whether it is a call. Only the event
# loop touches these.
_open: Counter[tuple[uuid.UUID, bool]] = Counter()
_buffered_bytes = 0
_buffered_by_environment: Counter[uuid.UUID] = Counter()


class ProxyRefusal(Exception):
    """Not passed on. ``message`` is for a person."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.message = message


class ExchangeCut(Exception):
    """The answer ends here, though the server may have more to say."""


@dataclass(frozen=True)
class ProxyTarget:
    """Who asks and for what, as plain values."""

    agent_id: uuid.UUID
    owner_id: uuid.UUID
    environment_id: uuid.UUID
    link_id: uuid.UUID
    server: str
    url: str


# ── Who may ─────────────────────────────────────────────────────────────────


def is_open(session: Session, agent: Agent) -> bool:
    """Whether the agent may now call a server its owner is signed in to."""
    if not mcp_enabled() or run_gate.refusal(session, agent) is not None:
        return False
    needs = [
        need for link in enabled_links(session, agent.id) for need in link_servers(link)
    ]
    sign_ins = load_sign_ins(session, agent.owner_id, needs)
    states = [state_of(need, sign_ins.get(need.url or "", SignIn())) for need in needs]
    return any(state.managed and state.status == "ready" for state in states)


def find_target(
    session: Session,
    *,
    agent: Agent,
    environment_id: uuid.UUID,
    link_id: str,
    server: str,
    method: str,
) -> ProxyTarget:
    """The server an environment may send this request to now. Database only.

    Raises:
        ProxyRefusal
    """
    if not mcp_enabled():
        raise ProxyRefusal(403, "unavailable", _OFF)
    needs = [
        (link.id, need)
        for link in enabled_links(session, agent.id)
        if str(link.id) == link_id
        for need in link_servers(link)
        if need.server == server
    ]
    if not needs:
        raise ProxyRefusal(403, "not_declared", _NOT_DECLARED)
    found_link_id, need = needs[0]
    sign_ins = load_sign_ins(session, agent.owner_id, [need])
    state = state_of(need, sign_ins.get(need.url or "", SignIn()))
    if not state.managed or need.url is None:
        raise ProxyRefusal(403, "not_declared", _NOT_DECLARED)
    refusal = run_gate.refusal(session, agent)
    if refusal is run_gate.RunRefusal.NO_OWNER_RUN and not _is_call(method):
        refusal = None
    if refusal is not None:
        raise ProxyRefusal(403, "unavailable", _GATE_MESSAGES[refusal])
    if state.status != "ready":
        raise ProxyRefusal(403, "sign_in", _SIGN_IN)
    return ProxyTarget(
        agent_id=agent.id,
        owner_id=agent.owner_id,
        environment_id=environment_id,
        link_id=found_link_id,
        server=need.server,
        url=need.url,
    )


def _is_call(method: str) -> bool:
    return method not in ("GET", "DELETE")


# ── One request ─────────────────────────────────────────────────────────────


class PluginMcpExchange:
    """One request to a server, from the token to the last byte of the answer.

    ``open`` sends it; then either ``content`` is the whole answer, or
    ``next_chunk`` reads it. ``close`` it whatever happens. Holds no database
    connection.
    """

    def __init__(self, target: ProxyTarget, method: str) -> None:
        """
        Raises:
            ProxyRefusal: too many are open.
        """
        self._target = target
        self._method = method
        self._started = time.monotonic()
        # Set when the answer isn't wanted or allowed any more.
        self._stopped = asyncio.Event()
        self._held = contextlib.ExitStack()
        self._client: httpx.AsyncClient | None = None
        self._response: httpx.Response | None = None
        self._chunks: AsyncIterator[bytes] | None = None
        self.status_code = 0
        self.headers: dict[str, str] = {}
        #: None: a stream.
        self.content: bytes | None = None
        self._buffered = 0
        slot = (target.environment_id, _is_call(method))
        if _open[slot] >= MAX_OPEN_PER_ENVIRONMENT:
            raise ProxyRefusal(429, "busy", _BUSY)
        _open[slot] += 1
        self._held.callback(_release, slot)
        self._held.callback(self._return_buffered)
        loop = asyncio.get_running_loop()
        # A run may start in another thread.
        self._held.enter_context(
            run_gate.watch(
                target.agent_id,
                lambda: loop.call_soon_threadsafe(self._stopped.set),
                needs_owner_run=_is_call(method),
            )
        )
        self._held.callback(loop.call_later(TOTAL_SECONDS, self._stopped.set).cancel)

    # ── Sending ─────────────────────────────────────────────────────────────

    async def open(
        self,
        headers: Mapping[str, str],
        body: AsyncIterable[bytes],
        hung_up: Callable[[], Awaitable[None]],
        check: Callable[[], ProxyTarget],
    ) -> None:
        """
        Args:
            hung_up: Returns when the environment has gone away. Not called
                before ``body`` is read.
            check: :func:`find_target` again, in a session of its own.

        Raises:
            ProxyRefusal
        """
        try:
            await self._open(headers, body, hung_up, check)
        except PluginMcpSignInNeeded:
            raise ProxyRefusal(403, "sign_in", _SIGN_IN) from None
        except (PluginMcpUnavailable, httpx.HTTPError, httpx.InvalidURL) as exc:
            logger.info("plugin mcp: not reached: %s", type(exc).__name__)
            raise ProxyRefusal(502, "unreachable", _UNREACHABLE) from None
        except ExchangeCut:
            raise ProxyRefusal(503, "unavailable", _INTERRUPTED) from None

    async def _open(
        self,
        headers: Mapping[str, str],
        body: AsyncIterable[bytes],
        hung_up: Callable[[], Awaitable[None]],
        check: Callable[[], ProxyTarget],
    ) -> None:
        content = await self._unless_stopped(self._read_request(body))
        waiting = asyncio.ensure_future(hung_up())
        waiting.add_done_callback(self._hung_up)
        self._held.callback(waiting.cancel)

        self._client = pinned_http.client(
            timeout=httpx.Timeout(IDLE_SECONDS, connect=CONNECT_SECONDS)
        )
        owner_id, url = self._target.owner_id, self._target.url
        access = await self._unless_stopped(
            PluginMcpTokenService.get_access(owner_id, url)
        )
        response = await self._send(headers, content, access, check)
        if response.status_code == 401:
            await response.aclose()
            access = await self._unless_stopped(
                PluginMcpTokenService.replace_refused(owner_id, url, access)
            )
            response = await self._send(headers, content, access, check)
            if response.status_code == 401:
                await run_in_threadpool(
                    PluginMcpTokenService.end_sign_in, owner_id, url, access
                )
                raise PluginMcpSignInNeeded()
        encoding = response.headers.get("content-encoding", "identity")
        # Redirects would take the token elsewhere; what is packed could be a bomb.
        if 300 <= response.status_code < 400 or encoding.lower() != "identity":
            logger.info("plugin mcp: unusable answer (%s)", response.status_code)
            raise ProxyRefusal(502, "unreachable", _UNREACHABLE)
        self.status_code = response.status_code
        self.headers = {
            name: response.headers[name]
            for name in _RESPONSE_HEADERS
            if name in response.headers
        }
        for value in self.headers.values():
            try:
                value.encode("latin-1")
            except UnicodeEncodeError:
                logger.info("plugin mcp: a header can't be passed on")
                raise ProxyRefusal(502, "unreachable", _UNREACHABLE) from None
        media_type = self.headers.get("content-type", "").partition(";")[0]
        if media_type.strip().lower() != "text/event-stream":
            try:
                async with asyncio.timeout(ANSWER_SECONDS):
                    self.content = await self._read_answer()
            except TimeoutError:
                logger.info("plugin mcp: the answer is too slow")
                raise ProxyRefusal(502, "unreachable", _UNREACHABLE) from None
        else:
            recheck = asyncio.ensure_future(self._recheck(check))
            self._held.callback(recheck.cancel)

    async def _recheck(self, check: Callable[[], ProxyTarget]) -> None:
        """Ends the exchange when what let it open no longer holds."""
        while True:
            await asyncio.sleep(RECHECK_SECONDS)
            try:
                allowed = await run_in_threadpool(check) == self._target
            except ProxyRefusal:
                allowed = False
            except Exception:
                logger.exception("plugin mcp: could not check an open stream")
                continue
            if not allowed:
                self._stopped.set()
                return

    def _return_buffered(self) -> None:
        global _buffered_bytes
        _buffered_bytes -= self._buffered
        _buffered_by_environment[self._target.environment_id] -= self._buffered
        if _buffered_by_environment[self._target.environment_id] <= 0:
            del _buffered_by_environment[self._target.environment_id]
        self._buffered = 0

    def _hung_up(self, waiting: asyncio.Future[None]) -> None:
        if not waiting.cancelled():
            waiting.exception()  # Looked at: whatever it was, it is the end.
            self._stopped.set()

    async def _read_request(self, body: AsyncIterable[bytes]) -> bytes:
        content = bytearray()
        async for chunk in body:
            content += chunk
            if len(content) > MAX_REQUEST_BYTES:
                raise ProxyRefusal(413, "too_large", _TOO_LARGE)
        return bytes(content)

    async def _send(
        self,
        headers: Mapping[str, str],
        content: bytes,
        access: PluginMcpAccess,
        check: Callable[[], ProxyTarget],
    ) -> httpx.Response:
        # Again, right before the token goes out: getting it may have taken a while.
        if await run_in_threadpool(check) != self._target:
            raise ExchangeCut()
        assert self._client is not None
        passed = {
            name: value
            for name, value in headers.items()
            if name in _REQUEST_HEADERS or name.startswith(_REQUEST_HEADER_PREFIX)
        }
        request = self._client.build_request(
            self._method,
            self._target.url,
            headers=passed
            | {
                "accept-encoding": "identity",
                "authorization": f"Bearer {access.token.get_secret_value()}",
            },
            content=(content or None) if _is_call(self._method) else None,
        )
        self._response = await self._unless_stopped(
            self._client.send(request, stream=True)
        )
        return self._response

    # ── Answering ───────────────────────────────────────────────────────────

    async def _read_answer(self) -> bytes:
        global _buffered_bytes
        chunks: list[bytes] = []
        size = 0
        while (chunk := await self.next_chunk()) is not None:
            size += len(chunk)
            if size > MAX_ANSWER_BYTES:
                logger.info("plugin mcp: the answer is too large")
                raise ProxyRefusal(502, "unreachable", _UNREACHABLE)
            environment_id = self._target.environment_id
            if (
                _buffered_bytes + len(chunk) > MAX_BUFFERED_BYTES
                or _buffered_by_environment[environment_id] + len(chunk)
                > MAX_BUFFERED_BYTES_PER_ENVIRONMENT
            ):
                raise ProxyRefusal(429, "busy", _BUSY)
            _buffered_bytes += len(chunk)
            _buffered_by_environment[environment_id] += len(chunk)
            self._buffered += len(chunk)
            chunks.append(chunk)
        return b"".join(chunks)

    async def next_chunk(self) -> bytes | None:
        """The next part of the answer as it arrives; None at its end.

        Raises:
            ExchangeCut
        """
        assert self._response is not None
        chunks = self._chunks = self._chunks or self._response.aiter_raw()

        async def read() -> bytes | None:
            return await anext(chunks, None)

        try:
            return await self._unless_stopped(read())
        except httpx.HTTPError as exc:
            logger.info("plugin mcp: the answer broke off: %s", type(exc).__name__)
            raise ExchangeCut() from None

    async def deliver(self, sending: Awaitable[None]) -> None:
        """Send a part of the answer on.

        Raises:
            ExchangeCut
        """
        await self._unless_stopped(sending)

    async def _unless_stopped(self, work: Awaitable[T]) -> T:
        """``work``, cancelled when the exchange is stopped or nothing happens."""
        task = asyncio.ensure_future(work)
        stopped = asyncio.ensure_future(self._stopped.wait())
        try:
            await asyncio.wait(
                {task, stopped},
                timeout=IDLE_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not task.done() or self._stopped.is_set():
                raise ExchangeCut()
            return task.result()
        finally:
            stopped.cancel()
            if task.cancel():
                await asyncio.wait({task})
            elif not task.cancelled():
                task.exception()  # Looked at, even when it no longer matters.

    async def close(self) -> None:
        """Let go of everything. May be called twice."""
        # First what must not be lost if the rest is cancelled.
        self._held.close()
        with anyio.CancelScope(shield=True):
            if self._client is not None:
                client, self._client = self._client, None
                if self._response is not None:
                    await self._response.aclose()
                await client.aclose()

    def log(self, outcome: Any) -> None:
        logger.info(
            "plugin mcp: agent=%s link=%s server=%r method=%s status=%s seconds=%.1f",
            self._target.agent_id,
            self._target.link_id,
            self._target.server,
            self._method,
            outcome,
            time.monotonic() - self._started,
        )


def _release(slot: tuple[uuid.UUID, bool]) -> None:
    _open[slot] -= 1
    if _open[slot] <= 0:
        del _open[slot]

