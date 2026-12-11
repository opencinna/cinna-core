"""What an agent's plugins still need: the "Finish setup" checklist."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import APIRouter, HTTPException
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import CurrentUser, SessionDep
from app.api.routes._no_store import NoStoreRoute
from app.models import (
    Agent,
    AgentPluginNeedsPublic,
    PluginMcpSignInPublic,
    PluginNeedsItem,
    PluginRepositoryBind,
    User,
)
from app.services.plugins.llm_plugin_service import LLMPluginService
from app.services.plugins.plugin_needs_errors import PluginNeedsError
from app.services.plugins.plugin_needs_service import PluginNeedsService

router = APIRouter(
    prefix="/agents/{agent_id}/plugin-needs",
    tags=["plugin-needs"],
    route_class=NoStoreRoute,
)


@contextmanager
def _http_errors() -> Iterator[None]:
    try:
        yield
    except PluginNeedsError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from None


def _verified(session: Session, agent_id: uuid.UUID, user: User) -> Agent:
    return LLMPluginService.verify_agent_access(session, agent_id, user)


def _read_checklist(
    session: Session, agent_id: uuid.UUID, user: User
) -> AgentPluginNeedsPublic:
    # Read again: the session was committed while others were asked.
    return PluginNeedsService.checklist(session, _verified(session, agent_id, user), user)


async def _checklist(
    session: Session, agent_id: uuid.UUID, user: User
) -> AgentPluginNeedsPublic:
    # Database work runs in the threadpool: the event loop is shared.
    agent = await run_in_threadpool(_verified, session, agent_id, user)
    await PluginNeedsService.refresh(session, agent, user)
    return await run_in_threadpool(_read_checklist, session, agent_id, user)


@router.get("", response_model=AgentPluginNeedsPublic)
async def get_plugin_needs(
    session: SessionDep, current_user: CurrentUser, agent_id: uuid.UUID
) -> AgentPluginNeedsPublic:
    """What each installed plugin needs before it works, and where that stands.

    Only plugins that need something are listed; `ready` is false while there is
    a step the user can take. Repositories are listed only while GitHub is on,
    MCP servers only while signing in to them is.
    For a superuser who isn't the owner, names and urls are hidden.
    """
    return await _checklist(session, agent_id, current_user)


@router.put("/{link_id}/repositories/{role}", response_model=PluginNeedsItem)
async def set_plugin_repository(
    session: SessionDep,
    current_user: CurrentUser,
    agent_id: uuid.UUID,
    link_id: uuid.UUID,
    role: str,
    data: PluginRepositoryBind,
) -> PluginNeedsItem:
    """Choose a plugin's repository, or confirm the one it sets (owner only).

    `url: null` clears it. `access` is what the caller was shown the plugin asks
    for and is required with a url: a plugin that asks for something else by now
    answers 409 `changed`. Answers the plugin's row of the checklist.
    """
    agent = await run_in_threadpool(_verified, session, agent_id, current_user)
    with _http_errors():
        await run_in_threadpool(
            PluginNeedsService.bind_repository,
            session, agent, current_user, link_id, role, data.url, data.access,
        )
        await PluginNeedsService.refresh(session, agent, current_user)
        return await run_in_threadpool(
            _read_plugin, session, agent_id, current_user, link_id
        )


def _read_plugin(
    session: Session, agent_id: uuid.UUID, user: User, link_id: uuid.UUID
) -> PluginNeedsItem:
    return PluginNeedsService.plugin(
        session, _verified(session, agent_id, user), user, link_id
    )


@router.post(
    "/{link_id}/mcp/{server:path}/sign-in", response_model=PluginMcpSignInPublic
)
async def start_plugin_mcp_sign_in(
    session: SessionDep,
    current_user: CurrentUser,
    agent_id: uuid.UUID,
    link_id: uuid.UUID,
    server: str,
) -> PluginMcpSignInPublic:
    """Begin signing in to a plugin's MCP server (owner only).

    Show `sign_in_host`, then open `authorize_url`; the browser comes back through
    `POST /mcp-providers/oauth/callback`. The sign-in counts for every agent of the
    owner that uses the server. 409 `not_needed` for a server Cinna doesn't sign in
    to; 502 `sign_in_unavailable` when the server doesn't let Cinna start.
    """
    agent = await run_in_threadpool(_verified, session, agent_id, current_user)
    with _http_errors():
        return await PluginNeedsService.start_mcp_sign_in(
            session, agent, current_user, link_id, server
        )


@router.delete("/{link_id}/mcp/{server:path}/sign-in", status_code=204)
async def end_plugin_mcp_sign_in(
    session: SessionDep,
    current_user: CurrentUser,
    agent_id: uuid.UUID,
    link_id: uuid.UUID,
    server: str,
) -> None:
    """Sign out of a plugin's MCP server, for every agent of the owner (owner only).

    Deletes the sign-in's credential; nothing happens when there is none.
    """
    agent = await run_in_threadpool(_verified, session, agent_id, current_user)
    with _http_errors():
        await PluginNeedsService.end_mcp_sign_in(
            session, agent, current_user, link_id, server
        )


@router.post("/allow-again", response_model=AgentPluginNeedsPublic)
async def allow_plugin_sign_ins_again(
    session: SessionDep, current_user: CurrentUser, agent_id: uuid.UUID
) -> AgentPluginNeedsPublic:
    """Let the agent use its owner's sign-ins again after somebody else used it.

    Owner only. 409 `run_live` while somebody else is still using it.
    """
    agent = await run_in_threadpool(_verified, session, agent_id, current_user)
    with _http_errors():
        await run_in_threadpool(
            PluginNeedsService.allow_again, session, agent, current_user
        )
    return await _checklist(session, agent_id, current_user)
