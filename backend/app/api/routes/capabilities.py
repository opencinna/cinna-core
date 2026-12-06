"""Capability discovery, user side (plan §1, §3.5, §6).

- ``GET /capabilities/search`` / ``GET /capabilities/resolve``: the addons
  directory ranked per token, with installed state and actions for an agent.
  Cinna Desktop reads these too (contract §10.1).
- ``/capabilities/proposals…``: the chat card's reads and one-click writes on
  the proposals an agent made in the caller's sessions.
- ``/capabilities/trusted-sources``: the caller's "always install from" rows.
"""
import uuid
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response, status

from app.api.deps import CurrentUser, SessionDep
from app.models.addons.capabilities import (
    CapabilityInstallRequest,
    CapabilityKind,
    CapabilityProposalPublic,
    CapabilityProposalsPublic,
    CapabilityRow,
    CapabilitySearchPublic,
    CapabilitySourceTrustCreate,
    CapabilitySourceTrustPublic,
    CapabilitySourceTrustsPublic,
)
from app.services.addons.capability_proposal_service import CapabilityProposalService
from app.services.addons.capability_search_service import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    CapabilitySearchService,
)
from app.services.plugins.llm_plugin_service import LLMPluginService

router = APIRouter(prefix="/capabilities", tags=["capabilities"])

RunsOn = Literal["cloud", "desktop"]


def _parse_kinds(kinds: str | None) -> list[str] | None:
    if not kinds:
        return None
    parsed = [k.strip() for k in kinds.split(",") if k.strip()]
    allowed = set(CapabilityKind.__args__)  # type: ignore[attr-defined]
    unknown = [k for k in parsed if k not in allowed]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_input",
                "message": "kinds must be a comma-separated list of plugin, skill, mcp.",
            },
        )
    return parsed


@router.get("/search", response_model=CapabilitySearchPublic)
def search_capabilities(
    session: SessionDep,
    current_user: CurrentUser,
    q: str = Query(min_length=1, max_length=200),
    kinds: str | None = Query(default=None, max_length=64),
    agent_id: uuid.UUID | None = None,
    runs_on: RunsOn = "cloud",
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
) -> Any:
    """
    Addons the caller may add, ranked for `q` token by token.

    Only `ready` entries a `runs_on` target can run. With `agent_id` (an agent
    the caller owns), each row carries `installed_state` and `actions`;
    without it `installed_state` is `null`. `policy.agent_proposals` is the
    server's agent-proposal switch.
    """
    agent = (
        LLMPluginService.verify_agent_access(session, agent_id, current_user)
        if agent_id is not None
        else None
    )
    return CapabilitySearchService.search(
        session,
        current_user,
        q=q,
        kinds=_parse_kinds(kinds),
        agent=agent,
        runs_on=runs_on,
        limit=limit,
    )


@router.get("/resolve", response_model=CapabilityRow)
def resolve_capability(
    session: SessionDep,
    current_user: CurrentUser,
    ref: str = Query(min_length=3, max_length=160),
    agent_id: uuid.UUID | None = None,
    runs_on: RunsOn = "cloud",
) -> Any:
    """One row by `ref`, or 404 `{code: "not_found"}` when it is not visible,
    not ready or not runnable on `runs_on`."""
    agent = (
        LLMPluginService.verify_agent_access(session, agent_id, current_user)
        if agent_id is not None
        else None
    )
    row = CapabilitySearchService.resolve(
        session, current_user, ref, agent=agent, runs_on=runs_on
    )
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "not_found", "message": "Capability not found."},
        )
    return row


# ── Proposals ──────────────────────────────────────────────────────────


@router.get("/proposals", response_model=CapabilityProposalsPublic)
async def list_capability_proposals(
    session: SessionDep, current_user: CurrentUser, session_id: uuid.UUID
) -> Any:
    """The proposals agents made in one of the caller's sessions, oldest first."""
    return await CapabilityProposalService.list_for_session(
        session, current_user, session_id
    )


@router.get("/proposals/{proposal_id}", response_model=CapabilityProposalPublic)
async def get_capability_proposal(
    session: SessionDep, current_user: CurrentUser, proposal_id: uuid.UUID
) -> Any:
    return await CapabilityProposalService.get(session, current_user, proposal_id)


@router.post(
    "/proposals/{proposal_id}/install",
    response_model=CapabilityProposalPublic,
    status_code=status.HTTP_202_ACCEPTED,
)
async def install_capability_proposal(
    session: SessionDep,
    current_user: CurrentUser,
    proposal_id: uuid.UUID,
    body: CapabilityInstallRequest | None = None,
) -> Any:
    """
    Install a `proposed` item. Runs in the background; progress arrives in
    `capability_proposal_updated` events.

    `remember_source` (`agent` | `user`) also saves an auto-install trust row;
    422 `source_not_trustable` unless `can_remember_source`. 409
    `item_changed` when the item changed since it was proposed (the refreshed
    item is in the event).
    """
    return await CapabilityProposalService.install(
        session,
        current_user,
        proposal_id,
        body.remember_source if body is not None else None,
    )


@router.post("/proposals/{proposal_id}/dismiss", response_model=CapabilityProposalPublic)
async def dismiss_capability_proposal(
    session: SessionDep, current_user: CurrentUser, proposal_id: uuid.UUID
) -> Any:
    return await CapabilityProposalService.dismiss(session, current_user, proposal_id)


@router.post("/proposals/{proposal_id}/retry", response_model=CapabilityProposalPublic)
async def retry_capability_proposal(
    session: SessionDep, current_user: CurrentUser, proposal_id: uuid.UUID
) -> Any:
    return await CapabilityProposalService.retry(session, current_user, proposal_id)


@router.post(
    "/proposals/{proposal_id}/skip-signin", response_model=CapabilityProposalPublic
)
async def skip_signin_capability_proposal(
    session: SessionDep, current_user: CurrentUser, proposal_id: uuid.UUID
) -> Any:
    return await CapabilityProposalService.skip_signin(
        session, current_user, proposal_id
    )


@router.post("/proposals/{proposal_id}/refresh", response_model=CapabilityProposalPublic)
async def refresh_capability_proposal(
    session: SessionDep, current_user: CurrentUser, proposal_id: uuid.UUID
) -> Any:
    """Re-check sign-in of a `needs_signin` proposal; `ready` when nothing is left."""
    return await CapabilityProposalService.refresh(session, current_user, proposal_id)


@router.post("/proposals/{proposal_id}/undo", response_model=CapabilityProposalPublic)
async def undo_capability_proposal(
    session: SessionDep, current_user: CurrentUser, proposal_id: uuid.UUID
) -> Any:
    """Uninstall an automatic install (`can_undo`)."""
    return await CapabilityProposalService.undo(session, current_user, proposal_id)


# ── Trusted sources ────────────────────────────────────────────────────


@router.get("/trusted-sources", response_model=CapabilitySourceTrustsPublic)
def list_trusted_sources(
    session: SessionDep, current_user: CurrentUser, agent_id: uuid.UUID | None = None
) -> Any:
    """The caller's auto-install sources, newest first, with the server policy.

    `agent_id` narrows to that agent's rows plus the user-scope rows.
    """
    return CapabilityProposalService.list_trusted_sources(
        session, current_user, agent_id
    )


@router.post(
    "/trusted-sources",
    response_model=CapabilitySourceTrustPublic,
    status_code=status.HTTP_201_CREATED,
)
def create_trusted_source(
    session: SessionDep,
    current_user: CurrentUser,
    body: CapabilitySourceTrustCreate,
    response: Response,
) -> Any:
    """Trust a marketplace. 201 when added, 200 with the row when it existed."""
    row, created = CapabilityProposalService.create_trusted_source(
        session, current_user, body
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return row


@router.delete(
    "/trusted-sources/{trust_id}", status_code=status.HTTP_204_NO_CONTENT
)
def delete_trusted_source(
    session: SessionDep, current_user: CurrentUser, trust_id: uuid.UUID
) -> Response:
    CapabilityProposalService.delete_trusted_source(session, current_user, trust_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
