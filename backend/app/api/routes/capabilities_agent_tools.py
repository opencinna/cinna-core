"""The agent's capability tools, called by env-core (``AgentEnvContextDep``).

- ``POST /agent/capabilities/search {session_id, q, kinds?, limit?}`` —
  ``capabilities_search``: the env's owner's directory, ranked, with installed
  state on the env's agent (cloud runnable rows only).
- ``POST /agent/capabilities/propose {session_id, ref, reason}`` —
  ``capabilities_propose``: plan §3.3.

Every answer is HTTP 200 with ``Cache-Control: no-store``: the tool's result,
or ``{error: {code, message}}`` with ``invalid_input`` | ``invalid_session``
(env-core turns it into ``isError``). A refusal is a result, not an error.
"""
import logging
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from app.api.deps import AgentEnvContextDep, SessionDep
from app.models.addons.capabilities import (
    AgentCapabilityProposeRequest,
    AgentCapabilityProposeResult,
    AgentCapabilitySearchRequest,
    AgentCapabilitySearchResult,
    AgentCapabilityToolError,
)
from app.services.addons.capability_proposal_service import (
    CapabilityProposalService,
    CapabilityToolError,
)
from app.services.addons.capability_search_service import CapabilitySearchService

logger = logging.getLogger(__name__)

_NO_STORE = {"Cache-Control": "no-store"}


def _tool_error(code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=200,
        content={"error": {"code": code, "message": message}},
        headers=_NO_STORE,
    )


class _ToolInputRoute(APIRoute):
    """A body that fails validation answers ``invalid_input`` (HTTP 200), so
    the agent sees a tool error it can correct rather than a transport fault."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                first = exc.errors()[0] if exc.errors() else {}
                field = ".".join(str(p) for p in first.get("loc", ())[1:]) or "body"
                return _tool_error(
                    "invalid_input", f"{field}: {first.get('msg', 'invalid value')}"
                )

        return guarded


router = APIRouter(
    prefix="/agent/capabilities",
    tags=["agent-capabilities"],
    route_class=_ToolInputRoute,
)


@router.post(
    "/search", response_model=AgentCapabilitySearchResult | AgentCapabilityToolError
)
async def agent_capabilities_search(
    body: AgentCapabilitySearchRequest, db: SessionDep, ctx: AgentEnvContextDep
) -> Any:
    try:
        CapabilityProposalService.check_session(
            db, agent=ctx.agent, owner=ctx.owner, session_id=body.session_id
        )
    except CapabilityToolError as e:
        return _tool_error(e.code, e.message)
    # Knowledge rows make a synchronous embedding call.
    result = await run_in_threadpool(
        CapabilitySearchService.search,
        db,
        ctx.owner,
        q=body.q,
        kinds=list(body.kinds) if body.kinds else None,
        agent=ctx.agent,
        runs_on="cloud",
        limit=body.limit,
    )
    payload = AgentCapabilitySearchResult(
        data=result.data, count=result.count, warnings=result.warnings
    )
    return JSONResponse(content=payload.model_dump(mode="json"), headers=_NO_STORE)


@router.post(
    "/propose", response_model=AgentCapabilityProposeResult | AgentCapabilityToolError
)
async def agent_capabilities_propose(
    body: AgentCapabilityProposeRequest, db: SessionDep, ctx: AgentEnvContextDep
) -> Any:
    try:
        result = await CapabilityProposalService.propose(
            db, agent=ctx.agent, owner=ctx.owner, body=body
        )
    except CapabilityToolError as e:
        return _tool_error(e.code, e.message)
    return JSONResponse(
        content=result.model_dump(mode="json", exclude_none=True), headers=_NO_STORE
    )
