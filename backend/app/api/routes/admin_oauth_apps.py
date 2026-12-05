"""Admin "OAuth Applications" API.

Superuser-only CRUD over the OAuth Applications registry (``oauth_app``), plus
provider metadata discovery. Every route answers 403 to anyone else.

Coded errors use ``detail = {"code", "message", ...}``:
- 404 ``oauth_app_not_found``
- 409 ``oauth_app_name_taken``
- 409 ``oauth_app_in_use`` (+ ``credential_count``) on DELETE
- 422 ``oauth_app_invalid`` (auth method / client secret / PKCE rule)
- 502 ``discovery_failed``

The client secret is write-only: responses carry ``has_client_secret`` only.
"""

import uuid
from typing import Annotated, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Response, status

from app.api.deps import SessionDep, get_current_active_superuser
from app.models import User
from app.models.credentials.oauth_app import (
    OAuthAppAdminPublic,
    OAuthAppCreate,
    OAuthAppDiscoverRequest,
    OAuthAppDiscoverResponse,
    OAuthAppsAdminPublic,
    OAuthAppUpdate,
)
from app.services.credentials.oauth_app_service import OAuthAppError, OAuthAppService

router = APIRouter(prefix="/admin/oauth-apps", tags=["admin-oauth-apps"])

SuperUser = Annotated[User, Depends(get_current_active_superuser)]


def _raise(error: OAuthAppError) -> NoReturn:
    raise HTTPException(status_code=error.status_code, detail=error.detail)


@router.get("", response_model=OAuthAppsAdminPublic)
def list_oauth_apps(session: SessionDep, _admin: SuperUser) -> OAuthAppsAdminPublic:
    """List every OAuth application with its credential count."""
    return OAuthAppService.list_admin(session)


@router.post("", response_model=OAuthAppAdminPublic, status_code=status.HTTP_201_CREATED)
def create_oauth_app(
    session: SessionDep, admin: SuperUser, app_in: OAuthAppCreate
) -> OAuthAppAdminPublic:
    """Register an OAuth application."""
    try:
        app = OAuthAppService.create(session, app_in, admin)
    except OAuthAppError as error:
        _raise(error)
    return OAuthAppService.to_admin_public(app, 0)


@router.post("/discover", response_model=OAuthAppDiscoverResponse)
async def discover_oauth_app(
    _admin: SuperUser, request: OAuthAppDiscoverRequest
) -> OAuthAppDiscoverResponse:
    """Fetch provider metadata (RFC 8414, then OpenID Connect discovery)."""
    try:
        return await OAuthAppService.discover(request.issuer_url)
    except OAuthAppError as error:
        _raise(error)


@router.get("/{app_id}", response_model=OAuthAppAdminPublic)
def get_oauth_app(
    session: SessionDep, _admin: SuperUser, app_id: uuid.UUID
) -> OAuthAppAdminPublic:
    try:
        return OAuthAppService.get_admin(session, app_id)
    except OAuthAppError as error:
        _raise(error)


@router.patch("/{app_id}", response_model=OAuthAppAdminPublic)
async def update_oauth_app(
    session: SessionDep, _admin: SuperUser, app_id: uuid.UUID, app_in: OAuthAppUpdate
) -> OAuthAppAdminPublic:
    """Patch an OAuth application.

    ``client_secret``: omitted or null keeps it, ``""`` clears it, a value
    replaces it. Changing ``name``, ``api_base_url``, ``agent_params`` or
    ``enabled`` re-syncs the agents using a credential of the app.
    """
    try:
        app = await OAuthAppService.update(session, app_id, app_in)
        return OAuthAppService.get_admin(session, app.id)
    except OAuthAppError as error:
        _raise(error)


@router.delete("/{app_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_oauth_app(session: SessionDep, _admin: SuperUser, app_id: uuid.UUID) -> Response:
    """Delete an OAuth application no credential references (409 otherwise)."""
    try:
        OAuthAppService.delete(session, app_id)
    except OAuthAppError as error:
        _raise(error)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
