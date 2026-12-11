"""The signed-in user's GitHub account: sign-in, what the app reaches, sign-out."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.deps import CurrentUser, SessionDep
from app.api.routes._no_store import NoStoreRoute
from app.models import (
    GitHubDeviceFlowPublic,
    GitHubDeviceStatePublic,
    GitHubRepositoriesPublic,
    GitHubStatusPublic,
)
from app.services.common.rate_limiter import RateLimiter
from app.services.github.account_service import GitHubAccountService
from app.services.github.coverage_service import MAX_LISTED, GitHubCoverageService
from app.services.github.device_flow_service import GitHubDeviceFlowService
from app.services.github.errors import GitHubError, GitHubTooManyRequests

router = APIRouter(prefix="/github", tags=["github"], route_class=NoStoreRoute)


def _released_user_id(session: SessionDep, current_user: CurrentUser) -> uuid.UUID:
    """The caller's id, with the request's database connection given back.

    Authentication has read through the request's session, which keeps its
    connection until the request ends; these handlers wait for GitHub meanwhile.
    """
    user_id = current_user.id
    session.commit()
    return user_id


# Each picker request reads GitHub, up to 50 pages per installation.
_LISTINGS_PER_MINUTE = 60
_listings = RateLimiter()

CallerId = Annotated[uuid.UUID, Depends(_released_user_id)]


@contextmanager
def _http_errors() -> Iterator[None]:
    try:
        yield
    except GitHubError as exc:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
            headers=headers,
        ) from None


@router.get("/status", response_model=GitHubStatusPublic)
async def get_github_status(user_id: CallerId) -> GitHubStatusPublic:
    """The caller's GitHub sign-in, as last read."""
    return await GitHubAccountService.status(user_id)


@router.post("/refresh", response_model=GitHubStatusPublic)
async def refresh_github_status(user_id: CallerId) -> GitHubStatusPublic:
    """Read the app's installations from GitHub again (at most every 10 seconds)."""
    with _http_errors():
        return await GitHubAccountService.check_again(user_id)


@router.post("/device", response_model=GitHubDeviceFlowPublic)
async def start_github_sign_in(user_id: CallerId) -> GitHubDeviceFlowPublic:
    """Start signing in, or return the sign-in already in progress."""
    with _http_errors():
        return await GitHubDeviceFlowService.start(user_id)


@router.get("/device/{flow_id}", response_model=GitHubDeviceStatePublic)
async def poll_github_sign_in(
    user_id: CallerId, flow_id: uuid.UUID
) -> GitHubDeviceStatePublic:
    """Where a sign-in stands. Poll every `interval` seconds while `pending`."""
    with _http_errors():
        return GitHubDeviceStatePublic(
            state=await GitHubDeviceFlowService.poll(user_id, flow_id)
        )


@router.delete("/device/{flow_id}", status_code=204)
async def cancel_github_sign_in(user_id: CallerId, flow_id: uuid.UUID) -> None:
    """Cancel a sign-in in progress."""
    with _http_errors():
        GitHubDeviceFlowService.cancel(user_id, flow_id)


@router.delete("/account", status_code=204)
async def sign_out_of_github(user_id: CallerId) -> None:
    """Sign out. The app's access itself is revoked on github.com."""
    GitHubAccountService.sign_out(user_id)


@router.get("/repositories", response_model=GitHubRepositoriesPublic)
async def list_github_repositories(
    user_id: CallerId,
    owner: Annotated[str | None, Query(max_length=100)] = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    cursor: Annotated[str | None, Query(pattern=r"^[0-9]{1,3}$")] = None,
) -> GitHubRepositoriesPublic:
    """The repositories the app reaches, 50 a page, `owner`'s first.

    The first 500 are searched. `cursor` is the previous page's `next_cursor`.
    """
    with _http_errors():
        retry_after = _listings.check(str(user_id), _LISTINGS_PER_MINUTE)
        if retry_after is not None:
            raise GitHubTooManyRequests(retry_after=int(retry_after) + 1)
        return await GitHubCoverageService.list_repositories(
            user_id,
            owner=owner,
            query=q,
            offset=min(int(cursor or 0), MAX_LISTED),
        )
