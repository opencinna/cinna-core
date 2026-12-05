"""OAuth Applications available to signed-in users.

Lists the enabled apps a user can pick when creating an ``oauth2_app``
credential. Only ``id``, ``name``, ``description`` and ``api_base_url`` are
exposed; endpoints, client registration and ``agent_params`` stay admin-only.
"""

from fastapi import APIRouter

from app.api.deps import CurrentUser, SessionDep
from app.models.credentials.oauth_app import OAuthAppPublic, OAuthAppsPublic
from app.services.credentials.oauth_app_service import OAuthAppService

router = APIRouter(prefix="/oauth-apps", tags=["oauth-apps"])


@router.get("", response_model=OAuthAppsPublic)
def list_enabled_oauth_apps(session: SessionDep, _user: CurrentUser) -> OAuthAppsPublic:
    """List the enabled OAuth applications."""
    data = [
        OAuthAppPublic(
            id=app.id,
            name=app.name,
            description=app.description,
            api_base_url=app.api_base_url,
        )
        for app in OAuthAppService.list_enabled(session)
    ]
    return OAuthAppsPublic(data=data, count=len(data))
