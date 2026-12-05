"""Pure helpers of ``app.services.credentials.oauth_provider``.

Plan: docs/plans/oauth2_app_credentials_plan.md §1.5, §4.1 (D-10). Covers the
token-endpoint client authentication encodings (RFC 6749 §2.3.1), the
authorization URL query merge, the PKCE S256 challenge (RFC 7636 App. B) and
``oauth_status`` with the app-enabled flag.
"""
import base64
import uuid
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

from app.services.credentials.oauth_provider import (
    OAuthProvider,
    authorization_url,
    client_auth,
    pkce_pair,
)
from app.services.credentials.oauth_refresh_service import (
    APP_OAUTH_TYPES,
    REFRESHABLE_OAUTH_TYPES,
    oauth_status,
)

RFC7636_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
RFC7636_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def _provider(**over) -> OAuthProvider:
    fields = {
        "kind": "app",
        "display_name": "Odoo",
        "authorization_endpoint": "http://localhost:9055/oauth2/authorize",
        "token_endpoint": "http://host.docker.internal:9055/oauth2/token",
        "userinfo_endpoint": None,
        "client_id": "odoo-client",
        "client_secret": "s3cret",
        "auth_method": "client_secret_basic",
        "scopes": ["all"],
        "use_pkce": True,
        "redirect_uri": "http://localhost:5173/credentials/oauth/callback",
        "extra_authorize_params": {},
        "app_id": uuid.uuid4(),
    }
    fields.update(over)
    return OAuthProvider(**fields)


def _basic_decoded(headers: dict[str, str]) -> str:
    scheme, _, value = headers["Authorization"].partition(" ")
    assert scheme == "Basic"
    return base64.b64decode(value).decode("ascii")


def test_client_secret_basic_form_urlencodes_id_and_secret() -> None:
    """``:`` and non-ASCII are form-urlencoded before base64 (RFC 6749 §2.3.1);
    the form carries no client credentials."""
    form, headers = client_auth(
        _provider(client_id="my:client", client_secret="sé cret/+&="),
        {"grant_type": "refresh_token", "refresh_token": "rt"},
    )
    assert _basic_decoded(headers) == "my%3Aclient:s%C3%A9+cret%2F%2B%26%3D"
    assert form == {"grant_type": "refresh_token", "refresh_token": "rt"}
    assert headers["Accept"] == "application/json"


def test_client_secret_post_puts_id_and_secret_in_the_form() -> None:
    original = {"grant_type": "authorization_code", "code": "c"}
    form, headers = client_auth(_provider(auth_method="client_secret_post"), original)
    assert form == {**original, "client_id": "odoo-client", "client_secret": "s3cret"}
    assert "Authorization" not in headers
    assert original == {"grant_type": "authorization_code", "code": "c"}  # not mutated


def test_none_sends_only_the_client_id() -> None:
    form, headers = client_auth(
        _provider(auth_method="none", client_secret=None), {"grant_type": "authorization_code"}
    )
    assert form == {"grant_type": "authorization_code", "client_id": "odoo-client"}
    assert "Authorization" not in headers


def test_authorization_url_merges_into_an_existing_query() -> None:
    url = authorization_url(
        _provider(authorization_endpoint="https://idp.example.com/auth?tenant=acme&x="),
        "state-1",
        "challenge-1",
    )
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://idp.example.com/auth"
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    assert pairs[:2] == [("tenant", "acme"), ("x", "")]
    assert dict(pairs) == {
        "tenant": "acme",
        "x": "",
        "client_id": "odoo-client",
        "redirect_uri": "http://localhost:5173/credentials/oauth/callback",
        "response_type": "code",
        "scope": "all",
        "state": "state-1",
        "code_challenge": "challenge-1",
        "code_challenge_method": "S256",
    }


def test_authorization_url_without_challenge_or_scopes() -> None:
    url = authorization_url(_provider(scopes=[]), "state-2")
    query = dict(parse_qsl(urlsplit(url).query))
    assert "scope" not in query
    assert "code_challenge" not in query and "code_challenge_method" not in query
    assert query["state"] == "state-2"


def test_pkce_pair_matches_the_rfc7636_vector() -> None:
    with patch(
        "app.services.credentials.oauth_provider.secrets.token_urlsafe",
        return_value=RFC7636_VERIFIER,
    ):
        verifier, challenge = pkce_pair()
    assert verifier == RFC7636_VERIFIER
    assert challenge == RFC7636_CHALLENGE


def test_pkce_pair_is_random_and_unpadded() -> None:
    (v1, c1), (v2, c2) = pkce_pair(), pkce_pair()
    assert v1 != v2 and c1 != c2
    assert 43 <= len(v1) <= 128
    assert "=" not in c1 and len(c1) == 43


def test_oauth_status_with_app_flag_and_refreshable_types() -> None:
    ready = {"access_token": "a", "expires_at": 1}
    assert oauth_status(ready) == "ready"
    assert oauth_status(ready, app_enabled=False) == "app_disabled"
    assert oauth_status(None, app_enabled=False) == "app_disabled"
    assert oauth_status({}) == "pending_authorization"
    assert oauth_status({**ready, "refresh_error_kind": "reauth_required"}) == "reauth_required"
    assert APP_OAUTH_TYPES == frozenset({"oauth2_app"})
    assert "oauth2_app" in REFRESHABLE_OAUTH_TYPES and "gmail_oauth" in REFRESHABLE_OAUTH_TYPES
