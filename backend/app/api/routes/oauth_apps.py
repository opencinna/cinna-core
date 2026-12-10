"""OAuth Applications available to signed-in users.

Lists the enabled apps a user can pick when creating an ``oauth2_app``
credential, and matches a Service URI to the apps serving it. Only ``id``,
``name``, ``description``, ``api_base_url``, ``match_uris`` and
``default_service_uri`` are exposed;
endpoints, client registration and ``agent_params`` stay admin-only.
"""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from app.api.deps import CurrentUser, SessionDep
from app.models.credentials.oauth_app import OAuthApp, OAuthAppPublic, OAuthAppsPublic
from app.services.credentials.oauth_app_match import normalize_service_uri
from app.services.credentials.oauth_app_service import OAuthAppService

router = APIRouter(prefix="/oauth-apps", tags=["oauth-apps"])


def _to_public(apps: list[OAuthApp]) -> OAuthAppsPublic:
    data = [
        OAuthAppPublic(
            id=app.id,
            name=app.name,
            description=app.description,
            api_base_url=app.api_base_url,
            match_uris=list(app.match_uris or []),
            default_service_uri=app.default_service_uri,
        )
        for app in apps
    ]
    return OAuthAppsPublic(data=data, count=len(data))


@router.get("", response_model=OAuthAppsPublic)
def list_enabled_oauth_apps(session: SessionDep, _user: CurrentUser) -> OAuthAppsPublic:
    """List the enabled OAuth applications."""
    return _to_public(OAuthAppService.list_enabled(session))


@router.get("/match", response_model=OAuthAppsPublic)
def match_oauth_apps(
    session: SessionDep,
    _user: CurrentUser,
    service_uri: Annotated[str, Query(min_length=1, max_length=2048)],
) -> OAuthAppsPublic:
    """The enabled apps that serve ``service_uri``.

    The app whose ``default_service_uri`` equals the value (e.g.
    ``com.example.do``) comes first, then the apps whose ``match_uris`` cover
    it, longest matching URI first. 422 ``invalid_service_uri`` when the value
    has no host.
    """
    if normalize_service_uri(service_uri) is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "invalid_service_uri",
                "message": "service_uri must be a URL or host",
            },
        )
    return _to_public(OAuthAppService.match_enabled(session, service_uri))
