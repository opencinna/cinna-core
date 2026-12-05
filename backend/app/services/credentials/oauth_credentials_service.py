"""
OAuth Credentials Service - Business logic for OAuth credential operations.

This service handles the OAuth flow for Google service credentials (Gmail, Drive,
Calendar, Meet, Tasks) and for ``oauth2_app`` credentials of admin-registered
OAuth Applications. The provider (endpoints, client, PKCE) comes from
``oauth_provider.resolve_provider``.
"""
import hashlib
import secrets
import uuid
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy import delete
from sqlmodel import Session
from fastapi import HTTPException

from app.core.config import settings
from app.core import security
from app.core.app_schemes import is_mobile_return_scheme
from app.models import Credential, User
from app.models.credentials.oauth_app import OAuthApp
from app.models.credentials.credential_oauth_state import (
    CredentialOAuthOrigin,
    CredentialOAuthState,
)

from app.services.credentials import oauth_provider
from app.services.credentials.oauth_provider import GOOGLE_TOKEN_URL  # noqa: F401 (re-export)

logger = logging.getLogger(__name__)

OAUTH_TOKEN_TIMEOUT_SECONDS = 10.0
GOOGLE_TOKEN_TIMEOUT_SECONDS = OAUTH_TOKEN_TIMEOUT_SECONDS
# OAuth error codes meaning the refresh token is no longer usable.
REAUTH_ERRORS = {"invalid_grant", "unauthorized_client"}
GOOGLE_REAUTH_ERRORS = REAUTH_ERRORS
# The client (not the grant) was rejected; never a reauthorization case.
INVALID_CLIENT_ERROR = "invalid_client"
# Explicit marker stored in ``refresh_error_code`` by the invalid_client branch only
# (never derived from provider text).
INVALID_CLIENT_ERROR_CODE = "invalid_client"
# A token younger than this is never refreshed automatically.
REFRESH_MIN_TOKEN_AGE_SECONDS = 300
TOKEN_LIFETIME_FIELD = "token_lifetime"


def effective_refresh_threshold(data: dict[str, Any], threshold_seconds: int) -> int:
    """The one refresh-decision rule:
    ``min(threshold, max(lifetime // 2, lifetime - REFRESH_MIN_TOKEN_AGE_SECONDS))``.

    A token younger than ``REFRESH_MIN_TOKEN_AGE_SECONDS`` is never refreshed
    automatically, so a provider whose tokens live at or under the threshold
    (Odoo: 900 s -> 600 s) is not refreshed again right after it issued one. Unknown lifetime (legacy data)
    falls back to the plain threshold; Google's 3600 s gives 1800 as before.
    """
    lifetime = data.get(TOKEN_LIFETIME_FIELD)
    if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or lifetime <= 0:
        return threshold_seconds
    lifetime = int(lifetime)
    return min(
        threshold_seconds,
        max(lifetime // 2, lifetime - REFRESH_MIN_TOKEN_AGE_SECONDS),
    )
# Largest userinfo body accepted from an OAuth Application.
USERINFO_MAX_BYTES = 16 * 1024
TOKEN_RESPONSE_MAX_BYTES = 64 * 1024

# Refresh error kinds (stored as ``refresh_error_kind`` in the encrypted blob).
REFRESH_ERROR_REAUTH_REQUIRED = "reauth_required"
REFRESH_ERROR_PROVIDER = "provider_error"
REFRESH_ERROR_NOT_CONFIGURED = "not_configured"
# The credential's OAuth Application is disabled: no refresh is attempted and
# nothing is written to the blob, so re-enabling restores it at once.
REFRESH_ERROR_APP_DISABLED = "app_disabled"

# Refresh bookkeeping fields kept in the encrypted credential blob. Never
# reach the container: AGENT_ENV_ALLOWED_FIELDS whitelists what is pushed.
REFRESH_ERROR_FIELDS = (
    "refresh_error",
    "refresh_error_kind",
    "refresh_error_at",
    "refresh_error_code",
)


class OAuthRefreshError(Exception):
    """An OAuth token refresh failed. ``message`` never contains token values."""

    def __init__(self, kind: str, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.code = code

# Lifetime of a pending authorization state (``credential_oauth_state`` row).
OAUTH_STATE_TTL_SECONDS = 600
# Prefix of a state started from Cinna Desktop. The SPA callback page reads it
# to pick its terminal view even when Google redirects back with ``?error=``.
DESKTOP_STATE_PREFIX = "desktop."
# Prefix of a state started from Cinna Mobile: ``mobile.<scheme>.<token>``. The
# SPA reads the app's return scheme from it; the whole string is hashed, so the
# scheme cannot be swapped without invalidating the state.
MOBILE_STATE_PREFIX = "mobile."


def _hash_state(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


@dataclass(frozen=True)
class ConsumedOAuthState:
    credential_id: uuid.UUID
    user_id: uuid.UUID
    origin: CredentialOAuthOrigin
    # PKCE verifier (decrypted) and the app the state was issued for.
    code_verifier: str | None = None
    oauth_app_id: uuid.UUID | None = None


@dataclass(frozen=True)
class OAuthCallbackResult:
    credential: Credential
    origin: CredentialOAuthOrigin
    owner_email_masked: str | None
    # True when this callback filled a placeholder credential (flag cleared).
    placeholder_cleared: bool = False
    # "Google" or the OAuth Application's name.
    provider_name: str | None = None


def mask_email(email: str | None) -> str | None:
    """``evgeny@example.com`` -> ``ev***@example.com``; the domain stays whole.

    Enough for the owner to recognise their own account, not enough to hand a
    stranger who completes the link a usable address.
    """
    if not email or "@" not in email:
        return None
    local, domain = email.rsplit("@", 1)
    keep = 1 if len(local) <= 3 else 2
    return f"{local[:keep]}***@{domain}"

# Scope mapping for each OAuth credential type
OAUTH_SCOPES = {
    "gmail_oauth": [
        "https://www.googleapis.com/auth/gmail.modify",
        "https://www.googleapis.com/auth/gmail.send",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "openid"
    ],
    "gmail_oauth_readonly": [
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "openid"
    ],
    "gdrive_oauth": [
        "https://www.googleapis.com/auth/drive",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "openid"
    ],
    "gdrive_oauth_readonly": [
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "openid"
    ],
    "gcalendar_oauth": [
        "https://www.googleapis.com/auth/calendar",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "openid"
    ],
    "gcalendar_oauth_readonly": [
        "https://www.googleapis.com/auth/calendar.readonly",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "openid"
    ],
    # Google Meet: create and manage meeting spaces, plus read every space,
    # conference record and participant the user can access
    # (meetings.space.readonly), so it covers the read-only type's Meet
    # metadata. It does not carry drive.meet.readonly: downloading recordings
    # and transcripts still needs gmeet_oauth_readonly. No Calendar coupling —
    # meetings with invitees go through gcalendar_oauth (conferenceData).
    "gmeet_oauth": [
        "https://www.googleapis.com/auth/meetings.space.created",
        "https://www.googleapis.com/auth/meetings.space.settings",
        "https://www.googleapis.com/auth/meetings.space.readonly",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "openid"
    ],
    # Google Meet read-only: conference records, participants, recordings,
    # transcripts and smart notes. drive.meet.readonly (a restricted scope) is
    # needed to download the recording/transcript artifacts stored in Drive.
    "gmeet_oauth_readonly": [
        "https://www.googleapis.com/auth/meetings.space.readonly",
        "https://www.googleapis.com/auth/drive.meet.readonly",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "openid"
    ],
    # Google Tasks: full read/write on task lists and tasks (a sensitive, not
    # restricted, scope). No read-only variant.
    "gtasks_oauth": [
        "https://www.googleapis.com/auth/tasks",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "openid"
    ],
}


class OAuthCredentialsService:
    """Service for managing OAuth credential operations."""

    @staticmethod
    def get_oauth_scopes_for_type(credential_type: str) -> list[str]:
        """
        Get the OAuth scopes required for a credential type.

        Args:
            credential_type: Type of credential (e.g., "gmail_oauth", "gdrive_oauth")

        Returns:
            List of OAuth scope URLs

        Raises:
            ValueError: If credential type is not an OAuth type
        """
        scopes = OAUTH_SCOPES.get(credential_type)
        if not scopes:
            raise ValueError(f"Unknown or non-OAuth credential type: {credential_type}")
        return scopes

    @staticmethod
    def initiate_oauth_flow(
        session: Session,
        credential_id: uuid.UUID,
        user_id: uuid.UUID,
        origin: CredentialOAuthOrigin = "web",
        return_scheme: str | None = None,
    ) -> dict[str, Any]:
        """
        Initiate OAuth flow for a credential.

        Stores a single-use state (hashed) in ``credential_oauth_state`` and
        builds the provider's authorization URL (Google, or the credential's
        OAuth Application). With PKCE the encrypted code verifier and the app
        id are stored on the state row. Desktop-started states carry the
        ``DESKTOP_STATE_PREFIX``; mobile-started states are
        ``mobile.<return_scheme>.<token>``.

        Args:
            session: Database session
            credential_id: Credential ID to authorize
            user_id: User ID initiating the flow (for ownership verification)
            origin: "web" (credential settings page), "desktop" or "mobile"
            return_scheme: Cinna Mobile app scheme; required for "mobile"

        Returns:
            ``{"authorization_url", "state", "expires_at"}`` (``expires_at`` =
            state expiry, epoch seconds)

        Raises:
            HTTPException: 501 if Google OAuth is not configured; coded 422
                ``oauth_app_required`` / ``oauth_app_not_found`` or 409
                ``oauth_app_disabled`` for an OAuth Application credential
            ValueError: If credential type is not OAuth-compatible, or the
                mobile return scheme is invalid
        """
        if origin == "mobile" and not is_mobile_return_scheme(return_scheme):
            raise ValueError("Invalid return scheme")

        # Get credential to determine type and verify ownership
        credential = session.get(Credential, credential_id)
        if not credential:
            raise ValueError("Credential not found")
        if credential.owner_id != user_id:
            raise ValueError("Not authorized to access this credential")

        try:
            provider = oauth_provider.resolve_provider(session, credential)
        except oauth_provider.OAuthProviderUnavailable as e:
            raise e.to_http_exception()
        except ValueError as e:
            raise ValueError(f"Invalid credential type for OAuth: {str(e)}")

        # Generate CSRF state token; only its hash is stored.
        state = secrets.token_urlsafe(32)
        if origin == "desktop":
            state = DESKTOP_STATE_PREFIX + state
        elif origin == "mobile":
            # token_urlsafe never contains ".", so the SPA parse is unambiguous.
            state = f"{MOBILE_STATE_PREFIX}{return_scheme}.{state}"
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=OAUTH_STATE_TTL_SECONDS)

        code_verifier: str | None = None
        code_challenge: str | None = None
        if provider.use_pkce:
            code_verifier, code_challenge = oauth_provider.pkce_pair()

        # Opportunistic purge of abandoned flows, then record this one.
        session.execute(
            delete(CredentialOAuthState).where(CredentialOAuthState.expires_at < now)
        )
        session.add(
            CredentialOAuthState(
                state_hash=_hash_state(state),
                credential_id=credential_id,
                user_id=user_id,
                origin=origin,
                expires_at=expires_at,
                code_verifier_encrypted=(
                    security.encrypt_field(code_verifier) if code_verifier else None
                ),
                oauth_app_id=provider.app_id,
            )
        )
        session.commit()

        logger.info(
            "Initiating OAuth flow for credential %s (type: %s, provider: %s, origin: %s)",
            credential_id, credential.type.value, provider.kind, origin,
        )

        return {
            "authorization_url": oauth_provider.authorization_url(
                provider, state, code_challenge
            ),
            "state": state,
            "expires_at": int(expires_at.timestamp()),
        }

    @staticmethod
    def consume_state(session: Session, state: str) -> ConsumedOAuthState | None:
        """Delete the state's row in one statement and commit; return its context.

        Single-use: the row is gone (committed) before the caller talks to
        the provider, so a failed exchange cannot be replayed. None when the
        state is unknown, already used, or expired.
        """
        row = session.execute(
            delete(CredentialOAuthState)
            .where(CredentialOAuthState.state_hash == _hash_state(state))
            .returning(
                CredentialOAuthState.credential_id,
                CredentialOAuthState.user_id,
                CredentialOAuthState.origin,
                CredentialOAuthState.expires_at,
                CredentialOAuthState.code_verifier_encrypted,
                CredentialOAuthState.oauth_app_id,
            )
            .execution_options(synchronize_session=False)
        ).first()
        session.commit()
        if row is None:
            return None
        credential_id, user_id, origin, expires_at, verifier_encrypted, oauth_app_id = row
        if expires_at <= datetime.now(timezone.utc):
            return None
        return ConsumedOAuthState(
            credential_id=credential_id,
            user_id=user_id,
            origin=origin if origin in ("desktop", "mobile") else "web",
            code_verifier=(
                security.decrypt_field(verifier_encrypted) if verifier_encrypted else None
            ),
            oauth_app_id=oauth_app_id,
        )

    @staticmethod
    async def handle_oauth_callback(
        session: Session,
        code: str,
        state: str,
        signed_in_user_id: uuid.UUID | None = None,
    ) -> OAuthCallbackResult:
        """
        Handle the OAuth callback (Google or an OAuth Application).

        Consumes the state (CSRF protection, single-use), exchanges the
        authorization code for tokens, and stores them in the credential's
        encrypted_data.

        Args:
            session: Database session
            code: Authorization code from the provider
            state: State token from authorization request
            signed_in_user_id: The Cinna account the browser is signed in as,
                or None for a sessionless browser (the usual desktop case).
                When set it must be the state's user, else 403. The state is
                consumed either way, so a phishing link dies on first use.

        Returns:
            The updated credential and the origin the flow was started from

        Raises:
            HTTPException: 400 invalid state / failed exchange / failed
                userinfo, 403 wrong account, 501 Google not configured, 409
                coded ``oauth_app_disabled``
        """
        consumed = OAuthCredentialsService.consume_state(session, state)
        if consumed is None:
            raise HTTPException(status_code=400, detail="Invalid or expired state parameter")
        if signed_in_user_id is not None and signed_in_user_id != consumed.user_id:
            # Generic on purpose: never say whose link it is.
            logger.warning(
                "OAuth callback rejected: signed-in account does not own the state"
            )
            raise HTTPException(
                status_code=403,
                detail=(
                    "This authorization link was started from a different Cinna "
                    "account than the one signed in here. The link is no longer "
                    "valid; start the connection again from your own account."
                ),
            )
        credential_id = consumed.credential_id

        # Get credential and verify ownership
        credential = session.get(Credential, credential_id)
        if not credential:
            raise HTTPException(status_code=404, detail="Credential not found")
        if credential.owner_id != consumed.user_id:
            raise HTTPException(status_code=403, detail="Not authorized to access this credential")

        try:
            provider = oauth_provider.resolve_provider(session, credential)
        except oauth_provider.OAuthProviderUnavailable as e:
            raise e.to_http_exception()
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid or expired state parameter")
        # The state must have been issued for the app the credential uses now.
        if consumed.oauth_app_id != provider.app_id:
            raise HTTPException(status_code=400, detail="Invalid or expired state parameter")

        logger.info(f"Processing OAuth callback for credential {credential_id}")

        try:
            if provider.kind == "google":
                credential_data = await OAuthCredentialsService._google_grant(code)
            else:
                credential_data = await OAuthCredentialsService._app_grant(
                    provider, code, consumed.code_verifier
                )

            # Encrypt and store credential data
            encrypted_data = security.encrypt_field(json.dumps(credential_data))
            credential.encrypted_data = encrypted_data

            # Filling a placeholder: clear the flag in the same commit as the
            # tokens, exactly like the regular credential update does.
            from app.services.credentials.credentials_service import (
                CredentialsService,
            )

            placeholder_cleared = False
            if credential.is_placeholder and CredentialsService.check_credential_completeness(
                credential.type.value, credential_data
            ) == "complete":
                credential.is_placeholder = False
                placeholder_cleared = True

            session.add(credential)
            session.commit()
            session.refresh(credential)

            logger.info(f"Successfully stored OAuth tokens for credential {credential_id}")

            owner = session.get(User, credential.owner_id)
            return OAuthCallbackResult(
                credential=credential,
                origin=consumed.origin,
                owner_email_masked=mask_email(owner.email if owner else None),
                placeholder_cleared=placeholder_cleared,
                provider_name=provider.display_name,
            )

        except HTTPException:
            raise
        except Exception as e:
            logger.error(
                f"OAuth callback error for credential {credential_id}: {type(e).__name__}"
            )
            raise HTTPException(status_code=400, detail=f"OAuth error: {str(e)}")

    @staticmethod
    def _reported_lifetime(token_data: dict[str, Any]) -> float | None:
        """The provider's ``expires_in`` when it is a positive number, else None."""
        value = token_data.get("expires_in")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            return None
        return value

    @staticmethod
    def _token_fields(token_data: dict[str, Any]) -> dict[str, Any]:
        """Token fields of a code-exchange response (400 without an access token)."""
        access_token = token_data.get("access_token")
        if not access_token:
            raise HTTPException(status_code=400, detail="No access token received")
        expires_in = token_data.get("expires_in") or 3600  # Default 1 hour
        now = int(datetime.now(timezone.utc).timestamp())
        fields: dict[str, Any] = {}
        if OAuthCredentialsService._reported_lifetime(token_data) is not None:
            fields[TOKEN_LIFETIME_FIELD] = int(expires_in)
        return {
            **fields,
            "access_token": access_token,
            "refresh_token": token_data.get("refresh_token"),
            "token_type": token_data.get("token_type", "Bearer"),
            "expires_at": int(now + expires_in),
            "granted_at": now,
        }

    @staticmethod
    async def _google_grant(code: str) -> dict[str, Any]:
        """Exchange a Google code; build the blob (identity from the ID token,
        falling back to the userinfo endpoint)."""
        token_data = await OAuthCredentialsService._exchange_authorization_code(code)
        fields = OAuthCredentialsService._token_fields(token_data)
        access_token = fields["access_token"]
        if not fields["refresh_token"]:
            logger.warning("No refresh token received from Google")

        id_token = token_data.get("id_token")
        granted_user_email = None
        granted_user_name = None

        if id_token:
            # Verify and decode ID token
            claims = await security.verify_google_token(
                id_token,
                settings.GOOGLE_CLIENT_ID  # type: ignore
            )
            if claims:
                granted_user_email = claims.get("email")
                granted_user_name = claims.get("name")
                logger.info(f"Extracted user info from ID token: {granted_user_email}")

        # If ID token verification failed or didn't have info, try userinfo endpoint
        if not granted_user_email:
            try:
                async with oauth_provider.provider_http_client() as client:
                    userinfo_response = await client.get(
                        oauth_provider.GOOGLE_USERINFO_URL,
                        headers={
                            "Authorization": f"Bearer {access_token}",
                            "Accept": "application/json"
                        }
                    )
                if userinfo_response.status_code == 200:
                    userinfo = userinfo_response.json()
                    granted_user_email = userinfo.get("email")
                    granted_user_name = userinfo.get("name")
                    logger.info(f"Extracted user info from userinfo endpoint: {granted_user_email}")
            except Exception as e:
                logger.warning(f"Failed to get user info from userinfo endpoint: {e}")

        return {
            "access_token": access_token,
            "refresh_token": fields["refresh_token"],
            "token_type": fields["token_type"],
            "expires_at": fields["expires_at"],
            **({TOKEN_LIFETIME_FIELD: fields[TOKEN_LIFETIME_FIELD]} if TOKEN_LIFETIME_FIELD in fields else {}),
            "scope": token_data.get("scope", ""),
            "granted_user_email": granted_user_email,
            "granted_user_name": granted_user_name,
            "granted_at": fields["granted_at"],
        }

    @staticmethod
    async def _app_grant(
        provider: oauth_provider.OAuthProvider, code: str, code_verifier: str | None
    ) -> dict[str, Any]:
        """Exchange an OAuth Application code; build the blob with the
        provider's userinfo as ``identity``."""
        token_data = await OAuthCredentialsService._exchange_authorization_code(
            code, provider=provider, code_verifier=code_verifier
        )
        fields = OAuthCredentialsService._token_fields(token_data)
        identity = await OAuthCredentialsService._fetch_userinfo(
            provider, fields["access_token"]
        )
        email = identity.get("email") or identity.get("preferred_username")
        name = identity.get("name")
        scope = token_data.get("scope")
        return {
            **{
                k: fields[k]
                for k in ("access_token", "refresh_token", "token_type", "expires_at", TOKEN_LIFETIME_FIELD)
                if k in fields
            },
            "scope": scope if isinstance(scope, str) and scope else " ".join(provider.scopes),
            "identity": identity,
            "granted_user_email": email if isinstance(email, str) else None,
            "granted_user_name": name if isinstance(name, str) else None,
            "granted_at": fields["granted_at"],
        }

    @staticmethod
    async def _fetch_userinfo(
        provider: oauth_provider.OAuthProvider, access_token: str
    ) -> dict[str, Any]:
        """The provider's userinfo object, or ``{}`` without a userinfo endpoint.

        Raises:
            HTTPException: 400 "Failed to fetch user info from the provider"
                on a non-200, a non-object JSON body, or a body over 16 KiB.
        """
        if not provider.userinfo_endpoint:
            return {}
        failure = HTTPException(
            status_code=400, detail="Failed to fetch user info from the provider"
        )
        try:
            async with oauth_provider.provider_http_client() as client:
                response = await oauth_provider.request_capped(
                    client,
                    "GET",
                    provider.userinfo_endpoint,
                    max_bytes=USERINFO_MAX_BYTES,
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Accept": "application/json",
                    },
                )
        except httpx.HTTPError as e:
            logger.warning(
                "Userinfo request to %s failed: %s", provider.display_name, type(e).__name__
            )
            raise failure
        if response.status_code != 200 or len(response.content) > USERINFO_MAX_BYTES:
            logger.warning(
                "Userinfo request to %s returned HTTP %s (%d bytes)",
                provider.display_name, response.status_code, len(response.content),
            )
            raise failure
        try:
            identity = response.json()
        except ValueError:
            raise failure
        if not isinstance(identity, dict):
            raise failure
        return identity

    @staticmethod
    def get_oauth_metadata(
        session: Session,
        credential: Credential
    ) -> dict[str, Any]:
        """
        Extract OAuth metadata from a credential for display.

        Returns non-sensitive information like user email, scopes, and expiration.

        Args:
            session: Database session
            credential: Credential object

        Returns:
            Dictionary with metadata:
            {
                "user_email": str | None,
                "user_name": str | None,
                "scopes": list[str] | None,
                "expires_at": int | None,
                "granted_at": int | None,
                "refresh_error": str | None,      # last automatic/manual refresh failure
                "needs_reauthorization": bool,    # the provider rejected the refresh token
                "status": OAuthStatus,            # incl. "app_disabled"
                "identity": dict | None,          # OAuth Application userinfo
                "oauth_app": {"id","name","enabled"} | None
            }
        """
        from app.services.credentials.oauth_refresh_service import oauth_status

        oauth_app: dict[str, Any] | None = None
        app_enabled = True
        if credential.type.value == oauth_provider.APP_OAUTH_TYPE and credential.oauth_app_id:
            app = session.get(OAuthApp, credential.oauth_app_id)
            if app is not None:
                app_enabled = app.enabled
                oauth_app = {"id": app.id, "name": app.name, "enabled": app.enabled}

        empty = {
            "user_email": None,
            "user_name": None,
            "scopes": None,
            "expires_at": None,
            "granted_at": None,
            "status": oauth_status(None, app_enabled=app_enabled),
            "identity": None,
            "oauth_app": oauth_app,
        }
        if not credential.encrypted_data:
            # No OAuth data yet
            return empty

        try:
            # Decrypt credential data
            decrypted_data = security.decrypt_field(credential.encrypted_data)
            credential_data = json.loads(decrypted_data)

            # Extract non-sensitive metadata
            scopes_str = credential_data.get("scope", "")
            scopes = scopes_str.split() if scopes_str else None
            identity = credential_data.get("identity")

            return {
                "user_email": credential_data.get("granted_user_email"),
                "user_name": credential_data.get("granted_user_name"),
                "scopes": scopes,
                "expires_at": credential_data.get("expires_at"),
                "granted_at": credential_data.get("granted_at"),
                "refresh_error": credential_data.get("refresh_error"),
                "needs_reauthorization": (
                    credential_data.get("refresh_error_kind") == REFRESH_ERROR_REAUTH_REQUIRED
                ),
                "status": oauth_status(credential_data, app_enabled=app_enabled),
                "identity": identity if isinstance(identity, dict) else None,
                "oauth_app": oauth_app,
            }
        except Exception as e:
            logger.error(f"Failed to extract OAuth metadata from credential {credential.id}: {e}")
            return empty

    @staticmethod
    def _provider_or_google(
        provider: oauth_provider.OAuthProvider | None,
    ) -> oauth_provider.OAuthProvider:
        """``provider``, or the Google provider when None (the Google seam)."""
        if provider is not None:
            return provider
        return oauth_provider.google_provider()

    @staticmethod
    async def _exchange_authorization_code(
        code: str,
        provider: oauth_provider.OAuthProvider | None = None,
        code_verifier: str | None = None,
    ) -> dict[str, Any]:
        """
        Exchange an authorization code for tokens (the callback's single
        token-endpoint call, and its test seam). ``provider=None`` is Google;
        Google callers pass only ``code``.

        Returns:
            The decoded token response.

        Raises:
            HTTPException: 501 when Google is not configured; 400 when the
                provider does not answer 200 with a JSON object.
        """
        try:
            provider = OAuthCredentialsService._provider_or_google(provider)
        except oauth_provider.OAuthProviderUnavailable as e:
            raise e.to_http_exception()
        logger.info(
            "Exchanging code for tokens with %s (redirect_uri: %s)",
            provider.display_name, provider.redirect_uri,
        )
        form = {
            "code": code,
            "redirect_uri": provider.redirect_uri,
            "grant_type": "authorization_code",
        }
        if code_verifier:
            form["code_verifier"] = code_verifier
        form, headers = oauth_provider.client_auth(provider, form)
        failure = HTTPException(status_code=400, detail="Failed to exchange authorization code")
        try:
            async with oauth_provider.provider_http_client() as client:
                token_response = await oauth_provider.request_capped(
                    client,
                    "POST",
                    provider.token_endpoint,
                    max_bytes=TOKEN_RESPONSE_MAX_BYTES,
                    data=form,
                    headers=headers,
                )
        except httpx.HTTPError as e:
            logger.error(
                "Token exchange with %s failed: %s", provider.display_name, type(e).__name__
            )
            raise failure
        if token_response.status_code != 200:
            logger.error(
                "Token exchange with %s failed: HTTP %s",
                provider.display_name, token_response.status_code,
            )
            raise failure
        try:
            token_data = token_response.json()
        except ValueError:
            raise failure
        if not isinstance(token_data, dict):
            raise failure
        return token_data

    @staticmethod
    async def _exchange_refresh_token(
        refresh_token: str,
        provider: oauth_provider.OAuthProvider | None = None,
    ) -> dict[str, Any]:
        """
        Exchange a refresh token for a new access token. ``provider=None`` is
        Google; Google callers pass only ``refresh_token``.

        This is the single network call of the refresh flow (and the test seam).
        Error messages never contain token values.

        Returns:
            The decoded token response (contains ``access_token``).

        Raises:
            OAuthRefreshError: ``not_configured`` when Google OAuth is disabled,
                ``reauth_required`` when the provider rejects the grant or no
                refresh token is given, ``provider_error`` for any other failure.
        """
        try:
            provider = OAuthCredentialsService._provider_or_google(provider)
        except oauth_provider.OAuthProviderUnavailable as e:
            raise OAuthRefreshError(REFRESH_ERROR_NOT_CONFIGURED, e.message)
        if not refresh_token:
            raise OAuthRefreshError(REFRESH_ERROR_REAUTH_REQUIRED, "Credential has no refresh token")

        name = provider.display_name
        form, headers = oauth_provider.client_auth(
            provider, {"refresh_token": refresh_token, "grant_type": "refresh_token"}
        )
        try:
            async with oauth_provider.provider_http_client(
                timeout=OAUTH_TOKEN_TIMEOUT_SECONDS
            ) as client:
                token_response = await oauth_provider.request_capped(
                    client,
                    "POST",
                    provider.token_endpoint,
                    max_bytes=TOKEN_RESPONSE_MAX_BYTES,
                    data=form,
                    headers=headers,
                )
        except httpx.TimeoutException:
            raise OAuthRefreshError(REFRESH_ERROR_PROVIDER, f"{name} token endpoint timed out")
        except httpx.HTTPError as e:
            raise OAuthRefreshError(
                REFRESH_ERROR_PROVIDER,
                f"Could not reach {name} token endpoint ({type(e).__name__})",
            )

        status = token_response.status_code
        if status != 200:
            error_code = OAuthCredentialsService._oauth_error_code(token_response)
            if status in (400, 401) and error_code in REAUTH_ERRORS:
                raise OAuthRefreshError(
                    REFRESH_ERROR_REAUTH_REQUIRED,
                    f"{name} rejected the refresh token ({error_code}); re-authorization required",
                )
            if (
                status in (400, 401)
                and error_code == INVALID_CLIENT_ERROR
                and provider.kind != "google"
            ):
                # The app's client credentials were rejected (secret
                # regenerated, client archived): the user's grant is fine, so
                # this stays a provider error (cooldown), not reauth.
                logger.warning(
                    "OAuth Application %s: token endpoint rejected its client "
                    "credentials (invalid_client)",
                    provider.app_id,
                )
                raise OAuthRefreshError(
                    REFRESH_ERROR_PROVIDER,
                    f"{name} rejected the OAuth application's client credentials "
                    "(invalid_client). An administrator must check the OAuth "
                    "application's client credentials.",
                    code=INVALID_CLIENT_ERROR_CODE,
                )
            detail = f": {error_code[:64]}" if error_code else ""
            raise OAuthRefreshError(
                REFRESH_ERROR_PROVIDER,
                f"{name} token endpoint returned HTTP {status}{detail}",
            )

        try:
            token_data = token_response.json()
        except ValueError:
            raise OAuthRefreshError(REFRESH_ERROR_PROVIDER, f"{name} token response is not valid JSON")
        if not isinstance(token_data, dict) or not token_data.get("access_token"):
            raise OAuthRefreshError(REFRESH_ERROR_PROVIDER, "No access token received")
        return token_data

    @staticmethod
    def _oauth_error_code(response: httpx.Response) -> str | None:
        """Return the provider's OAuth ``error`` code from an error response, if any."""
        try:
            body = response.json()
        except ValueError:
            return None
        if isinstance(body, dict) and isinstance(body.get("error"), str):
            return body["error"]
        return None

    @staticmethod
    def apply_token_response(
        credential_data: dict[str, Any],
        token_data: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Merge a token response into decrypted credential data.

        Sets the new access token and expiry, stores a rotated refresh token if
        the provider returned one, and clears the refresh-error bookkeeping fields.
        Mutates and returns ``credential_data``.
        """
        expires_in = token_data.get("expires_in") or 3600
        credential_data["access_token"] = token_data["access_token"]
        credential_data["expires_at"] = int(datetime.now(timezone.utc).timestamp() + expires_in)
        if OAuthCredentialsService._reported_lifetime(token_data) is not None:
            credential_data[TOKEN_LIFETIME_FIELD] = int(expires_in)
        else:
            credential_data.pop(TOKEN_LIFETIME_FIELD, None)
        new_refresh_token = token_data.get("refresh_token")
        if new_refresh_token:
            credential_data["refresh_token"] = new_refresh_token
        if token_data.get("scope"):
            credential_data["scope"] = token_data["scope"]
        for field in REFRESH_ERROR_FIELDS:
            credential_data.pop(field, None)
        return credential_data

    @staticmethod
    async def refresh_oauth_token(
        session: Session,
        credential: Credential
    ) -> Credential:
        """
        Refresh OAuth token for a credential unconditionally (owner's manual refresh).

        Goes through ``OAuthRefreshService.refresh_if_needed(force=True)`` so it
        shares the per-credential lock with every automatic refresh path, and
        clears a recorded ``reauth_required`` state if the provider accepts the
        grant.

        Raises:
            HTTPException: 501 if Google OAuth is not configured, coded 409
                ``oauth_app_disabled`` / 422 ``oauth_app_required`` |
                ``oauth_app_not_found`` for an OAuth Application credential,
                400 if the refresh fails.
            ValueError: If the credential has no OAuth data.
        """
        from app.services.credentials.oauth_refresh_service import OAuthRefreshService

        try:
            oauth_provider.resolve_provider(session, credential)
        except oauth_provider.OAuthProviderUnavailable as e:
            raise e.to_http_exception()
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        if not credential.encrypted_data:
            raise ValueError("Credential has no OAuth data")

        try:
            outcome = await OAuthRefreshService.refresh_if_needed(
                session,
                credential,
                min_valid_seconds=0,
                force=True,
                raise_on_error=True,
            )
        except OAuthRefreshError as e:
            if e.kind == REFRESH_ERROR_NOT_CONFIGURED:
                raise HTTPException(status_code=501, detail=e.message)
            if e.kind == REFRESH_ERROR_APP_DISABLED:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "oauth_app_disabled", "message": e.message},
                )
            raise HTTPException(status_code=400, detail=f"Failed to refresh OAuth token: {e.message}")

        if outcome.status == "skipped":
            raise HTTPException(status_code=400, detail="Credential has no OAuth data")
        if outcome.status == "busy":
            raise HTTPException(
                status_code=400,
                detail="Failed to refresh OAuth token: a refresh is already in progress, try again shortly",
            )

        session.refresh(outcome.credential)
        return outcome.credential
