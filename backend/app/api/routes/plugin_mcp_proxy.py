"""Agent environments' requests to the MCP servers of their plugins.

Authentication: the agent-environment token. Nothing here may use a dependency
that holds a database connection: an answer can stream for half an hour.
"""
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse, Response
from fastapi.security.utils import get_authorization_scheme_param
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from app.api.deps import AgentEnvAuthError, _resolve_agent_env_context
from app.core import db as core_db
from app.services.plugins.plugin_mcp_proxy import (
    CUT_COMMENT,
    ExchangeCut,
    PluginMcpExchange,
    ProxyRefusal,
    ProxyTarget,
    find_target,
)

# Not in the API the frontend is generated from: only environments call it.
router = APIRouter(tags=["agent-plugin-mcp"], include_in_schema=False)

# Tells the environment that a refusal is Cinna's and not the server's.
_REFUSED = {"X-Cinna-Plugin-Mcp": "refused", "Cache-Control": "no-store"}
_LAST_WORDS_SECONDS = 5.0
_SEND_DEADLINE_SECONDS = 60.0
_SEND_CHUNK_BYTES = 64 * 1024


@router.api_route(
    "/agent/plugin-mcp/{link_id}/{server}", methods=["GET", "POST", "DELETE"]
)
async def plugin_mcp(
    request: Request,
    link_id: str,
    server: str,
    authorization: Annotated[str | None, Header()] = None,
    x_agent_env_id: Annotated[str | None, Header()] = None,
) -> Response:
    """One MCP request to a server the agent's owner is signed in to.

    A refusal is ``{"code", "message"}`` with ``X-Cinna-Plugin-Mcp: refused``:
    401 / 404 by the token, 403 ``unavailable`` / ``not_declared`` / ``sign_in``,
    413 ``too_large``, 429 ``busy``, 502 ``unreachable``, 503 ``unavailable``.
    """
    _, token = get_authorization_scheme_param(authorization)

    def check() -> ProxyTarget:
        return _find_target(token, x_agent_env_id, link_id, server, request.method)

    exchange: PluginMcpExchange | None = None
    handed_over = False
    outcome: Any = "error"
    try:
        target = await run_in_threadpool(check)
        exchange = PluginMcpExchange(target, request.method)
        await exchange.open(
            request.headers, request.stream(), lambda: _hung_up(request.receive), check
        )
        outcome = exchange.status_code
        answer: Response
        if exchange.content is not None:
            answer = _BufferedAnswer(exchange, exchange.content)
        else:
            answer = _StreamedAnswer(exchange)
        handed_over = True
        return answer
    except ProxyRefusal as refusal:
        outcome = f"{refusal.status_code} {refusal.code}"
        return JSONResponse(
            {"code": refusal.code, "message": refusal.message},
            refusal.status_code,
            _REFUSED,
        )
    except ClientDisconnect:
        outcome = "gone"
        return Response(status_code=499)
    finally:
        if exchange is not None and not handed_over:
            exchange.log(outcome)
            await exchange.close()


def _find_target(
    token: str, env_id: str | None, link_id: str, server: str, method: str
) -> ProxyTarget:
    with core_db.create_session() as session:
        try:
            context = _resolve_agent_env_context(session, token, env_id_header=env_id)
        except AgentEnvAuthError as exc:
            status_code = {
                "env_mismatch": 403,
                "agent_mismatch": 403,
                "env_missing": 404,
                "owner_missing": 404,
            }.get(exc.reason, 401)
            raise ProxyRefusal(
                status_code, "unauthorized", "Cinna did not accept this environment."
            ) from None
        return find_target(
            session,
            agent=context.agent,
            environment_id=context.environment.id,
            link_id=link_id,
            server=server,
            method=method,
        )


async def _hung_up(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


class _BufferedAnswer(Response):
    """A whole answer; the exchange (its place and its share of the memory
    budget) is kept until the answer is sent, or the send deadline is over."""

    def __init__(self, exchange: PluginMcpExchange, content: bytes) -> None:
        headers = {"Cache-Control": "no-store", **exchange.headers}
        super().__init__(content, exchange.status_code, headers)
        self._exchange = exchange

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        outcome: Any = "gone"
        try:
            with anyio.move_on_after(_SEND_DEADLINE_SECONDS) as scope_:
                await send(
                    {
                        "type": "http.response.start",
                        "status": self.status_code,
                        "headers": self.raw_headers,
                    }
                )
                for start in range(0, len(self.body), _SEND_CHUNK_BYTES):
                    part = self.body[start : start + _SEND_CHUNK_BYTES]
                    await send(_body(part, more=True))
                await send(_body(b"", more=False))
            if not scope_.cancelled_caught:
                outcome = self.status_code
        finally:
            self._exchange.log(outcome)
            await self._exchange.close()


class _StreamedAnswer(Response):
    """Passes each part on as it comes, and closes the exchange at the end.

    Not a ``StreamingResponse``: that one waits for the client to take what it
    was sent, and the exchange may have to end before.
    """

    def __init__(self, exchange: PluginMcpExchange) -> None:
        super().__init__(None, exchange.status_code)
        self._exchange = exchange
        del self.headers["content-length"]
        self.headers.update({"Cache-Control": "no-store", **exchange.headers})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        exchange = self._exchange
        outcome: Any = "gone"
        try:
            last = b""
            started = False
            outcome = self.status_code
            try:
                await exchange.deliver(
                    send(
                        {
                            "type": "http.response.start",
                            "status": self.status_code,
                            "headers": self.raw_headers,
                        }
                    )
                )
                started = True
                while (chunk := await exchange.next_chunk()) is not None:
                    await exchange.deliver(send(_body(chunk, more=True)))
            except ExchangeCut:
                outcome = f"{self.status_code} cut"
                last = CUT_COMMENT
            if started:
                with anyio.move_on_after(_LAST_WORDS_SECONDS):
                    await send(_body(last, more=False))
        finally:
            exchange.log(outcome)
            await exchange.close()


def _body(content: bytes, *, more: bool) -> dict[str, Any]:
    return {"type": "http.response.body", "body": content, "more_body": more}
