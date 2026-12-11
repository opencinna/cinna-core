"""MCP servers and their authorization servers, faked at ``pinned_http``'s transport.

``fake_mcp(monkeypatch)`` switches plugin MCP on and answers every request of
``mcp_oauth_http``; a request to anything not set up here gets a 404 and is
listed in ``unexpected``.
"""
import base64
import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core import db as core_db
from app.core.config import settings
from app.services.common import pinned_http
from app.services.mcp_providers import mcp_provider_oauth_service

#: Every secret the fake hands out starts with this; none may show up anywhere.
SECRET = "s3cr3t"

Handler = Callable[[httpx.Request], httpx.Response]


class FakeMcp:
    """Servers by url. ``routes`` overrides anything: ``{"POST url": handler}``."""

    def __init__(self) -> None:
        self.routes: dict[str, Handler] = {}
        self.calls: list[str] = []
        self.token_forms: list[dict[str, str]] = []
        self.registrations: list[dict[str, Any]] = []
        self.unexpected: list[str] = []
        # What the token endpoints answer instead of a token.
        self.token_error: httpx.Response | Exception | None = None
        self.rotate = True
        # Whether a sign-in (not a refresh) comes with a refresh token.
        self.code_refresh = True
        self.expires_in: int | None = 3600
        self._codes: dict[str, str] = {}
        self._issued = 0
        # Database sessions open, as ``watch_sessions`` counts them.
        self.open_sessions = 0
        self.sessions_during_calls: set[int] = set()

    # ── Setting up ──────────────────────────────────────────────────────────

    def respond(self, method: str, url: str, status: int, **kwargs: Any) -> None:
        self.routes[f"{method} {url}"] = lambda _: httpx.Response(status, **kwargs)

    def oauth_server(
        self,
        url: str,
        *,
        issuer: str,
        hint: str | None = None,
        prm: str | None = None,
        metadata_url: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """An MCP server at ``url`` whose sign-in is at ``issuer``.

        ``hint`` is the 401's ``resource_metadata``; ``prm`` where the protected
        resource metadata is (default: the path-suffixed place). ``metadata``
        overrides keys of the authorization server's description; None drops one.
        """
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        headers = {"WWW-Authenticate": f'Bearer resource_metadata="{hint}"'} if hint else {}
        self.respond("POST", url, 401, headers=headers, text=f"{SECRET}-body")
        prm = prm or f"{origin}/.well-known/oauth-protected-resource{parts.path}"
        self.respond("GET", prm, 200, json={"resource": url, "authorization_servers": [issuer]})
        at = urlsplit(issuer)
        base = f"{at.scheme}://{at.netloc}"
        described: dict[str, Any] = {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/authorize",
            "token_endpoint": f"{issuer}/token",
            "registration_endpoint": f"{issuer}/register",
            **(metadata or {}),
        }
        self.respond(
            "GET",
            metadata_url or f"{base}/.well-known/oauth-authorization-server{at.path}",
            200,
            json={k: v for k, v in described.items() if v is not None},
        )
        self.routes[f"POST {issuer}/register"] = self._register
        self.routes[f"POST {issuer}/token"] = self._token

    # ── Answering ───────────────────────────────────────────────────────────

    async def handle(self, request: httpx.Request) -> httpx.Response:
        key = f"{request.method} {request.url}"
        self.calls.append(key)
        self.sessions_during_calls.add(self.open_sessions)
        await request.aread()
        handler = self.routes.get(key)
        if handler is None:
            if "/.well-known/" not in key:
                self.unexpected.append(key)
            return httpx.Response(404, stream=httpx.ByteStream(b""))
        answer = handler(request)
        if answer.is_stream_consumed or answer.is_closed:
            # As off the wire: the body of a ready-made answer reads only once.
            return httpx.Response(
                answer.status_code,
                headers=answer.headers,
                stream=httpx.ByteStream(answer.content),
            )
        return answer

    def _register(self, request: httpx.Request) -> httpx.Response:
        self.registrations.append(json.loads(request.content))
        n = len(self.registrations)
        return httpx.Response(
            201, json={"client_id": f"client-{n}", "client_secret": f"{SECRET}-client-{n}"}
        )

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.token_forms.append(form)
        if isinstance(self.token_error, Exception):
            raise self.token_error
        if self.token_error is not None:
            return self.token_error
        if form["grant_type"] == "authorization_code":
            challenge = self._codes.get(form["code"])
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            if challenge != base64.urlsafe_b64encode(digest).decode().rstrip("="):
                return httpx.Response(400, json={"error": "invalid_grant"})
        self._issued += 1
        body: dict[str, Any] = {"access_token": f"{SECRET}-at-{self._issued}"}
        if self.rotate or (
            form["grant_type"] == "authorization_code" and self.code_refresh
        ):
            body["refresh_token"] = f"{SECRET}-rt-{self._issued}"
        if self.expires_in is not None:
            body["expires_in"] = self.expires_in
        return httpx.Response(200, json=body)

    def consent(self, authorize_url: str) -> dict[str, str]:
        """What the browser brings back after the user agreed: ``code``, ``state``."""
        query = {k: v[0] for k, v in parse_qs(urlsplit(authorize_url).query).items()}
        code = f"{SECRET}-code-{len(self._codes)}"
        self._codes[code] = query["code_challenge"]
        return {"code": code, "state": query["state"]}

    def count(self, part: str) -> int:
        return sum(part in call for call in self.calls)

    def watch_sessions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Count the sessions opened with ``create_session`` that are open."""
        create = core_db.create_session

        @contextmanager
        def counted() -> Iterator[Any]:
            with create() as session:
                self.open_sessions += 1
                try:
                    yield session
                finally:
                    self.open_sessions -= 1

        monkeypatch.setattr(core_db, "create_session", counted)


@contextmanager
def fake_mcp(monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True) -> Iterator[FakeMcp]:
    fake = FakeMcp()
    monkeypatch.setattr(settings, "PLUGIN_MCP_ENABLED", enabled)
    monkeypatch.setattr(settings, "MCP_PROVIDER_ALLOW_PRIVATE_HOSTS", False)
    monkeypatch.setattr(pinned_http, "transport", httpx.MockTransport(fake.handle))
    mcp_provider_oauth_service._oauth_states.clear()
    yield fake
    mcp_provider_oauth_service._oauth_states.clear()


def finish_sign_in(
    client: TestClient, headers: dict[str, str] | None, answer: dict[str, str]
) -> httpx.Response:
    """POST what the browser brought back."""
    return client.post(
        f"{settings.API_V1_STR}/mcp-providers/oauth/callback", headers=headers, json=answer
    )
