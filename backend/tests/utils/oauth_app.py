"""OAuth Applications (``oauth2_app`` credentials) without a real provider.

Plan: docs/plans/oauth2_app_credentials_plan.md §4.

Every provider call (discovery, token, userinfo) goes through
``app.services.credentials.oauth_provider.provider_http_client``.
:func:`fake_provider` patches that factory with an ``httpx.MockTransport``
client that answers like the Odoo ``vendor_oauth2_provider`` module and
records every request, so tests assert on exactly what Core sent. The block is
also wrapped in ``no_outbound_http()``: a provider call that bypasses the seam
fails instead of reaching the network.

Payload shapes mirror the real provider: token responses
``{access_token, token_type: "Bearer", expires_in, refresh_token, scope}``,
userinfo from ``res_users._get_oauth2_userinfo``, errors
``{"error": "invalid_grant"}`` (400) / ``{"error": "invalid_token"}`` (401).

The browser-facing and backend-facing hosts differ on purpose (local Docker:
the browser opens ``localhost:9055``, the backend calls
``host.docker.internal:9055``), as an admin configures them.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit, urlunsplit

import httpx
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.utils.network_guard import no_outbound_http
from tests.utils.utils import random_lower_string

API = settings.API_V1_STR
ADMIN_OAUTH_APPS_URL = f"{API}/admin/oauth-apps"
OAUTH_APPS_URL = f"{API}/oauth-apps"
OAUTH_CALLBACK_URL = f"{API}/credentials/oauth/callback"

PROVIDER_HTTP_CLIENT = "app.services.credentials.oauth_provider.provider_http_client"

ODOO_BROWSER = "http://localhost:9055"
ODOO_BACKEND = "http://host.docker.internal:9055"
AUTHORIZE_URL = f"{ODOO_BROWSER}/oauth2/authorize"
TOKEN_URL = f"{ODOO_BACKEND}/oauth2/token"
USERINFO_URL = f"{ODOO_BACKEND}/oauth2/userinfo"
REVOKE_URL = f"{ODOO_BACKEND}/oauth2/revoke"

CLIENT_ID = "odoo-client-id"
CLIENT_SECRET = "odoo-client-secret-value"
GRANT_ACCESS = "odoo-access-token-1"
GRANT_REFRESH = "odoo-refresh-token-1"
ROTATED_ACCESS = "odoo-access-token-2"
ROTATED_REFRESH = "odoo-refresh-token-2"


# ── Payloads ─────────────────────────────────────────────────────────────────


def oauth_app_payload(**over: Any) -> dict[str, Any]:
    """A valid ``POST /admin/oauth-apps`` body (Odoo-like); override any field."""
    body: dict[str, Any] = {
        "name": f"Odoo {random_lower_string()[:10]}",
        "description": "Company ERP",
        "authorization_endpoint": AUTHORIZE_URL,
        "token_endpoint": TOKEN_URL,
        "revocation_endpoint": REVOKE_URL,
        "userinfo_endpoint": USERINFO_URL,
        "api_base_url": ODOO_BACKEND,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "scopes": "all",
        "token_endpoint_auth_method": "client_secret_basic",
        "agent_params": {"database": "odoo_test"},
        "use_pkce": True,
        "enabled": True,
    }
    body.update(over)
    return body


def odoo_token_response(**over: Any) -> dict[str, Any]:
    """The provider's ``/oauth2/token`` answer for a successful grant."""
    body: dict[str, Any] = {
        "access_token": GRANT_ACCESS,
        "token_type": "Bearer",
        "expires_in": 3600,
        "refresh_token": GRANT_REFRESH,
        "scope": "all",
    }
    body.update(over)
    return body


def odoo_userinfo(**over: Any) -> dict[str, Any]:
    """``res_users._get_oauth2_userinfo`` shape; override any claim."""
    body: dict[str, Any] = {
        "sub": "7",
        "name": "Jane Doe",
        "preferred_username": "jdoe",
        "email": "jane.doe@example.com",
        "locale": "en_US",
        "zoneinfo": "Europe/Berlin",
        "company_id": 1,
        "company_name": "Example Co",
        "scope": "all",
    }
    body.update(over)
    return body


def odoo_discovery_document(issuer: str = ODOO_BROWSER) -> dict[str, Any]:
    """The provider's ``/.well-known/oauth-authorization-server`` document."""
    methods = ["client_secret_basic", "client_secret_post", "none"]
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/oauth2/authorize",
        "token_endpoint": f"{issuer}/oauth2/token",
        "revocation_endpoint": f"{issuer}/oauth2/revoke",
        "introspection_endpoint": f"{issuer}/oauth2/introspect",
        "userinfo_endpoint": f"{issuer}/oauth2/userinfo",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": methods,
        "scopes_supported": ["all"],
    }


def s256(verifier: str) -> str:
    """PKCE S256 challenge of ``verifier`` (base64url, no padding)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def query_of(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query, keep_blank_values=True)


# ── Fake provider ────────────────────────────────────────────────────────────

# A route answer: ``(status, json_body)``, an ``httpx.Response``, an exception
# instance (raised, e.g. ``httpx.ConnectError``) or a callable taking the
# request and returning one of those.
Answer = Any


@dataclass
class RecordedRequest:
    method: str
    url: str  # without the query string
    query: dict[str, list[str]]
    headers: dict[str, str]  # lower-cased names
    form: dict[str, str]  # urlencoded body, single values


def _unread(response: httpx.Response) -> httpx.Response:
    """``response`` with its body still to be read, as a real transport delivers
    it. ``request_capped`` reads raw bytes, which httpx refuses on a response
    built from ``content=``/``json=`` (already consumed). A response built with
    an unread body (async generator), e.g. a compressed one, passes unchanged."""
    if not response.is_stream_consumed:
        return response

    async def body() -> AsyncIterator[bytes]:
        yield response.content

    return httpx.Response(response.status_code, headers=response.headers, content=body())


def gzipped(status: int, payload: dict[str, Any]) -> Answer:
    """An answer with a gzipped JSON body, still to be read (Google's shape)."""

    async def body() -> AsyncIterator[bytes]:
        yield gzip.compress(json.dumps(payload).encode())

    return lambda _request: httpx.Response(
        status,
        headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
        content=body(),
    )


class FakeProvider:
    """Records provider requests and answers them like the Odoo module.

    ``POST TOKEN_URL`` dispatches on ``grant_type``: ``code_answer`` for
    ``authorization_code``, ``refresh_answer`` for ``refresh_token``.
    ``GET USERINFO_URL`` answers ``userinfo_answer``. ``routes`` adds or
    overrides answers by ``(METHOD, url)``; anything else is a 404.
    """

    def __init__(self) -> None:
        self.requests: list[RecordedRequest] = []
        self.code_answer: Answer = (200, odoo_token_response())
        self.refresh_answer: Answer = (
            200,
            odoo_token_response(access_token=ROTATED_ACCESS, refresh_token=ROTATED_REFRESH),
        )
        self.userinfo_answer: Answer = (200, odoo_userinfo())
        self.routes: dict[tuple[str, str], Answer] = {}

    # -- inspection
    def calls(self, url: str, method: str | None = None) -> list[RecordedRequest]:
        return [
            r for r in self.requests
            if r.url == url and (method is None or r.method == method)
        ]

    def token_calls(self, grant_type: str | None = None) -> list[RecordedRequest]:
        return [
            r for r in self.calls(TOKEN_URL, "POST")
            if grant_type is None or r.form.get("grant_type") == grant_type
        ]

    @property
    def userinfo_calls(self) -> list[RecordedRequest]:
        return self.calls(USERINFO_URL, "GET")

    # -- transport
    def _answer_for(self, rec: RecordedRequest) -> Answer:
        key = (rec.method, rec.url)
        if key in self.routes:
            return self.routes[key]
        if key == ("POST", TOKEN_URL):
            if rec.form.get("grant_type") == "refresh_token":
                return self.refresh_answer
            return self.code_answer
        if key == ("GET", USERINFO_URL):
            return self.userinfo_answer
        return (404, {"error": "not_found"})

    def handle(self, request: httpx.Request) -> httpx.Response:
        parts = urlsplit(str(request.url))
        body = request.content.decode("utf-8") if request.content else ""
        form: dict[str, str] = {}
        if body and "json" not in request.headers.get("content-type", ""):
            form = {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}
        rec = RecordedRequest(
            method=request.method,
            url=urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")),
            query=parse_qs(parts.query, keep_blank_values=True),
            headers={k.lower(): v for k, v in request.headers.items()},
            form=form,
        )
        self.requests.append(rec)
        answer = self._answer_for(rec)
        if callable(answer) and not isinstance(answer, httpx.Response):
            answer = answer(request)
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, httpx.Response):
            return _unread(answer)
        status, payload = answer
        return _unread(httpx.Response(
            status,
            content=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        ))


@contextmanager
def fake_provider(provider: FakeProvider | None = None) -> Iterator[FakeProvider]:
    """Patch the provider HTTP seam with a recording ``MockTransport``.

    Inside the block, any real outbound HTTP is refused (``no_outbound_http``).
    """
    fake = provider or FakeProvider()
    transport = httpx.MockTransport(fake.handle)

    def factory(timeout: float = 10.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=transport, timeout=timeout, follow_redirects=False
        )

    with no_outbound_http(), patch(PROVIDER_HTTP_CLIENT, new=factory):
        yield fake


@contextmanager
def google_unconfigured() -> Iterator[None]:
    """Google OAuth off, so the app path is proven independent of it."""
    with (
        patch.object(settings, "GOOGLE_CLIENT_ID", None),
        patch.object(settings, "GOOGLE_CLIENT_SECRET", None),
    ):
        yield


# ── API helpers ──────────────────────────────────────────────────────────────


def create_oauth_app(
    client: TestClient, su_headers: dict[str, str], **over: Any
) -> dict[str, Any]:
    """POST /admin/oauth-apps (201) with :func:`oauth_app_payload` + overrides."""
    r = client.post(ADMIN_OAUTH_APPS_URL, headers=su_headers, json=oauth_app_payload(**over))
    assert r.status_code == 201, r.text
    return r.json()


def update_oauth_app(
    client: TestClient, su_headers: dict[str, str], app_id: str, **fields: Any
) -> dict[str, Any]:
    """PATCH /admin/oauth-apps/{id} (200)."""
    r = client.patch(f"{ADMIN_OAUTH_APPS_URL}/{app_id}", headers=su_headers, json=fields)
    assert r.status_code == 200, r.text
    return r.json()


def create_oauth2_app_credential(
    client: TestClient,
    headers: dict[str, str],
    app_id: str | None,
    **fields: Any,
) -> dict[str, Any]:
    """POST /credentials/ of type ``oauth2_app`` choosing ``app_id`` (200)."""
    credential_data = {"oauth_app_id": app_id, **fields.pop("credential_data", {})}
    r = client.post(
        f"{API}/credentials/",
        headers=headers,
        json={
            "name": fields.pop("name", f"odoo-{random_lower_string()[:10]}"),
            "type": "oauth2_app",
            "credential_data": credential_data,
            **fields,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def authorize_oauth2_app(
    client: TestClient, headers: dict[str, str], credential_id: str
) -> dict[str, Any]:
    """POST /credentials/{id}/oauth/authorize (200); returns the body."""
    r = client.post(f"{API}/credentials/{credential_id}/oauth/authorize", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def post_oauth_callback(
    client: TestClient, state: str, code: str = "odoo-auth-code"
) -> httpx.Response:
    """POST /credentials/oauth/callback; returns the raw response."""
    return client.post(OAUTH_CALLBACK_URL, json={"code": code, "state": state})


def authorize_and_callback(
    client: TestClient,
    headers: dict[str, str],
    credential_id: str,
    *,
    provider: FakeProvider | None = None,
    code: str = "odoo-auth-code",
) -> dict[str, Any]:
    """Authorize, then complete the callback against the fake provider.

    Pass ``provider`` when already inside :func:`fake_provider` (its answers
    and recordings are used); otherwise a default fake is opened for the call.
    Returns ``{"authorize": <body>, "callback": <body>}``.
    """
    def run() -> dict[str, Any]:
        authorize = authorize_oauth2_app(client, headers, credential_id)
        r = post_oauth_callback(client, authorize["state"], code)
        assert r.status_code == 200, r.text
        return {"authorize": authorize, "callback": r.json()}

    if provider is not None:
        return run()
    with fake_provider():
        return run()


def get_oauth_metadata(
    client: TestClient, headers: dict[str, str], credential_id: str
) -> dict[str, Any]:
    """GET /credentials/{id}/oauth/metadata (200)."""
    r = client.get(f"{API}/credentials/{credential_id}/oauth/metadata", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def granted_oauth2_app_credential(
    client: TestClient,
    su_headers: dict[str, str],
    headers: dict[str, str],
    *,
    provider: FakeProvider | None = None,
    app: dict[str, Any] | None = None,
    **app_over: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Create an app (unless given), a credential of ``headers``' user, and
    authorize it. Returns ``(app, credential)``."""
    app = app or create_oauth_app(client, su_headers, **app_over)
    credential = create_oauth2_app_credential(client, headers, app["id"])
    authorize_and_callback(client, headers, credential["id"], provider=provider)
    return app, credential
