"""Pure helpers of ``app.services.credentials.oauth_provider``.

Plan: docs/plans/oauth2_app_credentials_plan.md §1.5, §4.1 (D-10). Covers the
token-endpoint client authentication encodings (RFC 6749 §2.3.1), the
authorization URL query merge, the PKCE S256 challenge (RFC 7636 App. B),
``oauth_status`` with the app-enabled flag, and compressed provider responses:
``request_capped`` itself and the Google token exchanges on top of it.
"""
import asyncio
import base64
import gzip
import json
import tracemalloc
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from app.core.config import settings
from app.services.credentials.oauth_credentials_service import (
    REFRESH_ERROR_REAUTH_REQUIRED,
    OAuthCredentialsService,
    OAuthRefreshError,
)
from app.services.credentials.oauth_provider import (
    GOOGLE_TOKEN_URL,
    OAuthProvider,
    ProviderResponseTooLarge,
    authorization_url,
    client_auth,
    pkce_pair,
    request_capped,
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


class _WireStream(httpx.AsyncByteStream):
    """An unread body, as a real transport delivers it. ``content=`` would be
    decoded when the mock response is built and hide decoding bugs."""

    def __init__(self, *chunks: bytes) -> None:
        self._chunks = chunks
        self.chunks_read = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.chunks_read += 1
            yield chunk


def _request_capped(
    stream: _WireStream,
    *,
    encoding: str | None = None,
    max_bytes: int = 1024,
    seen: list[httpx.Request] | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """``request_capped`` against a provider answering 200 with ``stream``."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        headers = {"Content-Encoding": encoding} if encoding else {}
        return httpx.Response(200, headers=headers, stream=stream)

    async def send() -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await request_capped(
                client, "GET", "https://idp.example.com/me", max_bytes=max_bytes, **kwargs
            )

    return asyncio.run(send())


def _request_capped_gzip(body: bytes, *, max_bytes: int) -> httpx.Response:
    """``request_capped`` against a provider answering with ``body`` gzipped."""
    wire = gzip.compress(body)
    assert len(wire) <= max_bytes  # only the decoded size can trip the cap

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            headers=[
                ("Content-Type", "application/json; charset=iso-8859-1"),
                ("Content-Encoding", "gzip"),
                ("Content-Length", str(len(wire))),
                ("Set-Cookie", "a=1"),
                ("Set-Cookie", "b=2"),
            ],
            stream=_WireStream(wire),
        )

    async def send() -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await request_capped(
                client, "POST", "https://idp.example.com/token", max_bytes=max_bytes
            )

    return asyncio.run(send())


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


def test_request_capped_returns_a_gzip_body_decoded() -> None:
    """The returned response drops the headers describing the compressed body
    and keeps the others, repeated ones included."""
    payload = {"error": "invalid_client", "error_description": "x" * 200}
    body = json.dumps(payload).encode()
    response = _request_capped_gzip(body, max_bytes=1024)
    assert response.status_code == 401
    assert response.content == body
    assert response.json() == payload
    assert "content-encoding" not in response.headers
    assert response.headers["content-length"] == str(len(body))  # set by httpx
    assert response.headers.get_list("set-cookie") == ["a=1", "b=2"]
    assert response.charset_encoding == "iso-8859-1"


def test_request_capped_applies_the_cap_to_decoded_bytes() -> None:
    with pytest.raises(ProviderResponseTooLarge):
        _request_capped_gzip(b"x" * 10_000, max_bytes=1024)


@pytest.mark.parametrize(
    "headers", [None, {"accept-encoding": "gzip"}, [("ACCEPT-ENCODING", "br"), ("X-Other", "1")]]
)
def test_request_capped_always_asks_for_identity(headers: Any) -> None:
    seen: list[httpx.Request] = []
    kwargs = {} if headers is None else {"headers": headers}
    _request_capped(_WireStream(b"{}"), seen=seen, **kwargs)
    assert seen[0].headers.get_list("accept-encoding") == ["identity"]
    if isinstance(headers, list):
        assert seen[0].headers["x-other"] == "1"


@pytest.mark.parametrize("encoding", [None, "identity"])
def test_request_capped_stops_reading_once_chunks_pass_the_cap(encoding: str | None) -> None:
    at_cap = _WireStream(b"x" * 512, b"y" * 512)
    assert _request_capped(at_cap, encoding=encoding).content == b"x" * 512 + b"y" * 512

    over = _WireStream(*[b"x" * 400] * 10)
    with pytest.raises(ProviderResponseTooLarge):
        _request_capped(over, encoding=encoding)
    assert over.chunks_read == 3


@pytest.mark.parametrize("encoding", ["gzip", "X-GZIP"])
def test_request_capped_accepts_gzip_up_to_the_cap(encoding: str) -> None:
    """Every member of a multi-member body is decoded and counts to the cap."""
    wire = gzip.compress(b"a" * 1000) + gzip.compress(b"b" * 24)
    stream = _WireStream(wire[:15], wire[15:])
    assert _request_capped(stream, encoding=encoding).content == b"a" * 1000 + b"b" * 24
    with pytest.raises(ProviderResponseTooLarge):
        _request_capped(_WireStream(wire + gzip.compress(b"c")), encoding=encoding)


def test_request_capped_does_not_expand_a_gzip_bomb() -> None:
    wire = gzip.compress(bytes(32 * 1024 * 1024))
    tracemalloc.start()
    try:
        with pytest.raises(ProviderResponseTooLarge):
            _request_capped(_WireStream(wire), encoding="gzip", max_bytes=64 * 1024)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 4 * 1024 * 1024


@pytest.mark.parametrize(
    "encoding",
    ["gzip, gzip", "gzip, identity", "deflate", "br", "zstd", "compress", "x-compress"],
)
def test_request_capped_refuses_other_encodings_unread(encoding: str) -> None:
    stream = _WireStream(gzip.compress(gzip.compress(b"{}")))
    with pytest.raises(httpx.DecodingError):
        _request_capped(stream, encoding=encoding)
    assert stream.chunks_read == 0


@pytest.mark.parametrize("encoding", ["utf-8", "none"])
def test_request_capped_reads_an_unknown_encoding_token_as_plain(encoding: str) -> None:
    assert _request_capped(_WireStream(b'{"sub": "7"}'), encoding=encoding).json() == {"sub": "7"}
    with pytest.raises(ProviderResponseTooLarge):
        _request_capped(_WireStream(b"x" * 1025), encoding=encoding)


_GZIPPED = gzip.compress(b'{"sub": "7"}', mtime=0)  # fixed bytes: stable across runs


def test_request_capped_ignores_zero_padding_after_gzip() -> None:
    response = _request_capped(_WireStream(_GZIPPED + bytes(8)), encoding="gzip")
    assert response.json() == {"sub": "7"}


@pytest.mark.parametrize(
    "wire",
    [
        _GZIPPED[:5],
        _GZIPPED[:-8],  # whole payload, checksum missing
        _GZIPPED[:-8] + bytes(8),  # wrong checksum
        _GZIPPED + _GZIPPED[:-1],
        _GZIPPED + b"trailing",
        _GZIPPED + bytes(8) + b"trailing",
        bytes(8),
        b'{"sub": "7"}',
    ],
    ids=[
        "truncated-header",
        "checksum-missing",
        "wrong-checksum",
        "second-member-truncated",
        "trailing-text",
        "zero-padding-then-text",
        "zero-bytes-only",
        "not-gzip-at-all",
    ],
)
def test_request_capped_rejects_a_broken_gzip_body(wire: bytes) -> None:
    with pytest.raises(httpx.DecodingError):
        _request_capped(_WireStream(wire), encoding="gzip")


# ── Google token exchanges on a compressed answer ────────────────────────────
# Regression: Google gzips its token responses, and every connect and refresh
# failed. Only the transport is mocked, so any change to how the body is read
# is covered.


@contextmanager
def _google_token_endpoint(status: int, wire: bytes, encoding: str) -> Iterator[None]:
    """Google OAuth configured, its token endpoint answering ``wire`` unread."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, str(request.url)) == ("POST", GOOGLE_TOKEN_URL)
        return httpx.Response(
            status,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Content-Encoding": encoding,
            },
            stream=_WireStream(wire),
        )

    def factory(timeout: float = 10.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=timeout)

    with (
        patch.object(settings, "GOOGLE_CLIENT_ID", "google-client"),
        patch.object(settings, "GOOGLE_CLIENT_SECRET", "google-secret"),
        patch("app.services.credentials.oauth_provider.provider_http_client", new=factory),
    ):
        yield


_TOKEN_DATA = {"access_token": "ya29.dummy", "expires_in": 3599, "token_type": "Bearer"}
_INVALID_GRANT = b'{"error": "invalid_grant"}'


def test_google_code_exchange_reads_a_gzipped_token_response() -> None:
    with _google_token_endpoint(200, gzip.compress(json.dumps(_TOKEN_DATA).encode()), "gzip"):
        result = asyncio.run(OAuthCredentialsService._exchange_authorization_code("code"))
    assert result == _TOKEN_DATA


def test_google_refresh_reads_a_gzipped_token_response() -> None:
    with _google_token_endpoint(200, gzip.compress(json.dumps(_TOKEN_DATA).encode()), "gzip"):
        result = asyncio.run(OAuthCredentialsService._exchange_refresh_token("refresh"))
    assert result == _TOKEN_DATA


@pytest.mark.parametrize(
    ("wire", "encoding"),
    [(gzip.compress(_INVALID_GRANT), "gzip"), (_INVALID_GRANT, "utf-8")],
    ids=["gzip", "mislabelled-utf-8"],
)
def test_google_refresh_invalid_grant_needs_reauth(wire: bytes, encoding: str) -> None:
    """The error code is read from the body, so the user is asked to reconnect
    instead of the refresh being retried."""
    with _google_token_endpoint(400, wire, encoding):
        with pytest.raises(OAuthRefreshError) as caught:
            asyncio.run(OAuthCredentialsService._exchange_refresh_token("refresh"))
    assert caught.value.kind == REFRESH_ERROR_REAUTH_REQUIRED
