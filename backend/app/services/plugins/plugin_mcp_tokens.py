"""The token for a plugin's MCP server: refreshed, never handed out expired.

The credential a plugin sign-in made (``plugin_mcp_connection.credential_id``)
holds the tokens. A server may rotate the refresh token, so two refreshes at once
would cost the user the sign-in: as with GitHub, a refresh is claimed in the
database first, runs without a connection, and is stored before anybody gets the
new token.
"""
import asyncio
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography.fernet import InvalidToken
from pydantic import SecretStr
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, select

from app.core import db as core_db
from app.core import security
from app.models.credentials.credential import Credential
from app.models.plugins.plugin_mcp_connection import PluginMcpConnection
from app.services.mcp_providers import mcp_oauth_http
from app.services.mcp_providers.mcp_oauth_http import MCPProviderOAuthError
from app.services.mcp_providers.mcp_provider_oauth_service import (
    MCPProviderOAuthService,
)

logger = logging.getLogger(__name__)

# A token with less left than this is refreshed first.
MIN_VALIDITY_SECONDS = 60
# Longer than one call may take, so a holder's call never outlives its claim.
CLAIM_SECONDS = 30
LOSER_WAIT_SECONDS = 25.0
LOSER_POLL_SECONDS = 0.25
# The server's answers that mean the sign-in is over. Anything else is transient.
_DEAD_SIGN_IN = frozenset({"invalid_grant", "invalid_client", "unauthorized_client"})

SIGN_IN_AGAIN = "The sign-in is over. Sign in again."

# Refreshes out now: the loop keeps only weak references to its tasks.
_refreshes: set[asyncio.Task[Any]] = set()


class PluginMcpTokenError(Exception):
    """No token. Says nothing secret."""


class PluginMcpSignInNeeded(PluginMcpTokenError):
    """The user isn't signed in to the server, or has to sign in again."""


class PluginMcpUnavailable(PluginMcpTokenError):
    """The token couldn't be refreshed just now; the sign-in is kept."""


@dataclass(frozen=True)
class PluginMcpAccess:
    """A usable token of one user for one server."""

    token: SecretStr
    # Unix seconds; None: the server named no expiry.
    expires_at: int | None
    connection_id: uuid.UUID


@dataclass(frozen=True)
class _Claim:
    id: uuid.UUID
    connection_id: uuid.UUID
    refresh_token: SecretStr
    token_endpoint: str
    form: SecretStr  # JSON: it holds the client's secret too.
    access_token: SecretStr  # What was current: a new sign-in has another.


def url_hash(server_url: str) -> str:
    return hashlib.sha256(server_url.encode("utf-8")).hexdigest()


def sign_in_data(credential: Credential | None) -> dict[str, Any]:
    """The credential's data; empty when there is none or it can't be read."""
    if credential is None or not credential.encrypted_data:
        return {}
    try:
        data = json.loads(security.decrypt_field(credential.encrypted_data))
    except (InvalidToken, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def is_signed_in(data: dict[str, Any]) -> bool:
    """There is a token, or a way to one."""
    if not data.get("token"):
        return False
    expires_at = data.get("oauth_token_expires_at")
    return (
        not isinstance(expires_at, (int, float))
        or expires_at > time.time()
        or bool(data.get("oauth_refresh_token"))
    )


def _utcnow() -> datetime:
    return datetime.now(UTC)


class PluginMcpTokenService:
    @classmethod
    async def get_access(cls, user_id: uuid.UUID, server_url: str) -> PluginMcpAccess:
        """The user's token for exactly ``server_url``, refreshed when about to expire.

        Calls the server: the caller holds no database connection. Cancelling
        the caller does not cancel a refresh under way.

        Raises:
            PluginMcpSignInNeeded, PluginMcpUnavailable
        """
        return await cls._get(user_id, server_url, None)

    @classmethod
    async def replace_refused(
        cls, user_id: uuid.UUID, server_url: str, refused: PluginMcpAccess
    ) -> PluginMcpAccess:
        """Another token after the server answered 401 to ``refused``.

        Spends the refresh token, unless somebody already did. Once per call: if
        the new token is refused as well, call :meth:`end_sign_in`.

        Raises:
            PluginMcpSignInNeeded, PluginMcpUnavailable
        """
        return await cls._get(user_id, server_url, refused.token.get_secret_value())

    @classmethod
    def end_sign_in(
        cls, user_id: uuid.UUID, server_url: str, refused: PluginMcpAccess
    ) -> None:
        """The server refused ``refused`` although it is new: sign in again.

        Does nothing when the user has signed in meanwhile. Database only.
        """
        with core_db.create_session() as session:
            _, credential = cls._load(session, user_id, server_url, lock=True)
            data = sign_in_data(credential)
            if credential and data.get("token") == refused.token.get_secret_value():
                cls._drop_tokens(session, credential, data)
            session.commit()

    # ── Database only ───────────────────────────────────────────────────────

    @classmethod
    def _load(
        cls, session: Session, user_id: uuid.UUID, server_url: str, *, lock: bool = False
    ) -> tuple[PluginMcpConnection | None, Credential | None]:
        """The user's connection and its credential, read afresh.

        ``lock`` locks the credential only, and it is the first row anything
        locks: deleting one locks them in that order too.
        """
        connection = session.exec(
            select(PluginMcpConnection)
            .where(
                PluginMcpConnection.user_id == user_id,
                PluginMcpConnection.url_hash == url_hash(server_url),
            )
            .execution_options(populate_existing=True)
        ).first()
        if connection is None or connection.credential_id is None:
            return connection, None
        query = (
            select(Credential)
            # The owner's own, whatever the row says.
            .where(
                Credential.id == connection.credential_id,
                Credential.owner_id == user_id,
            )
            .execution_options(populate_existing=True)
        )
        if not lock:
            return connection, session.exec(query).first()
        credential = session.exec(query.with_for_update()).first()
        # Read again now that the lock is ours: a refresh that held it may
        # have set or cleared the claim since the first read.
        session.refresh(connection)
        return connection, credential

    @staticmethod
    def _usable(
        connection: PluginMcpConnection,
        data: dict[str, Any],
        refused: str | None,
        margin: int = MIN_VALIDITY_SECONDS,
    ) -> PluginMcpAccess | None:
        token = data.get("token")
        if not token or token == refused:
            return None
        expires_at = data.get("oauth_token_expires_at")
        if not isinstance(expires_at, (int, float)):
            return PluginMcpAccess(SecretStr(token), None, connection.id)
        # A token that can't be refreshed is good to its last second.
        if not data.get("oauth_refresh_token"):
            margin = 0
        if expires_at - margin <= time.time():
            return None
        return PluginMcpAccess(SecretStr(token), int(expires_at), connection.id)

    @classmethod
    def _usable_or_claim(
        cls, user_id: uuid.UUID, server_url: str, refused: str | None
    ) -> PluginMcpAccess | _Claim | None:
        """A usable token, or our claim to refresh it, or None: another holds it."""
        with core_db.create_session() as session:
            try:
                decided = cls._decide(session, user_id, server_url, refused)
            except PluginMcpTokenError:
                session.commit()  # It may have dropped a dead sign-in.
                raise
            session.commit()
            return decided

    @classmethod
    def _decide(
        cls, session: Session, user_id: uuid.UUID, server_url: str, refused: str | None
    ) -> PluginMcpAccess | _Claim | None:
        connection, credential = cls._load(session, user_id, server_url)
        data = sign_in_data(credential)
        if connection is None or credential is None or not data.get("token"):
            raise PluginMcpSignInNeeded()
        access = cls._usable(connection, data, refused)
        if access is not None:
            return access
        # Again under the lock: another refresh may have just ended.
        connection, credential = cls._load(session, user_id, server_url, lock=True)
        data = sign_in_data(credential)
        if connection is None or credential is None or not data.get("token"):
            raise PluginMcpSignInNeeded()
        access = cls._usable(connection, data, refused)
        if access is not None:
            return access
        now = _utcnow()
        until = connection.refresh_claimed_until
        if connection.refresh_claim is not None and until is not None and until > now:
            return None
        refresh_token = data.get("oauth_refresh_token")
        token_endpoint = data.get("oauth_token_endpoint")
        client_id = data.get("oauth_client_id")
        if not refresh_token or not token_endpoint or not client_id:
            cls._drop_tokens(session, credential, data)
            raise PluginMcpSignInNeeded()
        form = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "resource": data.get("oauth_resource") or server_url,
        }
        if data.get("oauth_client_secret"):
            form["client_secret"] = data["oauth_client_secret"]
        claim = _Claim(
            id=uuid.uuid4(),
            connection_id=connection.id,
            refresh_token=SecretStr(refresh_token),
            token_endpoint=token_endpoint,
            form=SecretStr(json.dumps(form)),
            access_token=SecretStr(data["token"]),
        )
        session.execute(
            update(PluginMcpConnection)
            .where(col(PluginMcpConnection.id) == connection.id)
            .values(
                refresh_claim=claim.id,
                refresh_claimed_until=now + timedelta(seconds=CLAIM_SECONDS),
            )
        )
        return claim

    @staticmethod
    def _write(session: Session, credential: Credential, data: dict[str, Any]) -> None:
        credential.encrypted_data = security.encrypt_field(json.dumps(data))
        session.add(credential)
        session.flush()

    @classmethod
    def _drop_tokens(
        cls,
        session: Session,
        credential: Credential,
        data: dict[str, Any],
        *,
        registration: bool = False,
    ) -> None:
        keys = ["token", "oauth_refresh_token", "oauth_token_expires_at"]
        if registration:  # The server no longer knows this client.
            keys += ["oauth_client_id", "oauth_client_secret"]
        for key in keys:
            data.pop(key, None)
        data["last_error"] = SIGN_IN_AGAIN
        cls._write(session, credential, data)

    # ── With the server ─────────────────────────────────────────────────────

    @classmethod
    async def _get(
        cls, user_id: uuid.UUID, server_url: str, refused: str | None
    ) -> PluginMcpAccess:
        outcome = cls._usable_or_claim(user_id, server_url, refused)
        if isinstance(outcome, PluginMcpAccess):
            return outcome
        if outcome is None:
            return await cls._await_other_refresh(user_id, server_url, refused)
        task = asyncio.create_task(cls._refresh(user_id, server_url, outcome, refused))
        _refreshes.add(task)
        task.add_done_callback(_refresh_done)
        return await asyncio.shield(task)

    @classmethod
    async def _refresh(
        cls, user_id: uuid.UUID, server_url: str, claim: _Claim, refused: str | None
    ) -> PluginMcpAccess:
        answer: dict[str, Any] | None = None
        dead: str | None = None
        try:
            # Checked again: the rule may be newer than the sign-in.
            endpoint = mcp_oauth_http.checked_endpoint(claim.token_endpoint, "token")
            answer = await mcp_oauth_http.token_request(
                endpoint, json.loads(claim.form.get_secret_value())
            )
            # Unusable: not stored, and the sign-in kept.
            MCPProviderOAuthService._apply_token_response({}, answer)
        except MCPProviderOAuthError as exc:
            answer = None
            dead = exc.oauth_error if exc.oauth_error in _DEAD_SIGN_IN else None

        for attempt in (1, 2):
            try:
                with core_db.create_session() as session:
                    cls._settle(session, user_id, server_url, claim, answer, dead)
                    session.commit()
                    # Read back: a sign-in or a sign-out meanwhile won.
                    connection, credential = cls._load(session, user_id, server_url)
                    data = sign_in_data(credential)
                    if connection is None or not data.get("token"):
                        raise PluginMcpSignInNeeded()
                    # Whatever is left of it: there is no better one now.
                    access = cls._usable(connection, data, refused, margin=0)
                break
            except SQLAlchemyError:
                if attempt == 2:
                    logger.error("MCP tokens of user %s could not be stored", user_id)
                    raise PluginMcpUnavailable() from None
        if access is None:
            raise PluginMcpUnavailable()
        return access

    @classmethod
    def _settle(
        cls,
        session: Session,
        user_id: uuid.UUID,
        server_url: str,
        claim: _Claim,
        answer: dict[str, Any] | None,
        dead: str | None,
    ) -> None:
        _, credential = cls._load(session, user_id, server_url, lock=True)
        data = sign_in_data(credential)
        # Fenced on the tokens we spent: a sign-in meanwhile is newer, even one
        # whose server gave no refresh token.
        if (
            credential is not None
            and data.get("oauth_refresh_token") == claim.refresh_token.get_secret_value()
            and data.get("token") == claim.access_token.get_secret_value()
        ):
            if answer is not None:
                MCPProviderOAuthService._apply_token_response(data, answer)
                data.pop("last_error", None)
                cls._write(session, credential, data)
            elif dead:
                logger.info("An MCP server ended the sign-in of user %s", user_id)
                cls._drop_tokens(
                    session, credential, data, registration=dead == "invalid_client"
                )
        session.execute(
            update(PluginMcpConnection)
            .where(
                col(PluginMcpConnection.id) == claim.connection_id,
                col(PluginMcpConnection.refresh_claim) == claim.id,
            )
            .values(refresh_claim=None, refresh_claimed_until=None)
        )

    @classmethod
    async def _await_other_refresh(
        cls, user_id: uuid.UUID, server_url: str, refused: str | None
    ) -> PluginMcpAccess:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + LOSER_WAIT_SECONDS
        while loop.time() < deadline:
            await asyncio.sleep(LOSER_POLL_SECONDS)
            with core_db.create_session() as session:
                connection, credential = cls._load(session, user_id, server_url)
                data = sign_in_data(credential)
                if connection is None or not data.get("token"):
                    raise PluginMcpSignInNeeded()
                access = cls._usable(connection, data, refused)
                refreshing = connection.refresh_claim is not None
            if access is not None:
                return access
            if not refreshing:
                break  # Its refresh failed for now.
        raise PluginMcpUnavailable()


def _refresh_done(task: asyncio.Task[Any]) -> None:
    _refreshes.discard(task)
    if not task.cancelled():
        task.exception()  # Retrieved: the caller may have been cancelled.
