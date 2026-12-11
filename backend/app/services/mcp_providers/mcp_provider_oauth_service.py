"""
MCP Provider OAuth/DCR service (RD-3).

Backend-side OAuth 2.1 client for ``mcp_provider`` credentials with
``auth_mode="oauth_dcr"``. The backend performs Dynamic Client Registration
(RFC 7591), the authorization-code exchange (PKCE S256, RFC 7636), and token
refresh on the user's behalf. ``client_secret`` and ``refresh_token`` never
leave the backend — only the short-lived access token is injected into the
container manifest (mirrors how Google ``oauth_credentials`` keep the refresh
token / client secret backend-only).

Discovery chain (RFC 9728 → RFC 8414), the same contract our own AS publishes
(see ``docs/application/mcp_integration/agent_mcp_architecture.md``):

    GET {endpoint}/.well-known/oauth-protected-resource   → authorization_servers[]
    GET {as}/.well-known/oauth-authorization-server       → {authorize, token, register}

The HTTP calls are in ``mcp_oauth_http``; no database connection is held during
one (except a refresh under ``OAuthRefreshService.locked``).
"""
import asyncio
import base64
import hashlib
import json
import logging
import math
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlmodel import Session, select

from app.core import security
from app.core.config import settings
from app.models import Credential, PluginMcpConnection
from app.models.credentials.credential import CredentialType
from app.services.common import pinned_http
from app.services.credentials.oauth_provider import request_capped
from app.services.mcp_providers import mcp_oauth_http
from app.services.mcp_providers.egress_guard import (
    EgressBlockedError,
    validate_external_endpoint_url,
)
from app.services.mcp_providers.mcp_oauth_http import MCPProviderOAuthError

logger = logging.getLogger(__name__)

# In-memory CSRF + PKCE state store, keyed by random nonce, 10-minute TTL.
# Mirrors the Google OAuth ``_oauth_states`` pattern (single-process; a
# multi-worker deployment would move this to Redis, same caveat as Google OAuth).
_oauth_states: dict[str, dict[str, Any]] = {}
_STATE_TTL_SECONDS = 600

# Network timeout for backend-initiated MCP OAuth calls.
_HTTP_TIMEOUT = 15.0


# What an HTTP header can carry.
_TOKEN_RE = re.compile(r"[\x21-\x7e]{1,16384}")
_PRINTABLE_RE = re.compile(r"[\x20-\x7e]{1,16384}")
_MAX_LIFETIME_SECONDS = 10 * 365 * 24 * 3600


@dataclass(frozen=True)
class OAuthStart:
    """An authorization server found, and our client there: ready to sign in."""

    endpoint_url: str
    client_id: str
    client_secret: str | None = field(repr=False)
    metadata: dict[str, Any] = field(repr=False)


async def _answer(
    client: httpx.AsyncClient, url: str, body: dict, headers: dict[str, str]
) -> httpx.Response:
    return await request_capped(
        client,
        "POST",
        url,
        max_bytes=mcp_oauth_http.MAX_ANSWER_BYTES,
        json=body,
        headers=headers,
    )


class MCPProviderOAuthService:
    """Backend OAuth 2.1 / DCR client for ``oauth_dcr`` mcp_provider credentials."""

    # ------------------------------------------------------------------ #
    # State store                                                          #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _prune_states() -> None:
        now = time.time()
        for k in [k for k, v in _oauth_states.items() if v["expires"] < now]:
            _oauth_states.pop(k, None)

    @staticmethod
    def _put_state(
        credential_id: uuid.UUID,
        user_id: uuid.UUID,
        code_verifier: str,
        issuer: str | None = None,
        registration: dict[str, Any] | None = None,
    ) -> str:
        MCPProviderOAuthService._prune_states()
        state = secrets.token_urlsafe(32)
        _oauth_states[state] = {
            "credential_id": str(credential_id),
            "user_id": str(user_id),
            "code_verifier": code_verifier,
            "issuer": issuer,
            "registration": registration,
            "expires": time.time() + _STATE_TTL_SECONDS,
        }
        return state

    @staticmethod
    def _take_state(state: str, user_id: uuid.UUID) -> dict[str, Any]:
        """Consume ``state`` for the user who started the sign-in.

        Anyone else is refused and the state is kept: the authorize URL shows
        it to other people, who must not be able to cancel the owner's sign-in.
        """
        MCPProviderOAuthService._prune_states()
        data = _oauth_states.get(state)
        if data is None:
            raise MCPProviderOAuthError(
                "Invalid or expired state parameter", status_code=400
            )
        if data["user_id"] != str(user_id):
            logger.warning(
                "MCP provider OAuth callback rejected: "
                "the signed-in user did not start this sign-in"
            )
            # Generic on purpose: never say whose link it is.
            raise MCPProviderOAuthError(
                "This sign-in was started from a different Cinna account than "
                "the one signed in here. Nothing was connected; start the "
                "sign-in again from your own account.",
                status_code=403,
            )
        _oauth_states.pop(state, None)
        return data

    # ------------------------------------------------------------------ #
    # PKCE                                                                  #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _generate_pkce() -> tuple[str, str]:
        """Return (code_verifier, code_challenge) using S256."""
        verifier = secrets.token_urlsafe(64)[:128]
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        return verifier, challenge

    # ------------------------------------------------------------------ #
    # Discovery (RFC 9728 → RFC 8414)                                       #
    # ------------------------------------------------------------------ #

    @staticmethod
    async def discover_authorization_server(endpoint_url: str) -> dict:
        """The authorization server of an MCP endpoint: ``mcp_oauth_http.discover``."""
        return await mcp_oauth_http.discover(endpoint_url)

    # ------------------------------------------------------------------ #
    # DCR (RFC 7591)                                                        #
    # ------------------------------------------------------------------ #

    @staticmethod
    async def register_client(
        as_metadata: dict, redirect_uri: str, resource: str
    ) -> dict:
        """Dynamic Client Registration: ``mcp_oauth_http.register_client``."""
        return await mcp_oauth_http.register_client(as_metadata, redirect_uri)

    # ------------------------------------------------------------------ #
    # Authorization                                                        #
    # ------------------------------------------------------------------ #

    @staticmethod
    async def begin_authorization(
        session: Session,
        credential: Credential,
        user_id: uuid.UUID,
    ) -> str:
        """
        Begin the DCR + authorization flow for an ``oauth_dcr`` credential.

        Discovers the AS and registers a client there when the credential's own
        registration is not with that server (a re-authorize reuses it, so
        registrations don't pile up). Nothing is written to the credential: the
        registration, endpoints and PKCE verifier are kept with the pending
        state, and the callback records them. Returns the authorization URL the
        frontend opens.

        A plugin's sign-in credential is refused (409): the plugin's own route
        starts that sign-in, with its checks.
        """
        credential_id = credential.id
        if session.exec(
            select(PluginMcpConnection.id).where(
                PluginMcpConnection.credential_id == credential_id
            )
        ).first():
            raise MCPProviderOAuthError(
                "Sign in again from the plugin's setup on the agent.",
                status_code=409,
            )
        data = MCPProviderOAuthService._decrypt(credential)
        endpoint_url = data.get("endpoint_url")
        if not endpoint_url:
            raise MCPProviderOAuthError(
                "Credential has no endpoint URL", status_code=400
            )
        # No connection is held while the servers are asked.
        session.commit()
        start = await MCPProviderOAuthService.start(endpoint_url, data)
        credential, data = MCPProviderOAuthService._reload(
            session, credential_id, endpoint_url
        )
        # Nothing of this start is written to the credential: a sign-in that
        # is made here must not replace the one that works. The callback does.
        session.commit()
        return MCPProviderOAuthService.authorize_url(data, start, credential_id, user_id)

    @staticmethod
    async def start(
        endpoint_url: str, data: dict, *, one_site: bool = False
    ) -> OAuthStart:
        """Find the authorization server and register there. No database.

        ``data`` is the credential's, whose registration is used again when it
        is with the same server (same issuer and token endpoint). ``one_site``:
        its endpoints must be of one site (:func:`mcp_oauth_http.require_one_site`).

        Raises:
            MCPProviderOAuthError
        """
        metadata = await MCPProviderOAuthService.discover_authorization_server(
            endpoint_url
        )
        if one_site:
            mcp_oauth_http.require_one_site(metadata)
        client_id = data.get("oauth_client_id")
        client_secret = data.get("oauth_client_secret")
        # A client secret goes only to the server that gave it.
        if (
            not client_id
            or data.get("oauth_token_endpoint") != metadata["token_endpoint"]
            or data.get("oauth_authorization_server") != metadata.get("_as_base")
        ):
            registration = await MCPProviderOAuthService.register_client(
                metadata,
                settings.MCP_PROVIDER_OAUTH_REDIRECT_URI,
                data.get("oauth_resource") or endpoint_url,
            )
            client_id = registration["client_id"]
            client_secret = registration.get("client_secret")
        # All of it goes into the authorize URL, and a stranger chose it.
        for value in (
            client_id,
            data.get("oauth_scope"),
            data.get("oauth_resource") or endpoint_url,
            metadata.get("authorization_endpoint"),
        ):
            if value and not (
                isinstance(value, str) and _PRINTABLE_RE.fullmatch(value)
            ):
                raise MCPProviderOAuthError(
                    "The server's sign-in details are not valid."
                )
        return OAuthStart(endpoint_url, client_id, client_secret, metadata)

    @staticmethod
    def authorize_url(
        data: dict, start: OAuthStart, credential_id: uuid.UUID, user_id: uuid.UUID
    ) -> str:
        """The URL for the browser of ``user_id``, who alone can finish there."""
        verifier, challenge = MCPProviderOAuthService._generate_pkce()
        resource = data.get("oauth_resource") or start.endpoint_url
        # What the callback records, and spends the code on: this start's own.
        registration = {
            "client_id": start.client_id,
            "client_secret": start.client_secret,
            "authorization_server": start.metadata.get("_as_base"),
            "authorization_endpoint": start.metadata["authorization_endpoint"],
            "token_endpoint": start.metadata["token_endpoint"],
            "resource": resource,
        }
        state = MCPProviderOAuthService._put_state(
            credential_id,
            user_id,
            verifier,
            start.metadata.get("issuer"),
            registration,
        )
        params = {
            "client_id": start.client_id,
            "redirect_uri": settings.MCP_PROVIDER_OAUTH_REDIRECT_URI,
            "response_type": "code",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            # RFC 8707 resource indicator — binds the token to this MCP endpoint.
            "resource": resource,
        }
        scope = data.get("oauth_scope")
        if scope:
            params["scope"] = scope
        endpoint = start.metadata["authorization_endpoint"]
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{urlencode(params)}"

    @staticmethod
    def _reload(
        session: Session, credential_id: uuid.UUID, endpoint_url: str | None
    ) -> tuple[Credential, dict]:
        """The credential as it is now, locked, after a call without a connection."""
        credential = session.get(
            Credential, credential_id, with_for_update=True, populate_existing=True
        )
        if credential is None:
            raise MCPProviderOAuthError("Credential not found", status_code=404)
        data = MCPProviderOAuthService._decrypt(credential)
        if data.get("endpoint_url") != endpoint_url:
            session.rollback()
            raise MCPProviderOAuthError(
                "The server's address was changed meanwhile. Start the sign-in again.",
                status_code=409,
            )
        return credential, data

    @staticmethod
    async def handle_callback(
        session: Session,
        code: str,
        state: str,
        user_id: uuid.UUID,
        iss: str | None = None,
    ) -> Credential:
        """
        Authorization-code callback: validate state (``user_id`` must be the
        user who started the sign-in, else 403 before any exchange; ``iss``,
        when the authorization server added one, must be the server asked),
        exchange the code (PKCE) for tokens, store ``token`` / ``oauth_refresh_token`` /
        ``oauth_token_expires_at`` encrypted, and return the updated credential.
        The caller fires the credential-updated sync.
        """
        state_data = MCPProviderOAuthService._take_state(state, user_id)
        credential_id = uuid.UUID(state_data["credential_id"])
        code_verifier = state_data["code_verifier"]
        # A server found without an issuer can't be the one that claims to be one.
        if iss is not None and iss != state_data.get("issuer"):
            raise MCPProviderOAuthError(
                "The sign-in was answered by another server. Start it again.",
                status_code=400,
            )

        credential = session.get(Credential, credential_id)
        if credential is None or credential.type != CredentialType.MCP_PROVIDER:
            raise MCPProviderOAuthError("Credential not found", status_code=404)

        data = MCPProviderOAuthService._decrypt(credential)
        registration = state_data.get("registration") or {}
        token_endpoint = registration.get("token_endpoint")
        client_id = registration.get("client_id")
        if not token_endpoint or not client_id:
            raise MCPProviderOAuthError(
                "Authorization was not started for this credential.",
                status_code=400,
            )

        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.MCP_PROVIDER_OAUTH_REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": code_verifier,
            "resource": registration.get("resource") or data.get("endpoint_url"),
        }
        client_secret = registration.get("client_secret")
        if client_secret:
            form["client_secret"] = client_secret

        endpoint_url = data.get("endpoint_url")
        # No connection is held while the server is asked.
        session.commit()
        try:
            token_data = await MCPProviderOAuthService._token_request(
                token_endpoint, form
            )
        except MCPProviderOAuthError as exc:
            if exc.oauth_error == "invalid_client":
                MCPProviderOAuthService._forget_registration(
                    session, credential_id, endpoint_url, client_id
                )
            raise
        credential, data = MCPProviderOAuthService._reload(
            session, credential_id, endpoint_url
        )
        # The old sign-in is replaced, not added to: nothing of it may stay.
        for key in (
            "oauth_refresh_token",
            "oauth_token_expires_at",
            "oauth_scope",
            "last_error",
        ):
            data.pop(key, None)
        MCPProviderOAuthService._apply_token_response(data, token_data)
        data.update(
            oauth_client_id=client_id,
            oauth_client_secret=registration.get("client_secret"),
            oauth_authorization_server=registration.get("authorization_server"),
            oauth_authorization_endpoint=registration.get("authorization_endpoint"),
            oauth_token_endpoint=token_endpoint,
            oauth_resource=registration.get("resource") or endpoint_url,
        )
        MCPProviderOAuthService._store(session, credential, data)
        return credential

    # ------------------------------------------------------------------ #
    # Refresh (pre-stream hook + manual)                                    #
    # ------------------------------------------------------------------ #

    @staticmethod
    async def refresh_access_token(
        session: Session, credential: Credential
    ) -> Credential:
        """
        Refresh the access token via the ``refresh_token`` grant.

        Graceful on failure (mirrors Google refresh): records ``last_error`` on
        the credential (→ status ``error``) and re-raises so the pre-stream hook
        can log and continue with the stale token. ``ValueError`` is raised when
        no refresh token is available (re-authorize required).
        """
        data = MCPProviderOAuthService._decrypt(credential)
        refresh_token = data.get("oauth_refresh_token")
        token_endpoint = data.get("oauth_token_endpoint")
        client_id = data.get("oauth_client_id")
        if not refresh_token:
            raise ValueError("Credential has no refresh token")
        if not token_endpoint or not client_id:
            raise ValueError("Credential has no token endpoint / client id")

        form = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "resource": data.get("oauth_resource") or data.get("endpoint_url"),
        }
        client_secret = data.get("oauth_client_secret")
        if client_secret:
            form["client_secret"] = client_secret

        spent = (refresh_token, data.get("token"))
        failure: MCPProviderOAuthError | None = None
        token_data: dict = {}
        try:
            token_data = await MCPProviderOAuthService._token_request(
                token_endpoint, form
            )
        except MCPProviderOAuthError as e:
            failure = e

        # Read again under the lock: a sign-in may have ended while we waited
        # for the server, and what it stored is newer than what we spent.
        credential_id = credential.id
        credential = session.get(
            Credential, credential_id, with_for_update=True, populate_existing=True
        )
        if credential is None:
            raise MCPProviderOAuthError("Credential not found", status_code=404)
        data = MCPProviderOAuthService._decrypt(credential)
        if (data.get("oauth_refresh_token"), data.get("token")) != spent:
            session.commit()  # Keep what is stored.
            if failure is not None:
                raise failure
            return credential
        if failure is not None:
            data["last_error"] = f"Token refresh failed: {failure.message}"
            if failure.oauth_error == "invalid_client":
                data.pop("oauth_client_id", None)
                data.pop("oauth_client_secret", None)
            MCPProviderOAuthService._store(session, credential, data)
            raise failure

        MCPProviderOAuthService._apply_token_response(data, token_data)
        data.pop("last_error", None)
        MCPProviderOAuthService._store(session, credential, data)
        return credential

    @staticmethod
    def _forget_registration(
        session: Session,
        credential_id: uuid.UUID,
        endpoint_url: str | None,
        client_id: str,
    ) -> None:
        """The server no longer knows ``client_id``: register again next time."""
        try:
            credential, data = MCPProviderOAuthService._reload(
                session, credential_id, endpoint_url
            )
        except MCPProviderOAuthError:
            return
        if data.get("oauth_client_id") == client_id:
            data.pop("oauth_client_id", None)
            data.pop("oauth_client_secret", None)
            MCPProviderOAuthService._store(session, credential, data)
        else:
            session.commit()

    # ------------------------------------------------------------------ #
    # Connectivity probe                                                   #
    # ------------------------------------------------------------------ #

    @staticmethod
    async def probe(session: Session, credential: Credential) -> dict:
        """
        Best-effort connectivity probe: open an MCP ``initialize`` +
        ``tools/list`` against the endpoint with the current token. Returns
        ``{"ok": bool, "tools": [...], "error": str|None}``. Goes through the
        egress guard (RD-6).
        """
        data = MCPProviderOAuthService._decrypt(credential)
        endpoint_url = data.get("endpoint_url")
        if not endpoint_url:
            return {"ok": False, "tools": [], "error": "No endpoint URL"}

        try:
            endpoint_url = validate_external_endpoint_url(endpoint_url)
        except EgressBlockedError as e:
            return {"ok": False, "tools": [], "error": str(e)}

        headers = dict(mcp_oauth_http.MCP_HEADERS)
        token = data.get("token")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        list_body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}

        # No connection is held while the server is asked.
        session.commit()
        try:
            async with asyncio.timeout(2 * _HTTP_TIMEOUT), pinned_http.client(
                timeout=_HTTP_TIMEOUT, allow_http=endpoint_url.startswith("http://")
            ) as client:
                init_resp = await _answer(
                    client, endpoint_url, mcp_oauth_http.INITIALIZE, headers
                )
                if init_resp.status_code in (401, 403):
                    return {
                        "ok": False,
                        "tools": [],
                        "error": f"Authentication failed (HTTP {init_resp.status_code}).",
                    }
                if init_resp.status_code >= 400:
                    return {
                        "ok": False,
                        "tools": [],
                        "error": f"initialize returned HTTP {init_resp.status_code}.",
                    }
                # Carry the MCP session id if the server issued one.
                mcp_session = init_resp.headers.get("mcp-session-id")
                if mcp_session:
                    headers["mcp-session-id"] = mcp_session

                list_resp = await _answer(client, endpoint_url, list_body, headers)
        except EgressBlockedError as e:
            return {"ok": False, "tools": [], "error": str(e)}
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError) as e:
            # Only a failure to connect says nothing the server sent.
            detail = str(e).strip() if isinstance(e, httpx.ConnectError) else ""
            return {
                "ok": False,
                "tools": [],
                "error": f"Connection failed: {detail or type(e).__name__}",
            }

        tools: list[str] = []
        parsed = MCPProviderOAuthService._parse_jsonrpc(list_resp)
        if parsed is not None:
            result = parsed.get("result") or {}
            for t in result.get("tools", []) or []:
                name = t.get("name") if isinstance(t, dict) else None
                if name:
                    tools.append(str(name))
        return {"ok": True, "tools": tools, "error": None}

    # ------------------------------------------------------------------ #
    # Internal helpers                                                     #
    # ------------------------------------------------------------------ #

    @staticmethod
    async def _token_request(token_endpoint: str, form: dict) -> dict:
        # New sign-ins get an https endpoint; one stored before that rule stays.
        return await mcp_oauth_http.token_request(
            token_endpoint, form, allow_http=token_endpoint.startswith("http://")
        )

    @staticmethod
    def _apply_token_response(data: dict, token_data: dict) -> None:
        access_token = token_data.get("access_token")
        if not isinstance(access_token, str) or not _TOKEN_RE.fullmatch(access_token):
            raise MCPProviderOAuthError(
                "No access token in the token response", status_code=400
            )
        data["token"] = access_token
        # Without a new expiry the old one would say the new token has expired.
        data.pop("oauth_token_expires_at", None)
        expires_in = token_data.get("expires_in")
        if isinstance(expires_in, (int, float)):
            # Clamped first: ``isfinite`` overflows on a huge integer.
            lifetime = min(max(expires_in, 0), _MAX_LIFETIME_SECONDS)
            if math.isfinite(lifetime):
                data["oauth_token_expires_at"] = int(time.time() + lifetime)
        # Refresh token rotation: keep the old one if none returned.
        new_refresh = token_data.get("refresh_token")
        if isinstance(new_refresh, str) and new_refresh:
            data["oauth_refresh_token"] = new_refresh
        scope = token_data.get("scope")
        if isinstance(scope, str) and scope:
            data["oauth_scope"] = scope

    @staticmethod
    def _decrypt(credential: Credential) -> dict:
        if not credential.encrypted_data:
            return {}
        return json.loads(security.decrypt_field(credential.encrypted_data))

    @staticmethod
    def _store(session: Session, credential: Credential, data: dict) -> None:
        credential.encrypted_data = security.encrypt_field(json.dumps(data))
        session.add(credential)
        session.commit()
        session.refresh(credential)

    @staticmethod
    def _parse_jsonrpc(resp: httpx.Response) -> dict | None:
        """Parse a JSON-RPC response that may be plain JSON or SSE-framed."""
        ctype = resp.headers.get("content-type", "")
        if "text/event-stream" in ctype:
            for line in resp.text.splitlines():
                line = line.strip()
                if line.startswith("data:"):
                    payload = line[len("data:"):].strip()
                    try:
                        return json.loads(payload)
                    except (ValueError, RecursionError):
                        continue
            return None
        try:
            return resp.json()
        except (ValueError, RecursionError):
            return None
