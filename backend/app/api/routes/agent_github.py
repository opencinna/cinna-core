"""GitHub access for commands inside agent environments (``gh`` and ``git``).

Authentication: the agent-environment token (``AgentEnvContextDep``). Any process
in the container can present it, so it says which agent asks, not which run;
``AgentGitHubTokenService`` decides whether a token may go out now.
"""
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import AgentEnvContextDep, SessionDep
from app.api.routes._no_store import NoStoreRoute
from app.models import AgentGitHubTokenRequest, AgentGitHubTokenResponse
from app.services.github.agent_token_service import (
    AgentGitHubTokenService,
    AgentRun,
    AgentTokenRefusal,
)

router = APIRouter(tags=["agent-github"], route_class=NoStoreRoute)


def _agent_run(session: SessionDep, ctx: AgentEnvContextDep) -> AgentRun:
    """Who asks, with the request's database connection given back: the handler
    waits for GitHub."""
    run = AgentRun(
        agent_id=ctx.agent.id,
        owner_id=ctx.owner.id,
        environment_id=ctx.environment.id,
    )
    session.commit()
    return run


@router.post("/agent/github/token", response_model=AgentGitHubTokenResponse)
async def agent_github_token(
    body: AgentGitHubTokenRequest, run: Annotated[AgentRun, Depends(_agent_run)]
) -> Any:
    """The owner's GitHub token, for one repository the agent's plugins need.

    Refusals carry ``detail = {"code", "message"}`` (``owner`` too with
    ``install``): 403 ``unavailable`` / ``not_declared``, 409 ``sign_in`` /
    ``reconnect`` / ``install``, 422 ``invalid_request``, 503 ``unavailable``
    (with ``Retry-After``).
    """
    try:
        access = await AgentGitHubTokenService.get_token(run, body.repo, body.op)
    except AgentTokenRefusal as exc:
        detail = {"code": exc.code, "message": exc.message}
        if exc.owner:
            detail["owner"] = exc.owner
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        raise HTTPException(
            status_code=exc.status_code, detail=detail, headers=headers
        ) from None
    return AgentGitHubTokenResponse(
        token=access.token.get_secret_value(),
        login=access.login,
        name=access.name or access.login,
        email=access.noreply_email,
        expires_at=int(access.expires_at.timestamp()) if access.expires_at else None,
    )
