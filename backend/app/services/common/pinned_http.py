"""HTTP to servers a user or a plugin named, which must never be one of ours.

Checking a url's host before handing the url to httpx isn't enough: httpx looks
the name up again, and by then it may mean another address. Here the name is
looked up once, every address it has must be a public one, and the connection is
made to those very addresses. TLS still verifies the name.

https only, no redirects, no environment proxies. ``MCP_PROVIDER_ALLOW_PRIVATE_HOSTS``
lifts the address and the https rule (local development).
"""
import asyncio
import ipaddress
import socket
import ssl
from collections.abc import Iterable
from functools import lru_cache
from typing import Any

import httpcore
import httpx

from app.core.config import settings
from app.services.common.egress_guard import EgressBlockedError, _ip_is_private

# Test seam: an ``httpx.MockTransport`` set here answers every request that
# passes the url rules, in place of the network.
transport: httpx.AsyncBaseTransport | None = None

_RESOLVE_TIMEOUT_SECONDS = 10.0


class BlockedRequest(httpx.ConnectError, EgressBlockedError):
    """The request was not sent: its url may not be reached from here."""


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    # fec0::/10 (deprecated site-local) still counts as global to ``ipaddress``.
    if ip.version == 6 and ip.is_site_local:  # type: ignore[union-attr]
        return False
    return ip.is_global and not _ip_is_private(ip)


async def _resolve(host: str, port: int) -> list[str]:
    """Every address of ``host``, in the order to try them."""
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(entry[4][0]) for entry in found))


class PinnedBackend(httpcore.AsyncNetworkBackend):
    """Connects to the addresses it checked, not to a name."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout if timeout is not None else None
        try:
            async with asyncio.timeout(min(timeout or 60.0, _RESOLVE_TIMEOUT_SECONDS)):
                addresses = await _resolve(host, port)
        except TimeoutError:
            raise httpcore.ConnectTimeout("The host name lookup timed out") from None
        except (OSError, UnicodeError):
            raise httpcore.ConnectError("The host name could not be found") from None
        if not addresses:
            raise httpcore.ConnectError("The host name has no address")
        # One bad address spoils the name: it is not for us to pick the good one.
        if not settings.MCP_PROVIDER_ALLOW_PRIVATE_HOSTS and not all(
            _is_public(address) for address in addresses
        ):
            raise EgressBlockedError(
                "Refusing to connect: the target host is, or resolves to, a "
                "private / loopback / link-local address."
            )
        failure: Exception | None = None
        for address in addresses:
            left = deadline - loop.time() if deadline is not None else None
            if left is not None and left <= 0:
                raise httpcore.ConnectTimeout("Connecting timed out")
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=left,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                failure = exc
        assert failure is not None
        raise failure

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise EgressBlockedError("Refusing to connect to a local socket.")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


@lru_cache(maxsize=1)
def _ssl_context() -> ssl.SSLContext:
    return httpx.create_ssl_context()


class PinnedTransport(httpx.AsyncBaseTransport):
    def __init__(self, *, allow_http: bool = False) -> None:
        self._allow_http = allow_http
        self._http = httpx.AsyncHTTPTransport(verify=_ssl_context(), trust_env=False)
        # httpx takes no network backend, so its pool is replaced by one that has ours.
        if not isinstance(
            getattr(self._http, "_pool", None), httpcore.AsyncConnectionPool
        ):
            raise RuntimeError("This httpx keeps its connection pool elsewhere")
        self._http._pool = httpcore.AsyncConnectionPool(
            ssl_context=_ssl_context(),
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
            network_backend=PinnedBackend(),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        scheme = request.url.scheme
        if scheme != "https" and not (
            scheme == "http"
            and (self._allow_http or settings.MCP_PROVIDER_ALLOW_PRIVATE_HOSTS)
        ):
            raise BlockedRequest("Only https addresses are allowed.", request=request)
        try:
            return await (transport or self._http).handle_async_request(request)
        except EgressBlockedError as exc:
            raise BlockedRequest(str(exc), request=request) from None

    async def aclose(self) -> None:
        await self._http.aclose()


def client(
    *, timeout: httpx.Timeout | float, allow_http: bool = False
) -> httpx.AsyncClient:
    """A client for one job. Anything it can't reach raises ``httpx.HTTPError``;
    :class:`BlockedRequest` when it wasn't allowed to.

    ``allow_http`` is for an address the user typed as http themselves.
    """
    return httpx.AsyncClient(
        transport=PinnedTransport(allow_http=allow_http),
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
    )
