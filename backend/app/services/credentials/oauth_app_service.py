"""OAuth Applications registry (admin CRUD, user list, discovery).

Every failure is an :class:`OAuthAppError` carrying a stable ``code``; routes
turn it into ``HTTPException(status_code, detail=error.detail)`` where
``detail = {"code", "message", **extra}``.

The client secret is encrypted on write and never decrypted here.
"""

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core.config import settings
from app.core.security import encrypt_field
from app.core.service_uri import derive_default_service_uri, with_clash_suffix
from app.models.credentials.credential import Credential
from app.models.credentials.oauth_app import (
    OAuthApp,
    OAuthAppAdminPublic,
    OAuthAppCreate,
    OAuthAppDiscoverResponse,
    OAuthAppsAdminPublic,
    OAuthAppUpdate,
    auth_method_rule_violation,
)
from app.models.users.user import User
from app.services.addons.directory_version import AddonsDirectoryVersion
from app.services.credentials import oauth_provider
from app.services.credentials.oauth_app_match import default_match_uris, rank_apps

logger = logging.getLogger(__name__)

DISCOVERY_MAX_BYTES = 256 * 1024
WELL_KNOWN_MARKER = "/.well-known/"

# A change to any of these reaches agents through materialization
# (api_base_url, agent_params, oauth_app_name, disabled state), so it triggers
# a resync of every agent linked to a credential of the app.
RESYNC_FIELDS = ("name", "api_base_url", "agent_params", "enabled")

SERVICE_URI_UNIQUE_INDEX = "uq_oauth_app_default_service_uri"


class OAuthAppError(Exception):
    """A coded OAuth Application error; ``detail`` is the HTTP error body."""

    def __init__(self, code: str, status_code: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.message = message
        self.extra = extra

    @property
    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


class OAuthAppService:
    # ── Reads ────────────────────────────────────────────────────────────

    @staticmethod
    def get(session: Session, app_id: uuid.UUID) -> OAuthApp:
        """Admin lookup; 404 ``oauth_app_not_found`` when missing."""
        app = session.get(OAuthApp, app_id)
        if app is None:
            raise OAuthAppError("oauth_app_not_found", 404, "OAuth application not found")
        return app

    @staticmethod
    def credential_count(session: Session, app_id: uuid.UUID) -> int:
        """Number of credentials (any owner) referencing the app."""
        return session.exec(
            select(func.count(Credential.id)).where(Credential.oauth_app_id == app_id)
        ).one()

    @staticmethod
    def _credential_counts(session: Session) -> dict[uuid.UUID, int]:
        rows = session.exec(
            select(Credential.oauth_app_id, func.count(Credential.id))
            .where(Credential.oauth_app_id.is_not(None))  # type: ignore[union-attr]
            .group_by(Credential.oauth_app_id)
        ).all()
        return dict(rows)

    @staticmethod
    def to_admin_public(
        app: OAuthApp, credential_count: int
    ) -> OAuthAppAdminPublic:
        return OAuthAppAdminPublic(
            id=app.id,
            name=app.name,
            description=app.description,
            authorization_endpoint=app.authorization_endpoint,
            token_endpoint=app.token_endpoint,
            revocation_endpoint=app.revocation_endpoint,
            userinfo_endpoint=app.userinfo_endpoint,
            api_base_url=app.api_base_url,
            issuer=app.issuer,
            match_uris=list(app.match_uris or []),
            default_service_uri=app.default_service_uri,
            client_id=app.client_id,
            has_client_secret=bool(app.client_secret_encrypted),
            scopes=app.scopes,
            token_endpoint_auth_method=app.token_endpoint_auth_method,
            agent_params=app.agent_params or {},
            use_pkce=app.use_pkce,
            enabled=app.enabled,
            created_by_id=app.created_by_id,
            created_at=app.created_at,
            updated_at=app.updated_at,
            credential_count=credential_count,
            redirect_uri=settings.credentials_oauth_redirect_uri,
        )

    @staticmethod
    def get_admin(session: Session, app_id: uuid.UUID) -> OAuthAppAdminPublic:
        app = OAuthAppService.get(session, app_id)
        return OAuthAppService.to_admin_public(
            app, OAuthAppService.credential_count(session, app.id)
        )

    @staticmethod
    def list_admin(session: Session) -> OAuthAppsAdminPublic:
        apps = session.exec(select(OAuthApp).order_by(OAuthApp.name)).all()
        counts = OAuthAppService._credential_counts(session)
        data = [
            OAuthAppService.to_admin_public(app, counts.get(app.id, 0)) for app in apps
        ]
        return OAuthAppsAdminPublic(
            data=data,
            count=len(data),
            redirect_uri=settings.credentials_oauth_redirect_uri,
        )

    @staticmethod
    def list_enabled(session: Session) -> list[OAuthApp]:
        return list(
            session.exec(
                select(OAuthApp)
                .where(OAuthApp.enabled == True)  # noqa: E712
                .order_by(OAuthApp.name)
            ).all()
        )

    @staticmethod
    def match_enabled(session: Session, service_uri: str) -> list[OAuthApp]:
        """Enabled apps serving ``service_uri``, longest matching URI first."""
        return rank_apps(OAuthAppService.list_enabled(session), service_uri)

    @staticmethod
    def require_usable(
        session: Session,
        app_id: uuid.UUID | None,
        *,
        disabled_status_code: int = 409,
    ) -> OAuthApp:
        """The app a credential may use right now.

        Missing id → 422 ``oauth_app_required``; unknown → 422
        ``oauth_app_not_found``; disabled → ``oauth_app_disabled`` with
        ``disabled_status_code`` (409 for flows, 422 from create/update
        validation).
        """
        if app_id is None:
            raise OAuthAppError(
                "oauth_app_required", 422, "An OAuth application must be selected"
            )
        app = session.get(OAuthApp, app_id)
        if app is None:
            raise OAuthAppError(
                "oauth_app_not_found", 422, "The selected OAuth application does not exist"
            )
        if not app.enabled:
            raise OAuthAppError(
                "oauth_app_disabled",
                disabled_status_code,
                f"The OAuth application '{app.name}' is disabled by an administrator",
            )
        return app

    # ── Writes ───────────────────────────────────────────────────────────

    @staticmethod
    def _ensure_name_free(
        session: Session, name: str, exclude_id: uuid.UUID | None = None
    ) -> None:
        statement = select(OAuthApp.id).where(OAuthApp.name == name)
        if exclude_id is not None:
            statement = statement.where(OAuthApp.id != exclude_id)
        if session.exec(statement).first() is not None:
            raise OAuthAppError(
                "oauth_app_name_taken",
                409,
                f"An OAuth application named '{name}' already exists",
            )

    @staticmethod
    def _taken_service_uris(
        session: Session, exclude_id: uuid.UUID | None = None
    ) -> set[str]:
        statement = select(OAuthApp.default_service_uri)
        if exclude_id is not None:
            statement = statement.where(OAuthApp.id != exclude_id)
        return set(session.exec(statement).all())

    @staticmethod
    def _ensure_service_uri_free(
        session: Session, value: str, exclude_id: uuid.UUID | None = None
    ) -> None:
        statement = select(OAuthApp.name).where(OAuthApp.default_service_uri == value)
        if exclude_id is not None:
            statement = statement.where(OAuthApp.id != exclude_id)
        holder = session.exec(statement).first()
        if holder is not None:
            raise OAuthAppService._service_uri_taken_error(value, holder)

    @staticmethod
    def _service_uri_taken_error(value: str, holder: str | None = None) -> OAuthAppError:
        owner = f"the OAuth application '{holder}'" if holder else "another OAuth application"
        return OAuthAppError(
            "oauth_app_service_uri_taken",
            409,
            f"The default Service URI '{value}' is already used by {owner}",
        )

    @staticmethod
    def _check_auth_rules(auth_method: str, use_pkce: bool, has_secret: bool) -> None:
        violation = auth_method_rule_violation(auth_method, use_pkce, has_secret)
        if violation:
            raise OAuthAppError("oauth_app_invalid", 422, violation)

    @staticmethod
    def _commit(session: Session, app: OAuthApp) -> OAuthApp:
        session.add(app)
        # The addons directory carries the apps matched to credential slots.
        AddonsDirectoryVersion.bump(session)
        name, service_uri = app.name, app.default_service_uri
        try:
            session.commit()
        except IntegrityError as exc:
            session.rollback()
            diag = getattr(exc.orig, "diag", None)
            if getattr(diag, "constraint_name", None) == SERVICE_URI_UNIQUE_INDEX:
                raise OAuthAppService._service_uri_taken_error(service_uri)
            raise OAuthAppError(
                "oauth_app_name_taken",
                409,
                f"An OAuth application named '{name}' already exists",
            )
        session.refresh(app)
        return app

    @staticmethod
    def create(session: Session, data: OAuthAppCreate, admin: User) -> OAuthApp:
        secret = data.client_secret or None
        OAuthAppService._check_auth_rules(
            data.token_endpoint_auth_method, data.use_pkce, secret is not None
        )
        OAuthAppService._ensure_name_free(session, data.name)
        match_uris = data.match_uris or default_match_uris(data.issuer, data.api_base_url)
        if data.default_service_uri:
            OAuthAppService._ensure_service_uri_free(session, data.default_service_uri)
            default_service_uri = data.default_service_uri
        else:
            default_service_uri = with_clash_suffix(
                derive_default_service_uri(
                    data.issuer, data.api_base_url, match_uris, data.name
                ),
                OAuthAppService._taken_service_uris(session),
            )
        app = OAuthApp(
            **data.model_dump(
                exclude={"client_secret", "match_uris", "default_service_uri"}
            ),
            match_uris=match_uris,
            default_service_uri=default_service_uri,
            client_secret_encrypted=encrypt_field(secret) if secret else None,
            created_by_id=admin.id,
        )
        return OAuthAppService._commit(session, app)

    @staticmethod
    async def update(
        session: Session, app_id: uuid.UUID, data: OAuthAppUpdate
    ) -> OAuthApp:
        """Patch the app; resync affected agents when an agent-visible field changed."""
        app = OAuthAppService.get(session, app_id)
        changes = data.model_dump(exclude_unset=True)

        # client_secret: omitted / null = unchanged, "" = clear, value = replace.
        secret_change = changes.pop("client_secret", None)
        secret_encrypted = app.client_secret_encrypted
        # match_uris: omitted / null = unchanged, [] = reset to the defaults.
        match_uris = changes.pop("match_uris", None)
        # default_service_uri: omitted / null = unchanged; never re-derived.
        new_service_uri = changes.pop("default_service_uri", None)
        if secret_change is not None:
            secret_encrypted = encrypt_field(secret_change) if secret_change else None

        OAuthAppService._check_auth_rules(
            changes.get("token_endpoint_auth_method", app.token_endpoint_auth_method),
            changes.get("use_pkce", app.use_pkce),
            bool(secret_encrypted),
        )
        if "name" in changes and changes["name"] != app.name:
            OAuthAppService._ensure_name_free(session, changes["name"], exclude_id=app.id)
        service_uri_changed = (
            new_service_uri is not None and new_service_uri != app.default_service_uri
        )
        if service_uri_changed:
            OAuthAppService._ensure_service_uri_free(
                session, new_service_uri, exclude_id=app.id
            )

        needs_resync = service_uri_changed or any(
            field in changes and changes[field] != getattr(app, field)
            for field in RESYNC_FIELDS
        )
        for field, value in changes.items():
            setattr(app, field, value)
        if match_uris is not None:
            app.match_uris = match_uris or default_match_uris(
                app.issuer, app.api_base_url
            )
        if service_uri_changed:
            # Credentials that held the old default follow it, in the same
            # transaction. No autoflush, so a unique clash surfaces in _commit.
            with session.no_autoflush:
                session.execute(
                    update(Credential)
                    .where(Credential.oauth_app_id == app.id)  # type: ignore[arg-type]
                    .where(Credential.service_uri == app.default_service_uri)  # type: ignore[arg-type]
                    .values(service_uri=new_service_uri)
                )
            app.default_service_uri = new_service_uri
        app.client_secret_encrypted = secret_encrypted
        app.updated_at = datetime.now(UTC)
        app = OAuthAppService._commit(session, app)

        if needs_resync:
            await OAuthAppService.resync_affected_agents(session, app.id)
        return app

    @staticmethod
    def delete(session: Session, app_id: uuid.UUID) -> None:
        app = OAuthAppService.get(session, app_id)
        count = OAuthAppService.credential_count(session, app.id)
        if count > 0:
            raise OAuthAppService._in_use_error(count)
        session.delete(app)
        AddonsDirectoryVersion.bump(session)
        try:
            session.commit()
        except IntegrityError:
            # FK RESTRICT backstop: a credential was created concurrently.
            session.rollback()
            raise OAuthAppService._in_use_error(
                OAuthAppService.credential_count(session, app_id)
            )

    @staticmethod
    def _in_use_error(count: int) -> OAuthAppError:
        return OAuthAppError(
            "oauth_app_in_use",
            409,
            f"The OAuth application is used by {count} credential(s); "
            "delete those credentials or disable the application instead",
            credential_count=count,
        )

    # ── Resync ───────────────────────────────────────────────────────────

    @staticmethod
    async def resync_affected_agents(session: Session, app_id: uuid.UUID) -> None:
        """Re-sync every agent linked to a credential of the app. Best effort.

        Uses the same per-agent sync as ``CredentialsService.event_credential_updated``
        (awaited inline, as ``PUT /credentials/{id}`` does), deduplicating agents
        shared by several credentials of the app.
        """
        # Local import: credentials_service is large and imports widely.
        from app.services.credentials.credentials_service import CredentialsService

        credential_ids = session.exec(
            select(Credential.id).where(Credential.oauth_app_id == app_id)
        ).all()
        agent_ids: list[uuid.UUID] = []
        for credential_id in credential_ids:
            for agent_id in CredentialsService.get_affected_agents(session, credential_id):
                if agent_id not in agent_ids:
                    agent_ids.append(agent_id)

        for agent_id in agent_ids:
            try:
                await CredentialsService.sync_credentials_to_agent_environments(
                    session=session, agent_id=agent_id
                )
            except Exception:
                logger.exception(
                    "OAuth app %s: credential resync failed for agent %s", app_id, agent_id
                )

    # ── Discovery ────────────────────────────────────────────────────────

    @staticmethod
    def discovery_urls(issuer_url: str) -> list[str]:
        """RFC 8414 location first, then OpenID Connect discovery.

        A URL that already names a ``/.well-known/`` document is fetched as-is.
        """
        issuer = issuer_url.strip().rstrip("/")
        if WELL_KNOWN_MARKER in issuer:
            return [issuer]
        parsed = urlsplit(issuer)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        return [
            f"{origin}/.well-known/oauth-authorization-server{parsed.path}",
            f"{issuer}/.well-known/openid-configuration",
        ]

    @staticmethod
    async def discover(issuer_url: str) -> OAuthAppDiscoverResponse:
        """Fetch the provider metadata; 502 ``discovery_failed`` when none fits.

        The error message names the URLs tried and their outcome, never a
        response body.
        """
        attempts: list[str] = []
        async with oauth_provider.provider_http_client() as client:
            for url in OAuthAppService.discovery_urls(issuer_url):
                document, outcome = await OAuthAppService._fetch_metadata(client, url)
                if document is not None:
                    return OAuthAppService._to_discover_response(document)
                attempts.append(f"{url} ({outcome})")
        raise OAuthAppError(
            "discovery_failed",
            502,
            "Could not discover the provider metadata. Tried: " + "; ".join(attempts),
        )

    @staticmethod
    async def _fetch_metadata(
        client: httpx.AsyncClient, url: str
    ) -> tuple[dict[str, Any] | None, str]:
        """Return ``(document, "")`` on success, else ``(None, outcome)``."""
        try:
            async with client.stream(
                "GET",
                url,
                headers={"Accept": "application/json", "Accept-Encoding": "identity"},
            ) as response:
                if response.status_code != 200:
                    return None, f"HTTP {response.status_code}"
                body = await oauth_provider.read_capped(response, DISCOVERY_MAX_BYTES)
        except oauth_provider.ProviderResponseTooLarge:
            return None, "response too large"
        except httpx.HTTPError as exc:
            return None, f"request failed: {type(exc).__name__}"

        try:
            document = json.loads(body)
        except ValueError:
            return None, "not JSON"
        if not isinstance(document, dict):
            return None, "not a JSON object"
        for field in ("authorization_endpoint", "token_endpoint"):
            if not isinstance(document.get(field), str) or not document[field]:
                return None, f"missing {field}"
        return document, ""

    @staticmethod
    def _to_discover_response(document: dict[str, Any]) -> OAuthAppDiscoverResponse:
        def text(key: str) -> str | None:
            value = document.get(key)
            return value if isinstance(value, str) and value else None

        def text_list(key: str) -> list[str] | None:
            value = document.get(key)
            if not isinstance(value, list):
                return None
            return [item for item in value if isinstance(item, str)]

        return OAuthAppDiscoverResponse(
            issuer=text("issuer"),
            authorization_endpoint=document["authorization_endpoint"],
            token_endpoint=document["token_endpoint"],
            revocation_endpoint=text("revocation_endpoint"),
            userinfo_endpoint=text("userinfo_endpoint"),
            scopes_supported=text_list("scopes_supported"),
            token_endpoint_auth_methods_supported=text_list(
                "token_endpoint_auth_methods_supported"
            ),
            code_challenge_methods_supported=text_list("code_challenge_methods_supported"),
        )
