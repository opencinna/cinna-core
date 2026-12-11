"""The HTTP client for servers a plugin or a user named (``pinned_http``).

No network: the name lookup and the connection underneath are fakes. What they
record is where a connection *would* have gone.
"""
import asyncio
import ssl
from collections.abc import Callable

import httpcore
import httpx
import pytest

from app.core.config import settings
from app.services.common import pinned_http
from app.services.common.egress_guard import EgressBlockedError

PUBLIC, PUBLIC_2, PUBLIC_6 = "93.184.216.34", "1.1.1.1", "2606:4700::1111"


class FakeStream(httpcore.AsyncMockStream):
    def __init__(self, backend: "FakeBackend", answer: list[bytes]) -> None:
        super().__init__(answer)
        self._backend = backend

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> "FakeStream":
        self._backend.tls.append((ssl_context, server_hostname))
        return self


class FakeBackend(httpcore.AsyncNetworkBackend):
    """The network: every address answers ``answer``, but those ``down``."""

    def __init__(self) -> None:
        self.connected: list[tuple[str, int]] = []
        self.tls: list[tuple[ssl.SSLContext, str | None]] = []
        self.down: set[str] = set()
        self.answer = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"

    async def connect_tcp(self, host, port, **kwargs):  # type: ignore[no-untyped-def]
        self.connected.append((host, port))
        if host in self.down:
            raise httpcore.ConnectError("refused")
        return FakeStream(self, [self.answer])

    async def sleep(self, seconds: float) -> None:
        pass


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> FakeBackend:
    backend = FakeBackend()
    monkeypatch.setattr(settings, "MCP_PROVIDER_ALLOW_PRIVATE_HOSTS", False)
    monkeypatch.setattr(pinned_http, "transport", None)
    monkeypatch.setattr(httpcore, "AnyIOBackend", lambda: backend)
    return backend


@pytest.fixture
def names(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[str]]:
    """Sets what each lookup answers, in turn (the last one for good)."""
    asked: list[str] = []

    def _set(*answers: list[str]) -> list[str]:
        left = list(answers)

        async def resolve(host: str, port: int) -> list[str]:
            asked.append(host)
            return left.pop(0) if len(left) > 1 else left[0]

        monkeypatch.setattr(pinned_http, "_resolve", resolve)
        return asked

    return _set


def _get(url: str, *, times: int = 1, **kwargs: bool) -> httpx.Response:
    async def run() -> httpx.Response:
        async with pinned_http.client(timeout=5, **kwargs) as client:
            for _ in range(times):
                response = await client.get(url, headers={"Connection": "close"})
            return response

    return asyncio.run(run())


def test_connects_to_the_address_it_checked_and_verifies_the_name(
    network: FakeBackend, names: Callable[..., list[str]]
) -> None:
    """The rebinding case: a second lookup would say 127.0.0.1; there is none."""
    asked = names([PUBLIC], ["127.0.0.1"])
    assert _get("https://mcp.example.com/mcp").status_code == 200
    assert asked == ["mcp.example.com"]
    assert network.connected == [(PUBLIC, 443)]
    [(context, server_hostname)] = network.tls
    assert server_hostname == "mcp.example.com"
    assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname


def test_a_name_that_changes_is_refused_on_its_next_connection(
    network: FakeBackend, names: Callable[..., list[str]]
) -> None:
    names([PUBLIC], ["10.0.0.5"])
    with pytest.raises(EgressBlockedError):
        _get("https://mcp.example.com/mcp", times=2)
    assert network.connected == [(PUBLIC, 443)]


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["10.1.2.3"],
        ["192.168.1.1"],
        ["169.254.169.254"],
        ["100.64.0.1"],  # shared address space
        ["0.0.0.0"],
        ["224.0.0.1"],
        ["::1"],
        ["fd00::1"],
        ["fe80::1%eth0"],
        ["fec0::1"],  # site-local: "global" to ipaddress
        ["::ffff:127.0.0.1"],
        [PUBLIC, "10.0.0.5"],  # one bad address spoils the name
    ],
)
def test_private_addresses_are_never_connected_to(
    network: FakeBackend, names: Callable[..., list[str]], addresses: list[str]
) -> None:
    names(addresses)
    with pytest.raises(httpx.ConnectError) as caught:
        _get("https://mcp.example.com/mcp")
    # Callers that catch either see it.
    assert isinstance(caught.value, EgressBlockedError)
    assert network.connected == []


@pytest.mark.parametrize("host", ["127.0.0.1", "[::1]", "2130706433", "localhost"])
def test_addresses_in_the_url_itself_are_checked_too(
    network: FakeBackend, host: str
) -> None:
    """With the real lookup, which needs no network for these."""
    with pytest.raises(httpx.ConnectError):
        _get(f"https://{host}/mcp")
    assert network.connected == []


def test_https_only(
    network: FakeBackend,
    names: Callable[..., list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names([PUBLIC])
    with pytest.raises(pinned_http.BlockedRequest):
        _get("http://mcp.example.com/mcp")
    assert network.connected == []
    # An address the user typed as http: the address rule still holds.
    assert _get("http://mcp.example.com/mcp", allow_http=True).status_code == 200
    names(["127.0.0.1"])
    with pytest.raises(pinned_http.BlockedRequest):
        _get("http://mcp.example.com/mcp", allow_http=True)

    # Local development.
    monkeypatch.setattr(settings, "MCP_PROVIDER_ALLOW_PRIVATE_HOSTS", True)
    network.connected.clear()
    assert _get("http://localhost:8000/mcp").status_code == 200
    assert network.connected == [("127.0.0.1", 8000)]


def test_no_redirect_is_followed(
    network: FakeBackend, names: Callable[..., list[str]]
) -> None:
    names([PUBLIC])
    network.answer = (
        b"HTTP/1.1 302 Found\r\nLocation: https://other.example.com/\r\n"
        b"Content-Length: 0\r\n\r\n"
    )
    assert _get("https://mcp.example.com/mcp").status_code == 302
    assert len(network.connected) == 1


def test_environment_proxies_are_ignored(
    network: FakeBackend,
    names: Callable[..., list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names([PUBLIC])
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:3128")
    _get("https://mcp.example.com/mcp")
    assert network.connected == [(PUBLIC, 443)]


def test_the_next_address_is_tried_when_one_is_down(
    network: FakeBackend, names: Callable[..., list[str]]
) -> None:
    names([PUBLIC_6, PUBLIC_2])
    network.down = {PUBLIC_6}
    assert _get("https://mcp.example.com/mcp").status_code == 200
    assert network.connected == [(PUBLIC_6, 443), (PUBLIC_2, 443)]
    network.down = {PUBLIC_6, PUBLIC_2}
    with pytest.raises(httpx.ConnectError):
        _get("https://mcp.example.com/mcp")


def test_lookup_failures_are_connection_errors(
    network: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(host: str, port: int) -> list[str]:
        raise OSError("no such host")

    async def hangs(host: str, port: int) -> list[str]:
        await asyncio.sleep(60)
        return [PUBLIC]

    monkeypatch.setattr(pinned_http, "_resolve", fails)
    with pytest.raises(httpx.ConnectError):
        _get("https://mcp.example.com/mcp")
    monkeypatch.setattr(pinned_http, "_resolve", hangs)
    monkeypatch.setattr(pinned_http, "_RESOLVE_TIMEOUT_SECONDS", 0.05)
    with pytest.raises(httpx.ConnectTimeout):
        _get("https://mcp.example.com/mcp")
