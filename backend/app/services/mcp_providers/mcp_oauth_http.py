"""The HTTP calls of signing in to an MCP server. No database.

The server, and whatever it names, belongs to a stranger: a plugin may have put
its url there. So every call goes through ``pinned_http``, is bounded in time
and size, and nothing a server answers is quoted in an error or logged.

Discovery is RFC 9728 (the server names its authorization server) and RFC 8414
(that one names its endpoints), with the older fallbacks clients still meet.
"""
import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import SplitResult, urlsplit

import httpx

from app.core.config import settings
from app.services.common import pinned_http
from app.services.common.egress_guard import (
    EgressBlockedError,
    validate_external_endpoint_url,
)
from app.services.credentials.oauth_provider import request_capped

logger = logging.getLogger(__name__)

MAX_ANSWER_BYTES = 256 * 1024
# One call, all told: the name lookup, connecting, waiting, the body.
CALL_TIMEOUT_SECONDS = 15.0
PROBE_TIMEOUT_SECONDS = 5.0
DISCOVERY_TIMEOUT_SECONDS = 20.0

_MAX_URL = 2048
_ERROR_CODE_RE = re.compile(r"[a-z0-9_]{1,64}")
_RESOURCE_METADATA_RE = re.compile(
    r'(?:^|[\s,])resource_metadata\s*=\s*"?([^\s",]{1,2048})', re.IGNORECASE
)
_PRM = "/.well-known/oauth-protected-resource"
_ASM = "/.well-known/oauth-authorization-server"
_OIDC = "/.well-known/openid-configuration"

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "cinna-mcp-probe", "version": "1.0.0"},
    },
}
MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


class MCPProviderOAuthError(Exception):
    """OAuth/DCR error for the MCP-provider flow. ``message`` is for the user.

    ``oauth_error`` is the server's own error code (``invalid_grant``), when it
    gave one.
    """

    def __init__(
        self, message: str, status_code: int = 400, oauth_error: str | None = None
    ):
        self.message = message
        self.status_code = status_code
        self.oauth_error = oauth_error
        super().__init__(message)


@dataclass(frozen=True)
class ServerAnswer:
    """What a server says to somebody who isn't signed in."""

    #: ``open``: no sign-in needed. ``challenge``: 401. ``unknown``: anything else.
    kind: Literal["open", "challenge", "unknown"]
    #: Where the 401 said its sign-in is described; same origin as the server.
    resource_metadata: str | None = None


# ── Urls ────────────────────────────────────────────────────────────────────


def split_url(url: Any) -> SplitResult | None:
    """The parts of an absolute http(s) url a browser would read the same way."""
    if not isinstance(url, str) or len(url) > _MAX_URL:
        return None
    # A backslash ends the host for a browser, but not for ``urlsplit``.
    if any(c in '\\<>"' or c.isspace() or not c.isprintable() for c in url):
        return None
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises on an invalid port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return None if "@" in parts.netloc else parts


def raw_host(url: Any) -> str:
    """The host a client connects to, as ASCII; "" when there is none.

    What ``httpx`` sends to, which is what a browser does too: not what Python's
    older IDNA codec makes of the name (``atlaßian.com`` is not ``atlassian.com``).
    """
    if split_url(url) is None:
        return ""
    try:
        host = httpx.URL(str(url)).raw_host.decode("ascii")
    except (httpx.InvalidURL, UnicodeError, ValueError):
        return ""
    return host.lower()


def display_host(url: Any) -> str:
    """The host of ``url`` as shown to a user, with its port; "" if it has none."""
    host, parts = raw_host(url), split_url(url)
    if not host or parts is None:
        return ""
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{parts.port}" if parts.port not in (None, 443) else host


def related_hosts(first: str, second: str) -> bool:
    """The same site: equal hosts, or one a subdomain of the other.

    A parent must have two labels at least, so ``com`` relates to nobody.
    Addresses relate only to themselves, and so do names that could be read as
    one (a last label that is a number or ``0x``...) or that end in a dot.
    """
    a, b = first.strip("[]").lower(), second.strip("[]").lower()
    if not a or not b:
        return False
    if a == b:
        return True
    if ":" in a or ":" in b or a.endswith(".") or b.endswith("."):
        return False
    if any(_address_like(h.rsplit(".", 1)[-1]) for h in (a, b)):
        return False
    return any(
        child.endswith(f".{parent}") and parent.count(".") >= 1
        for child, parent in ((a, b), (b, a))
    )


def _address_like(label: str) -> bool:
    return label.isdigit() or label.startswith("0x")


def require_one_site(metadata: dict[str, Any]) -> None:
    """The sign-in, token and registration endpoints are all of one site.

    Raises:
        MCPProviderOAuthError
    """
    sign_in = raw_host(metadata.get("authorization_endpoint"))
    for key in ("token_endpoint", "registration_endpoint"):
        if metadata.get(key) and not related_hosts(sign_in, raw_host(metadata[key])):
            raise MCPProviderOAuthError(
                "The server's sign-in and token addresses are of different sites."
            )


def _origin(parts: SplitResult) -> tuple[str, str | None, int | None]:
    default = 443 if parts.scheme == "https" else 80
    return parts.scheme, parts.hostname, parts.port or default


def _base(parts: SplitResult) -> str:
    return f"{parts.scheme}://{parts.netloc}"


def checked_endpoint(url: Any, what: str) -> str:
    """An endpoint of an authorization server: https, unless this is a server
    that allows private hosts (local development).

    Raises:
        MCPProviderOAuthError
    """
    parts = split_url(url)
    if parts is None or parts.fragment:
        raise MCPProviderOAuthError(f"The server's {what} address is not valid.")
    if parts.scheme != "https" and not settings.MCP_PROVIDER_ALLOW_PRIVATE_HOSTS:
        raise MCPProviderOAuthError(f"The server's {what} address must use https.")
    return str(url)


def _is_http(url: str) -> bool:
    return url.strip().lower().startswith("http://")


# ── Calls ───────────────────────────────────────────────────────────────────


async def _send(
    method: str, url: str, *, what: str, allow_http: bool = False, **kwargs: Any
) -> httpx.Response:
    """One call, its body read. Every failure is an :class:`MCPProviderOAuthError`."""
    try:
        async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
            async with pinned_http.client(
                timeout=CALL_TIMEOUT_SECONDS, allow_http=allow_http
            ) as client:
                return await request_capped(
                    client, method, url, max_bytes=MAX_ANSWER_BYTES, **kwargs
                )
    except EgressBlockedError as exc:
        raise MCPProviderOAuthError(str(exc)) from None
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError):
        raise MCPProviderOAuthError(f"{what} could not be reached.") from None


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    try:
        body = response.json()
    except (ValueError, RecursionError):
        return None
    return body if isinstance(body, dict) else None


async def ask(url: str, *, allow_http: bool = False) -> ServerAnswer:
    """Say ``initialize`` to an MCP server without a sign-in. Never raises.

    Only the status and the headers are read: the answer may be a stream.
    """
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            async with pinned_http.client(
                timeout=PROBE_TIMEOUT_SECONDS, allow_http=allow_http
            ) as client:
                async with client.stream(
                    "POST", url, json=INITIALIZE, headers=MCP_HEADERS
                ) as response:
                    if response.status_code == 200:
                        return ServerAnswer("open")
                    if response.status_code != 401:
                        return ServerAnswer("unknown")
                    challenge = response.headers.get("www-authenticate", "")
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError):
        return ServerAnswer("unknown")
    return ServerAnswer("challenge", _resource_metadata(url, challenge))


def _resource_metadata(url: str, challenge: str) -> str | None:
    found = _RESOURCE_METADATA_RE.search(challenge)
    server, named = split_url(url), split_url(found.group(1)) if found else None
    if server is None or named is None or _origin(server) != _origin(named):
        return None
    return found.group(1) if found else None


# ── Discovery ───────────────────────────────────────────────────────────────


async def discover(
    endpoint_url: str, answer: ServerAnswer | None = None
) -> dict[str, Any]:
    """The metadata of the authorization server behind an MCP server.

    ``authorization_endpoint`` and ``token_endpoint`` are checked, and
    ``_as_base`` is the server's own name for itself (its issuer). ``answer`` is
    what the MCP server has just said, when the caller has asked it.

    Raises:
        MCPProviderOAuthError
    """
    try:
        endpoint_url = validate_external_endpoint_url(endpoint_url)
    except EgressBlockedError as exc:
        raise MCPProviderOAuthError(str(exc)) from None
    parts = split_url(endpoint_url)
    if parts is None:
        raise MCPProviderOAuthError("The server's address is not valid.")
    try:
        async with asyncio.timeout(DISCOVERY_TIMEOUT_SECONDS):
            return await _discover(endpoint_url, parts, answer)
    except TimeoutError:
        raise MCPProviderOAuthError("The server took too long to answer.") from None


async def _discover(
    endpoint_url: str, parts: SplitResult, answer: ServerAnswer | None
) -> dict[str, Any]:
    allow_http = _is_http(endpoint_url)
    if answer is None:
        answer = await ask(endpoint_url, allow_http=allow_http)
    issuer = await _named_issuer(parts, answer, allow_http)
    # A server that names none is its own.
    issuer = checked_endpoint(issuer or _base(parts), "authorization server")

    failure: MCPProviderOAuthError | None = None
    for url in _metadata_urls(issuer):
        try:
            metadata = await _metadata(url, issuer)
        except MCPProviderOAuthError as exc:
            failure = failure or exc
            continue
        if metadata is not None:
            return metadata
    raise MCPProviderOAuthError(
        "Could not discover the authorization server for this MCP endpoint."
        + (f" {failure.message}" if failure else "")
    )


async def _named_issuer(
    parts: SplitResult, answer: ServerAnswer, allow_http: bool
) -> str | None:
    base, path = _base(parts), parts.path.rstrip("/")
    candidates = [answer.resource_metadata, f"{base}{_PRM}{path}", f"{base}{_PRM}"]
    for url in dict.fromkeys(filter(None, candidates)):
        try:
            response = await _send(
                "GET",
                url,
                what="The server",
                allow_http=allow_http,
                headers={"Accept": "application/json"},
            )
        except MCPProviderOAuthError:
            continue
        body = _json_object(response) if response.status_code == 200 else None
        servers = body.get("authorization_servers") if body else None
        if isinstance(servers, list) and servers and isinstance(servers[0], str):
            return servers[0]
    return None


def _metadata_urls(issuer: str) -> list[str]:
    parts = urlsplit(issuer)
    base, path = _base(parts), parts.path.rstrip("/")
    return list(
        dict.fromkeys(
            [
                f"{base}{_ASM}{path}",
                f"{base}{_OIDC}{path}",
                f"{base}{path}{_OIDC}",
                f"{base}{path}{_ASM}",
            ]
        )
    )


async def _metadata(
    url: str, issuer: str, *, follow: bool = True
) -> dict[str, Any] | None:
    """The description of ``issuer`` at ``url``; None when there is none.

    A document that names another issuer sends us there, once: that server's own
    description is used, and only if it names itself exactly. Nothing is merged.
    """
    response = await _send(
        "GET",
        url,
        what="The authorization server",
        headers={"Accept": "application/json"},
    )
    body = _json_object(response) if response.status_code == 200 else None
    if body is None:
        return None
    named = body.get("issuer")
    if not isinstance(named, str) or not named:
        raise MCPProviderOAuthError(
            "The authorization server's description belongs to another server."
        )
    if named.rstrip("/") != issuer.rstrip("/"):
        if not follow:
            raise MCPProviderOAuthError(
                "The authorization server's description belongs to another server."
            )
        named = checked_endpoint(named, "authorization server")
        if split_url(named) is None or urlsplit(named).query:
            raise MCPProviderOAuthError(
                "The authorization server's description belongs to another server."
            )
        body = await _metadata(_metadata_urls(named)[0], named, follow=False)
        if body is None:
            raise MCPProviderOAuthError(
                "The authorization server's description belongs to another server."
            )
    for key, what in (
        ("authorization_endpoint", "sign-in"),
        ("token_endpoint", "token"),
    ):
        body[key] = checked_endpoint(body.get(key), what)
    body["_as_base"] = body["issuer"]
    return body


# ── Registration and tokens ─────────────────────────────────────────────────


async def register_client(
    metadata: dict[str, Any], redirect_uri: str
) -> dict[str, str | None]:
    """Dynamic Client Registration (RFC 7591): ``{client_id, client_secret}``.

    Raises:
        MCPProviderOAuthError
    """
    unsupported = MCPProviderOAuthError(
        "This server does not support Dynamic Client Registration; "
        "use a fixed token instead."
    )
    if not metadata.get("registration_endpoint"):
        raise unsupported
    url = checked_endpoint(metadata["registration_endpoint"], "registration")
    response = await _send(
        "POST",
        url,
        what="Dynamic Client Registration",
        json={
            "client_name": "Cinna MCP Provider Connection",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "client_secret_post",
        },
        headers={"Accept": "application/json"},
    )
    if response.status_code not in (200, 201):
        raise unsupported
    body = _json_object(response) or {}
    client_id, secret = body.get("client_id"), body.get("client_secret")
    if not isinstance(client_id, str) or not client_id:
        raise MCPProviderOAuthError(
            "Dynamic Client Registration returned no client_id."
        )
    return {
        "client_id": client_id,
        "client_secret": secret if isinstance(secret, str) and secret else None,
    }


async def token_request(
    token_endpoint: str, form: dict[str, Any], *, allow_http: bool = False
) -> dict[str, Any]:
    """The answer of a token endpoint that accepted ``form``.

    Raises:
        MCPProviderOAuthError: ``oauth_error`` says why it refused, if it said so.
    """
    response = await _send(
        "POST",
        token_endpoint,
        what="The token endpoint",
        allow_http=allow_http,
        data=form,
        headers={"Accept": "application/json"},
    )
    body = _json_object(response)
    if response.status_code != 200:
        code = body.get("error") if body and response.status_code < 500 else None
        raise MCPProviderOAuthError(
            f"Token endpoint returned HTTP {response.status_code}",
            oauth_error=code
            if isinstance(code, str) and _ERROR_CODE_RE.fullmatch(code)
            else None,
        )
    if body is None:
        raise MCPProviderOAuthError("Token endpoint returned a non-JSON response")
    return body
