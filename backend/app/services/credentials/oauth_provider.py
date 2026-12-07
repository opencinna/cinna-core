"""OAuth provider plumbing shared by credential OAuth flows.

An :class:`OAuthProvider` describes the authorization server a credential's
OAuth flow talks to: Google (the ``*_oauth`` types, configured from settings)
or an admin-registered OAuth Application (``oauth2_app``, from its
``oauth_app`` row). :func:`resolve_provider` picks it from the credential.

``provider_http_client`` is the single outbound HTTP client for OAuth
Application discovery, token and userinfo calls, and the test seam: tests patch
``app.services.credentials.oauth_provider.provider_http_client`` with a client
built on ``httpx.MockTransport``. Callers must look it up through the module
(``oauth_provider.provider_http_client(...)``) so the patch applies.

The OAuth Application client secret is decrypted only inside
:func:`app_provider` and never logged.
"""

import base64
import hashlib
import secrets
import uuid
import zlib
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

import httpx
from fastapi import HTTPException
from sqlmodel import Session

from app.core.config import settings
from app.core.security import decrypt_field
from app.models.credentials.credential import Credential
from app.models.credentials.oauth_app import OAuthApp

DEFAULT_PROVIDER_TIMEOUT = 10.0

GOOGLE_AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"

# Credential types whose provider is an admin-registered OAuth Application.
APP_OAUTH_TYPE = "oauth2_app"

ProviderKind = Literal["google", "app"]
UnavailableKind = Literal["not_configured", "app_required", "app_disabled", "app_not_found"]


def provider_http_client(timeout: float = DEFAULT_PROVIDER_TIMEOUT) -> httpx.AsyncClient:
    """An async client for provider calls. Redirects are never followed."""
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False)


# Headers describing the body as sent on the wire, not the decoded body.
_WIRE_BODY_HEADERS = ("content-encoding", "content-length", "transfer-encoding")

# Real content codings we do not decode. Any other unknown token (``utf-8``,
# ``none``) is a mislabelled plain body.
_REFUSED_ENCODINGS = frozenset({"deflate", "br", "zstd", "compress", "x-compress"})


class ProviderResponseTooLarge(httpx.HTTPError):
    """A provider response body exceeded its size cap (aborted mid-stream)."""


def _gunzip_capped(data: bytes, max_bytes: int) -> bytearray:
    """Decompress every gzip member of ``data``, never past ``max_bytes`` + 1.

    Zero padding after the last member is ignored; other trailing bytes are an
    error.
    """
    body = bytearray()
    while data:
        member = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
        try:
            body.extend(member.decompress(data, max_bytes + 1 - len(body)))
        except zlib.error as exc:
            raise httpx.DecodingError("corrupt gzip response body") from exc
        if len(body) > max_bytes:
            raise ProviderResponseTooLarge(f"response body over {max_bytes} bytes")
        if not member.eof:
            raise httpx.DecodingError("truncated gzip response body")
        data = member.unused_data
        if not data.strip(b"\0"):
            break
    return body


async def read_capped(response: httpx.Response, max_bytes: int) -> bytes:
    """The decoded body of an unread streamed ``response``.

    For callers that must look at the status before the body; others use
    :func:`request_capped`, which documents the cap, encodings and errors. Send
    the request with ``Accept-Encoding: identity``.

    The body is read raw because httpx decodes a whole chunk before the cap can
    be checked, so a few hundred bytes could expand to hundreds of megabytes.
    """
    # Repeated headers are joined with a comma, so this covers them too.
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if "," in encoding or encoding in _REFUSED_ENCODINGS:
        raise httpx.DecodingError("unsupported response content encoding")
    body = bytearray()
    async for chunk in response.aiter_raw():
        body.extend(chunk)
        if len(body) > max_bytes:
            raise ProviderResponseTooLarge(f"response body over {max_bytes} bytes")
    if encoding in ("gzip", "x-gzip"):
        body = _gunzip_capped(bytes(body), max_bytes)
    return bytes(body)


async def request_capped(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_bytes: int,
    **kwargs: Any,
) -> httpx.Response:
    """Send a request and buffer the body, aborting once it passes ``max_bytes``.

    Returns a fully read, decoded response (``status_code``, ``headers``,
    ``json()``). Always asks for an uncompressed body; a provider that gzips
    anyway is accepted. The cap applies to the body as sent and as decoded.

    Raises (both are ``httpx.HTTPError``, so callers' transport-error handling
    covers them):
        ProviderResponseTooLarge: the body is over the cap.
        httpx.DecodingError: stacked encodings, a real coding other than gzip
            (an unknown token such as ``utf-8`` is read as a plain body), or a
            corrupt or truncated gzip body.
    """
    request_headers = httpx.Headers(kwargs.pop("headers", None))
    request_headers["Accept-Encoding"] = "identity"
    async with client.stream(method, url, headers=request_headers, **kwargs) as response:
        body = await read_capped(response, max_bytes)
        # ``body`` is already decoded; keeping Content-Encoding would make httpx
        # decode it a second time.
        headers = response.headers.copy()
        for name in _WIRE_BODY_HEADERS:
            headers.pop(name, None)
        return httpx.Response(response.status_code, headers=headers, content=body)


@dataclass(frozen=True)
class OAuthProvider:
    kind: ProviderKind
    # "Google" or the OAuth Application's name; used in user-facing messages.
    display_name: str
    authorization_endpoint: str
    token_endpoint: str
    userinfo_endpoint: str | None
    client_id: str
    client_secret: str | None = field(repr=False)
    auth_method: str
    scopes: list[str]
    use_pkce: bool
    redirect_uri: str
    extra_authorize_params: dict[str, str]
    app_id: uuid.UUID | None = None


class OAuthProviderUnavailable(Exception):
    """The credential's provider cannot be used right now.

    ``kind``: ``not_configured`` (Google client not set up), ``app_required``
    (``oauth2_app`` credential with no app), ``app_not_found``, ``app_disabled``.
    """

    def __init__(self, kind: UnavailableKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message

    def to_http_exception(self) -> HTTPException:
        """The web/mobile flow's error: Google unconfigured keeps its plain
        501; app problems are coded (``oauth_app_*``)."""
        if self.kind == "not_configured":
            return HTTPException(status_code=501, detail=self.message)
        status = 409 if self.kind == "app_disabled" else 422
        code = {
            "app_required": "oauth_app_required",
            "app_not_found": "oauth_app_not_found",
            "app_disabled": "oauth_app_disabled",
        }[self.kind]
        return HTTPException(
            status_code=status, detail={"code": code, "message": self.message}
        )


def is_google_type(credential_type: str) -> bool:
    from app.services.credentials.oauth_credentials_service import OAUTH_SCOPES

    return credential_type in OAUTH_SCOPES


def google_provider(credential_type: str | None = None) -> OAuthProvider:
    """Today's Google configuration. ``credential_type`` selects the scopes
    (none needed for token calls).

    Raises:
        OAuthProviderUnavailable: ``not_configured`` when Google OAuth is off.
    """
    from app.services.credentials.oauth_credentials_service import OAUTH_SCOPES

    if not settings.google_oauth_enabled:
        raise OAuthProviderUnavailable("not_configured", "Google OAuth is not configured")
    return OAuthProvider(
        kind="google",
        display_name="Google",
        authorization_endpoint=GOOGLE_AUTHORIZATION_URL,
        token_endpoint=GOOGLE_TOKEN_URL,
        userinfo_endpoint=GOOGLE_USERINFO_URL,
        client_id=settings.GOOGLE_CLIENT_ID or "",
        client_secret=settings.GOOGLE_CLIENT_SECRET,
        auth_method="client_secret_post",
        scopes=list(OAUTH_SCOPES.get(credential_type or "", [])),
        use_pkce=False,
        redirect_uri=settings.credentials_oauth_redirect_uri,
        # Request a refresh token and always show consent to get one.
        extra_authorize_params={"access_type": "offline", "prompt": "consent"},
    )


def app_provider(app: OAuthApp) -> OAuthProvider:
    """Provider of an OAuth Application row (enabled check is the caller's)."""
    return OAuthProvider(
        kind="app",
        display_name=app.name,
        authorization_endpoint=app.authorization_endpoint,
        token_endpoint=app.token_endpoint,
        userinfo_endpoint=app.userinfo_endpoint or None,
        client_id=app.client_id,
        client_secret=(
            decrypt_field(app.client_secret_encrypted) if app.client_secret_encrypted else None
        ),
        auth_method=app.token_endpoint_auth_method,
        scopes=(app.scopes or "").split(),
        use_pkce=app.use_pkce,
        redirect_uri=settings.credentials_oauth_redirect_uri,
        extra_authorize_params={},
        app_id=app.id,
    )


def load_app(session: Session, app_id: uuid.UUID | None) -> OAuthApp:
    """The credential's app, enabled or not.

    Raises:
        OAuthProviderUnavailable: ``app_required`` / ``app_not_found``.
    """
    if app_id is None:
        raise OAuthProviderUnavailable(
            "app_required", "This credential has no OAuth application selected"
        )
    app = session.get(OAuthApp, app_id)
    if app is None:
        raise OAuthProviderUnavailable(
            "app_not_found", "The credential's OAuth application no longer exists"
        )
    return app


def resolve_provider(session: Session, credential: Credential) -> OAuthProvider:
    """The provider of an OAuth credential, dispatched by type.

    Raises:
        OAuthProviderUnavailable: provider unusable (see its ``kind``).
        ValueError: the type is not an OAuth type.
    """
    credential_type = credential.type.value
    if is_google_type(credential_type):
        return google_provider(credential_type)
    if credential_type == APP_OAUTH_TYPE:
        app = load_app(session, credential.oauth_app_id)
        if not app.enabled:
            raise OAuthProviderUnavailable(
                "app_disabled",
                f"The OAuth application '{app.name}' is disabled by an administrator",
            )
        return app_provider(app)
    raise ValueError(f"Unknown or non-OAuth credential type: {credential_type}")


def client_auth(
    provider: OAuthProvider, form: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """Add client authentication to a token-endpoint request.

    ``client_secret_post``: id + secret in the form; ``client_secret_basic``:
    HTTP Basic with both form-urlencoded first (RFC 6749 §2.3.1); ``none``:
    ``client_id`` in the form only. Returns ``(form, headers)``.
    """
    form = dict(form)
    headers = {"Accept": "application/json"}
    if provider.auth_method == "client_secret_basic":
        raw = f"{quote_plus(provider.client_id, safe='')}:{quote_plus(provider.client_secret or '', safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(raw.encode()).decode()
    else:
        form["client_id"] = provider.client_id
        if provider.auth_method == "client_secret_post" and provider.client_secret is not None:
            form["client_secret"] = provider.client_secret
    return form, headers


def pkce_pair() -> tuple[str, str]:
    """``(code_verifier, S256 code_challenge)``; the challenge is base64url, no padding."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def authorization_url(
    provider: OAuthProvider, state: str, code_challenge: str | None = None
) -> str:
    """Authorization URL; params are merged into any query the endpoint has."""
    params: dict[str, Any] = {
        "client_id": provider.client_id,
        "redirect_uri": provider.redirect_uri,
        "response_type": "code",
    }
    if provider.scopes:
        params["scope"] = " ".join(provider.scopes)
    params["state"] = state
    if code_challenge:
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = "S256"
    params.update(provider.extra_authorize_params)

    parts = urlsplit(provider.authorization_endpoint)
    existing = parse_qsl(parts.query, keep_blank_values=True)
    query = urlencode([*existing, *params.items()])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
